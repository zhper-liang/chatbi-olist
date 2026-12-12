"""ChatBI Olist LangGraph agent: full StateGraph, PostgresSaver checkpointer, and non-interactive runner.

SSOT Sections 4.2, 5.1-5.4, 9.2:
- Graph flow: rewrite -> route -> (analysis: retrieve_knowledge -> analyst <-> tools ->
  synthesize/force_answer | report: create_report_card | monitor: monitor_draft_card |
  chitchat/reject: direct_reply).
- Checkpointer: `PostgresSaver` backed by `psycopg_pool.ConnectionPool(kwargs={"autocommit": True,
  "row_factory": dict_row})`, keyed strictly by `thread_id = run_id`.
- `ask_clarification` is ONLY bound when `state["interactive"] == True` and uses LangGraph `interrupt`.
- SQL self-heal retry tracks `consecutive_failures` per tool (reset to 0 on success), upgrades to
  `get_chat_model("sql_retry")` after failure, and routes to `force_answer` at 3 consecutive failures,
  `max_steps=8`, `time.monotonic() > deadline_ts`, or Redis `run:{id}:cancel`.
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from typing import Any, Literal

import redis
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.runnables.config import merge_configs
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.agent.prompts.system import (
    build_analyst_system_prompt,
    build_direct_reply_prompt,
    build_rewrite_prompt,
    build_route_prompt,
    build_synthesize_prompt,
)
from app.agent.state import AgentState, ChartMeta, DatasetMeta, Evidence, RouteType, ToolEventRecord
from app.core.config import get_settings
from app.core.database import sync_session_scope
from app.core.logging import get_logger
from app.llm.gateway import get_chat_model
from app.llm.usage_callback import LLMUsageCallbackHandler
from app.models import Report, SimClock
from app.tools.attribution import attribution_analysis as run_attribution_analysis
from app.tools.charts import make_chart as run_make_chart
from app.tools.forecast import forecast_series as run_forecast_series
from app.tools.reviews import review_insights as run_review_insights

logger = get_logger(__name__)

MAX_STEPS = 8
MAX_CONSECUTIVE_FAILURES = 3
DEFAULT_DEADLINE_SECONDS = 180.0
ALLOWED_ROUTES: frozenset[str] = frozenset({"analysis", "report", "monitor", "chitchat", "reject"})

_cp_lock = threading.Lock()
_cp_pool: ConnectionPool[Any] | None = None
_checkpointer: PostgresSaver | None = None

_redis_lock = threading.Lock()
_sync_redis_client: redis.Redis[Any] | None = None


def _get_redis_client() -> redis.Redis[Any]:
    global _sync_redis_client
    if _sync_redis_client is not None:
        return _sync_redis_client
    with _redis_lock:
        if _sync_redis_client is None:
            _sync_redis_client = redis.Redis.from_url(
                get_settings().redis_url, decode_responses=True
            )
    return _sync_redis_client


def get_checkpointer() -> PostgresSaver:
    """Return singleton `PostgresSaver` backed by a psycopg3 `ConnectionPool`."""
    global _cp_pool, _checkpointer
    if _checkpointer is not None:
        return _checkpointer
    with _cp_lock:
        if _checkpointer is not None:
            return _checkpointer
        settings = get_settings()
        pool: ConnectionPool[Any] = ConnectionPool(
            conninfo=settings.psycopg_dsn,
            min_size=1,
            max_size=6,
            kwargs={"autocommit": True, "row_factory": dict_row},
        )
        saver = PostgresSaver(pool)
        saver.setup()
        _cp_pool = pool
        _checkpointer = saver
        logger.info("postgres_checkpointer_initialized")
        return saver


def close_checkpointer() -> None:
    """Close the global checkpointer connection pool on shutdown."""
    global _cp_pool, _checkpointer
    with _cp_lock:
        if _cp_pool is not None:
            _cp_pool.close()
        _cp_pool = None
        _checkpointer = None


def is_run_canceled(run_id: str | None) -> bool:
    """Check whether Redis cancel flag `run:{run_id}:cancel` has been raised."""
    if not run_id:
        return False
    try:
        return bool(_get_redis_client().exists(f"run:{run_id}:cancel"))
    except Exception:
        return False


def get_current_sim_now() -> str:
    """Read current simulation clock date string from `app.sim_clock` with config fallback."""
    try:
        with sync_session_scope() as session:
            row = session.execute(select(SimClock.sim_now).where(SimClock.id == 1)).scalar_one_or_none()
            if row is not None:
                return row.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        pass
    return get_settings().sim_clock_default


def check_guardrails(state: AgentState) -> str | None:
    """Evaluate deterministic cancellation, wall-clock deadline, step cap, and failure cap."""
    if state.get("cancel_reason"):
        return str(state["cancel_reason"])
    if is_run_canceled(state.get("run_id")):
        return "canceled"
    deadline_ts = float(state.get("deadline_ts") or 0.0)
    if deadline_ts > 0.0 and time.monotonic() > deadline_ts:
        return "deadline_exceeded"
    if int(state.get("step_count") or 0) >= MAX_STEPS:
        return "max_steps_reached"
    failures = state.get("consecutive_failures") or {}
    if any(int(cnt) >= MAX_CONSECUTIVE_FAILURES for cnt in failures.values()):
        return "max_consecutive_failures"
    return None


# ---------------------------------------------------------------------------
# Pydantic tool argument schemas (bound to LLM; execution happens in `tools` node)
# ---------------------------------------------------------------------------


class QueryMetricArgs(BaseModel):
    metrics: list[str] = Field(
        default_factory=list,
        description="Registered metric names from metrics.yaml, e.g. ['gmv', 'item_order_count']",
    )
    dimensions: list[str] = Field(
        default_factory=list,
        description="Group-by dimensions supported by the metric's base view, e.g. ['category_cn']",
    )
    filters: list[dict[str, Any]] = Field(
        default_factory=list,
        description="List of filters [{'field': 'customer_state', 'op': '=', 'value': 'SP'}]",
    )
    time: dict[str, Any] | None = Field(
        default=None,
        description="Optional time spec {'start': '2018-07-01', 'end': '2018-08-01', 'grain': 'month', 'compare': 'mom'}",
    )
    order_by: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Ordering list [{'field': 'gmv', 'desc': true}]",
    )
    limit: int = Field(default=1000, ge=1, le=10000)
    dsl: dict[str, Any] | None = Field(
        default=None,
        description="Optional full MetricQuery object if passed nested under 'dsl'",
    )


class ExecuteSqlArgs(BaseModel):
    sql: str = Field(..., description="PostgreSQL 17 read-only SELECT query against dw.* views only")
    purpose: str = Field(default="", description="Short description of what this query answers")


class AttributionArgs(BaseModel):
    metric: str = Field(
        ...,
        description="Metric to attribute, e.g. gmv, order_count, late_delivery_rate, bad_review_rate",
    )
    dimensions: list[str] = Field(
        default_factory=lambda: ["category_cn"],
        description="Dimensions to rank contributions across, e.g. ['category_cn', 'customer_state']",
    )
    base_period: list[str] | dict[str, str] | str = Field(
        ...,
        description="Baseline period as [start, end], {'start': ..., 'end': ...}, or 'YYYY-MM'",
    )
    compare_period: list[str] | dict[str, str] | str = Field(
        ...,
        description="Comparison period as [start, end], {'start': ..., 'end': ...}, or 'YYYY-MM'",
    )
    filters: list[dict[str, Any]] | dict[str, Any] | None = Field(
        default=None,
        description="Optional filters on valid columns",
    )


class ForecastArgs(BaseModel):
    dataset_id: str = Field(..., description="Dataset ID returned by query_metric or execute_sql")
    time_col: str = Field(..., description="Time/date column name in the dataset")
    value_col: str = Field(..., description="Numeric metric column name to forecast")
    horizon: int = Field(default=3, ge=1, le=24, description="Number of future periods to forecast")


class ReviewInsightsArgs(BaseModel):
    filters: dict[str, Any] = Field(
        default_factory=dict,
        description="Filter dict with keys in {category_cn, customer_state, seller_state, product_id, sentiment, topic}",
    )
    period: list[str] | dict[str, str] | str | None = Field(
        default=None,
        description="Optional time range [start, end] or 'YYYY-MM'",
    )
    score_range: list[int] = Field(
        default_factory=lambda: [1, 2],
        description="Inclusive review score range [min_score, max_score], default [1, 2] for bad reviews",
    )
    focus_query: str | None = Field(
        default=None,
        description="Optional focus topic for semantic quote reranking, e.g. '物流延迟 包装破损'",
    )
    limit_quotes: int = Field(default=8, ge=1, le=20)


class MakeChartArgs(BaseModel):
    dataset_id: str = Field(..., description="Dataset ID returned by query_metric or execute_sql")
    chart_type: Literal["bar", "line", "pie", "waterfall", "scatter"] = Field(
        ..., description="ECharts visualization type"
    )
    x: str = Field(..., description="Column name for x-axis or pie category labels")
    y: list[str] | str = Field(..., description="One or more numeric column names for y-axis")
    title: str = Field(..., description="Chinese chart title")


class AskClarificationArgs(BaseModel):
    question: str = Field(..., description="Concise clarifying question for the user")
    options: list[str] = Field(
        default_factory=list,
        description="2 to 4 concrete clickable options for the user",
    )


def _noop_tool(**kwargs: Any) -> str:
    return json.dumps(kwargs, ensure_ascii=False, default=str)


def _build_bound_tools(*, interactive: bool) -> list[StructuredTool]:
    tools: list[StructuredTool] = [
        StructuredTool.from_function(
            func=_noop_tool,
            name="query_metric",
            description=(
                "【优先使用】通过语义层 DSL 编译器查询标准指标（gmv, item_order_count, avg_order_value, "
                "order_count, active_customers, late_delivery_rate, repurchase_rate, bad_review_rate 等），"
                "支持维度分组、筛选、时间粒度趋势及 mom/yoy 同环比。"
            ),
            args_schema=QueryMetricArgs,
        ),
        StructuredTool.from_function(
            func=_noop_tool,
            name="execute_sql",
            description=(
                "【长尾兜底】在 PostgreSQL 17 只读视图 dw.order_detail / dw.order_item_detail / "
                "dw.review_detail / dw.seller_detail 上执行安全 SELECT 查询，返回 dataset_id 与前 10 行预览。"
            ),
            args_schema=ExecuteSqlArgs,
        ),
        StructuredTool.from_function(
            func=_noop_tool,
            name="attribution_analysis",
            description=(
                "确定性归因分析：对比基期与对比期指标变化，对 GMV 自动进行订单量×客单价 Shapley 精确因子拆解，"
                "并按品类/州等维度输出贡献度排序。"
            ),
            args_schema=AttributionArgs,
        ),
        StructuredTool.from_function(
            func=_noop_tool,
            name="forecast",
            description=(
                "对已有时序数据集（dataset_id）使用指数平滑/Holt-Winters 模型预测未来 horizon 期走势与 95% 置信区间。"
            ),
            args_schema=ForecastArgs,
        ),
        StructuredTool.from_function(
            func=_noop_tool,
            name="review_insights",
            description=(
                "基于 dw.review_detail 分析指定类目/地区/时段的评论主题分布、情感比例与葡中对照代表性原话（默认 1~2 星差评）。"
            ),
            args_schema=ReviewInsightsArgs,
        ),
        StructuredTool.from_function(
            func=_noop_tool,
            name="make_chart",
            description=(
                "基于已查询的 dataset_id 生成后端校验通过的 ECharts 图表配置（bar/line/pie/waterfall/scatter）。"
            ),
            args_schema=MakeChartArgs,
        ),
    ]
    if interactive:
        tools.append(
            StructuredTool.from_function(
                func=_noop_tool,
                name="ask_clarification",
                description=(
                    "仅在用户问题高度模糊（缺少指标、时间或分析维度且无法合理默认）时调用，向用户提出澄清问题与可点击选项。"
                ),
                args_schema=AskClarificationArgs,
            )
        )
    return tools


# ---------------------------------------------------------------------------
# Graph nodes
# ---------------------------------------------------------------------------


def _invoke_with_usage(
    task: str,
    messages: list[BaseMessage],
    state: AgentState,
    config: RunnableConfig,
    *,
    streaming: bool = False,
    tools: list[StructuredTool] | None = None,
) -> AIMessage:
    model: Any = get_chat_model(task, streaming=streaming)
    runnable: Any = model.bind_tools(tools) if tools else model
    cb = LLMUsageCallbackHandler(run_id=state.get("run_id"), task=task, persist=True)
    merged = merge_configs(config, {"callbacks": [cb]})
    result = runnable.invoke(messages, config=merged)
    if isinstance(result, AIMessage):
        return result
    return AIMessage(content=str(getattr(result, "content", result)))


def _extract_latest_user_query(state: AgentState) -> str:
    if state.get("rewritten_query"):
        return str(state["rewritten_query"]).strip()
    for msg in reversed(state.get("messages") or []):
        if getattr(msg, "type", "") == "human":
            return str(msg.content).strip()
    return ""


def _parse_route(raw_content: str) -> RouteType:
    text_val = raw_content.strip()
    # Strip markdown code fences if present
    fenced = re.sub(r"^```(?:json)?\s*|\s*```$", "", text_val, flags=re.IGNORECASE | re.DOTALL).strip()
    try:
        parsed = json.loads(fenced)
        if isinstance(parsed, dict):
            cand = str(parsed.get("route", "")).strip().lower()
            if cand in ALLOWED_ROUTES:
                return cand  # type: ignore[return-value]
    except json.JSONDecodeError:
        pass
    match = re.search(r'"route"\s*:\s*"(\w+)"', text_val, re.IGNORECASE)
    if match:
        cand = match.group(1).lower()
        if cand in ALLOWED_ROUTES:
            return cand  # type: ignore[return-value]
    low = text_val.lower()
    for candidate in ("report", "monitor", "chitchat", "reject", "analysis"):
        if candidate in low:
            return candidate
    return "analysis"


def rewrite_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    """Rewrite follow-up questions into standalone queries using `history_messages`."""
    raw_query = _extract_latest_user_query(state)
    history = state.get("history_messages") or []
    if not history or not state.get("interactive", True):
        return {"rewritten_query": raw_query}

    try:
        prompt_msgs = build_rewrite_prompt(history, raw_query, state.get("sim_now", "2018-08-31"))
        ai_msg = _invoke_with_usage("rewrite", prompt_msgs, state, config, streaming=False)
        rewritten = str(ai_msg.content or "").strip().strip('"').strip("'")
        return {"rewritten_query": rewritten or raw_query}
    except Exception as exc:
        logger.warning("rewrite_node_failed_fallback", run_id=state.get("run_id"), error=str(exc))
        return {"rewritten_query": raw_query}


def route_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    """Classify rewritten query into analysis / report / monitor / chitchat / reject."""
    if not state.get("interactive", True):
        return {"route": "analysis"}

    query = state.get("rewritten_query") or _extract_latest_user_query(state)
    try:
        prompt_msgs = build_route_prompt(query)
        ai_msg = _invoke_with_usage("route", prompt_msgs, state, config, streaming=False)
        route = _parse_route(str(ai_msg.content or ""))
        return {"route": route}
    except Exception as exc:
        logger.warning("route_node_failed_fallback", run_id=state.get("run_id"), error=str(exc))
        return {"route": "analysis"}


def retrieve_knowledge_node(state: AgentState) -> dict[str, Any]:
    """Retrieve value-linking hits, metric candidates, and approved few-shots."""
    query = state.get("rewritten_query") or _extract_latest_user_query(state)
    try:
        from app.semantic.value_linker import retrieve_knowledge

        knowledge = retrieve_knowledge(query)
        if isinstance(knowledge, dict):
            return {"knowledge": knowledge}
    except Exception as exc:
        logger.warning("retrieve_knowledge_fallback", run_id=state.get("run_id"), error=str(exc))
    return {"knowledge": {"values": [], "metrics": [], "fewshots": []}}


def analyst_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    """ReAct analyst node with non-streaming tool calling and SQL retry model upgrade."""
    guard_reason = check_guardrails(state)
    if guard_reason is not None:
        return {"cancel_reason": guard_reason}

    failures = state.get("consecutive_failures") or {}
    needs_retry_upgrade = (
        int(failures.get("execute_sql", 0)) > 0 or int(failures.get("query_metric", 0)) > 0
    )
    task_name = "sql_retry" if needs_retry_upgrade else "analyst"

    system_prompt = build_analyst_system_prompt(
        sim_now=state.get("sim_now", "2018-08-31"),
        knowledge=state.get("knowledge") or {},
        interactive=bool(state.get("interactive", True)),
        user_role=str(state.get("user_role", "analyst")),
        seller_id=state.get("seller_id"),
    )

    # Ensure the rewritten query is visible to the analyst
    convo_messages: list[BaseMessage] = [SystemMessage(content=system_prompt)]
    existing_msgs = list(state.get("messages") or [])
    rewritten = state.get("rewritten_query") or ""
    if not existing_msgs:
        convo_messages.append(HumanMessage(content=rewritten))
    else:
        convo_messages.extend(existing_msgs)
        if (
            rewritten
            and len(existing_msgs) == 1
            and getattr(existing_msgs[0], "type", "") == "human"
            and str(existing_msgs[0].content).strip() != rewritten
        ):
            convo_messages.append(
                SystemMessage(content=f"（结合上文改写后的完整问题：{rewritten}）")
            )

    tools = _build_bound_tools(interactive=bool(state.get("interactive", True)))
    ai_msg = _invoke_with_usage(
        task_name,
        convo_messages,
        state,
        config,
        streaming=False,
        tools=tools,
    )
    return {
        "messages": [ai_msg],
        "step_count": int(state.get("step_count") or 0) + 1,
    }


def _safe_conv_uuid(conversation_id: str | None) -> uuid.UUID | None:
    if not conversation_id:
        return None
    try:
        return uuid.UUID(str(conversation_id))
    except ValueError:
        return None


def _execute_single_tool(
    tool_name: str,
    args: dict[str, Any],
    state: AgentState,
    datasets: dict[str, DatasetMeta],
    charts: list[ChartMeta],
    evidence: list[Evidence],
) -> tuple[bool, str, dict[str, Any]]:
    """Execute one analytical tool with strict server-side user_id / seller_id scoping."""
    user_id = int(state["user_id"])
    seller_id = state.get("seller_id")
    run_id = state.get("run_id")
    conv_uuid = _safe_conv_uuid(state.get("conversation_id"))

    if tool_name == "query_metric":
        from app.semantic.compiler import compile_metric_query
        from app.semantic.dsl import MetricQuery
        from app.tools.sql_exec import execute_safe_sql

        dsl_payload = args.get("dsl") if isinstance(args.get("dsl"), dict) else args
        mq = MetricQuery.model_validate(dsl_payload)
        compiled_sql = compile_metric_query(mq)
        handle = execute_safe_sql(
            compiled_sql,
            user_id=user_id,
            seller_id=seller_id,
            conversation_id=conv_uuid,
            run_id=run_id,
            channel="dsl",
            default_limit=mq.limit,
        )
        handle_dict = handle.model_dump()
        datasets[handle.dataset_id] = handle_dict  # type: ignore[assignment]
        evidence.append(
            {
                "kind": "dsl",
                "title": f"DSL 查询: {', '.join(mq.metrics)}",
                "dsl": mq.model_dump(mode="json"),
                "sql": handle.sql,
                "dataset_id": handle.dataset_id,
                "content": {
                    "row_count": handle.row_count,
                    "truncated": handle.truncated,
                    "columns": handle.columns,
                },
            }
        )
        return True, json.dumps(handle_dict, ensure_ascii=False, default=str), handle_dict

    if tool_name == "execute_sql":
        from app.tools.sql_exec import execute_safe_sql

        raw_sql = str(args.get("sql", "")).strip()
        purpose = str(args.get("purpose", "")).strip() or "SQL 查询"
        if not raw_sql:
            raise ValueError("execute_sql requires non-empty `sql` argument")
        handle = execute_safe_sql(
            raw_sql,
            user_id=user_id,
            seller_id=seller_id,
            conversation_id=conv_uuid,
            run_id=run_id,
            channel="sql",
        )
        handle_dict = handle.model_dump()
        datasets[handle.dataset_id] = handle_dict  # type: ignore[assignment]
        evidence.append(
            {
                "kind": "sql",
                "title": purpose,
                "sql": handle.sql,
                "dataset_id": handle.dataset_id,
                "content": {
                    "row_count": handle.row_count,
                    "truncated": handle.truncated,
                    "columns": handle.columns,
                },
            }
        )
        return True, json.dumps(handle_dict, ensure_ascii=False, default=str), handle_dict

    if tool_name == "attribution_analysis":
        result = run_attribution_analysis(
            metric=str(args.get("metric", "")),
            dimensions=list(args.get("dimensions") or ["category_cn"]),
            base_period=args["base_period"],
            compare_period=args["compare_period"],
            filters=args.get("filters"),
            seller_id=seller_id,
        )
        evidence.append(
            {
                "kind": "attribution",
                "title": f"归因分析: {result.get('metric_label', args.get('metric'))}",
                "sql": "\n;\n".join(result.get("sqls") or []),
                "content": {
                    "summary": result.get("summary"),
                    "factor_decomposition": result.get("factor_decomposition"),
                    "dimension_contributions": {
                        dim: {
                            "top_contributors": val.get("top_contributors", [])[:5],
                            "total_delta": val.get("total_delta"),
                        }
                        for dim, val in (result.get("dimension_contributions") or {}).items()
                    },
                },
            }
        )
        return True, json.dumps(result, ensure_ascii=False, default=str), result

    if tool_name == "forecast":
        result = run_forecast_series(
            dataset_id=str(args.get("dataset_id", "")),
            time_col=str(args.get("time_col", "")),
            value_col=str(args.get("value_col", "")),
            horizon=int(args.get("horizon", 3)),
            owner_id=user_id,
        )
        evidence.append(
            {
                "kind": "forecast",
                "title": f"趋势预测: {result.get('value_col')} (未来 {result.get('horizon')} 期)",
                "dataset_id": str(args.get("dataset_id", "")),
                "content": {
                    "method": result.get("method"),
                    "forecast": result.get("forecast"),
                },
            }
        )
        return True, json.dumps(result, ensure_ascii=False, default=str), result

    if tool_name == "review_insights":
        raw_range = args.get("score_range") or [1, 2]
        score_tuple = (int(raw_range[0]), int(raw_range[1])) if len(raw_range) >= 2 else (1, 2)
        result = run_review_insights(
            filters=args.get("filters") if isinstance(args.get("filters"), dict) else {},
            period=args.get("period"),
            score_range=score_tuple,
            focus_query=args.get("focus_query"),
            seller_id=seller_id,
            limit_quotes=int(args.get("limit_quotes", 8)),
        )
        evidence.append(
            {
                "kind": "review",
                "title": "评论洞察与代表原话",
                "sql": str(result.get("sql", "")),
                "content": {
                    "total_reviews": result.get("total_reviews"),
                    "avg_score": result.get("avg_score"),
                    "topics": (result.get("topics") or [])[:8],
                    "sentiment": result.get("sentiment") or [],
                    "quotes": result.get("quotes") or [],
                    "safe_quotes_block": result.get("safe_quotes_block"),
                },
            }
        )
        # Provide safe delimited block to LLM (avoid raw un-delimited comments)
        llm_payload = {
            "total_reviews": result["total_reviews"],
            "tagged_reviews": result["tagged_reviews"],
            "avg_score": result["avg_score"],
            "score_distribution": result["score_distribution"],
            "topics": result["topics"],
            "sentiment": result["sentiment"],
            "untrusted_data_notice": result["untrusted_data_notice"],
            "quotes_delimited": result["safe_quotes_block"],
        }
        return True, json.dumps(llm_payload, ensure_ascii=False, default=str), result

    if tool_name == "make_chart":
        chart = run_make_chart(
            dataset_id=str(args.get("dataset_id", "")),
            chart_type=str(args.get("chart_type", "bar")),
            x=str(args.get("x", "")),
            y=args.get("y", []),
            title=str(args.get("title", "图表")),
            owner_id=user_id,
        )
        charts.append(chart)  # type: ignore[arg-type]
        summary = {
            "chart_id": chart["chart_id"],
            "title": chart["title"],
            "chart_type": chart["chart_type"],
            "dataset_id": chart["dataset_id"],
            "status": "created",
        }
        return True, json.dumps(summary, ensure_ascii=False), chart

    raise ValueError(f"Unknown tool '{tool_name}'")


def tools_node(state: AgentState) -> dict[str, Any]:
    """Execute tool calls emitted by `analyst`, handling `ask_clarification` interrupt & retry tracking."""
    messages = state.get("messages") or []
    last_msg = messages[-1] if messages else None
    tool_calls = list(getattr(last_msg, "tool_calls", None) or [])
    if not tool_calls:
        return {}

    # Handle `ask_clarification` FIRST so resuming via Command(resume=...) never replays
    # side-effecting SQL calls that might have appeared alongside it.
    for tc in tool_calls:
        if tc.get("name") == "ask_clarification":
            args = tc.get("args") or {}
            tc_id = str(tc.get("id") or f"call_{uuid.uuid4().hex[:10]}")
            if not state.get("interactive", True):
                return {
                    "messages": [
                        ToolMessage(
                            content="当前为非交互模式，禁止反问用户。请采用合理默认口径继续查询分析。",
                            tool_call_id=tc_id,
                            name="ask_clarification",
                        )
                    ],
                    "last_tool_events": [
                        {
                            "tool": "ask_clarification",
                            "tool_call_id": tc_id,
                            "args": dict(args),
                            "ok": False,
                            "error": "disabled_in_noninteractive_mode",
                            "attempt": 1,
                            "is_sql_retry": False,
                        }
                    ],
                }
            question = str(args.get("question") or "请补充您的分析需求（如时间范围或指标）")
            options = [str(o) for o in (args.get("options") or [])]
            user_answer = interrupt({"question": question, "options": options})
            return {
                "messages": [
                    ToolMessage(
                        content=f"用户补充澄清回答：{user_answer}",
                        tool_call_id=tc_id,
                        name="ask_clarification",
                    )
                ],
                "last_tool_events": [
                    {
                        "tool": "ask_clarification",
                        "tool_call_id": tc_id,
                        "args": {"question": question, "options": options},
                        "ok": True,
                        "error": None,
                        "attempt": 0,
                        "result_summary": {"answer": str(user_answer)},
                        "is_sql_retry": False,
                    }
                ],
            }

    datasets: dict[str, DatasetMeta] = dict(state.get("datasets") or {})
    charts: list[ChartMeta] = list(state.get("charts") or [])
    evidence: list[Evidence] = list(state.get("evidence") or [])
    failures: dict[str, int] = dict(state.get("consecutive_failures") or {})
    tool_messages: list[ToolMessage] = []
    tool_events: list[ToolEventRecord] = []
    cancel_reason: str | None = state.get("cancel_reason")

    for tc in tool_calls:
        guard_reason = check_guardrails(
            {**state, "consecutive_failures": failures, "cancel_reason": cancel_reason}
        )
        if guard_reason is not None:
            cancel_reason = guard_reason
            break

        tool_name = str(tc.get("name", ""))
        args = dict(tc.get("args") or {})
        tc_id = str(tc.get("id") or f"call_{uuid.uuid4().hex[:10]}")

        try:
            ok, content_str, summary_obj = _execute_single_tool(
                tool_name, args, state, datasets, charts, evidence
            )
            failures[tool_name] = 0
            tool_messages.append(
                ToolMessage(content=content_str, tool_call_id=tc_id, name=tool_name)
            )
            tool_events.append(
                {
                    "tool": tool_name,
                    "tool_call_id": tc_id,
                    "args": args,
                    "ok": ok,
                    "error": None,
                    "attempt": 0,
                    "result_summary": summary_obj,
                    "is_sql_retry": False,
                }
            )
        except Exception as exc:
            attempt = int(failures.get(tool_name, 0)) + 1
            failures[tool_name] = attempt
            err_msg = f"{type(exc).__name__}: {exc}"
            logger.warning(
                "tool_execution_failed",
                run_id=state.get("run_id"),
                tool=tool_name,
                attempt=attempt,
                error=err_msg,
            )
            hint = (
                f"工具 `{tool_name}` 执行失败（连续第 {attempt}/{MAX_CONSECUTIVE_FAILURES} 次）：{err_msg}\n"
                "请仔细检查列名、PostgreSQL 17 语法、`dw.*` 视图限制或指标粒度后修正重试。"
            )
            tool_messages.append(
                ToolMessage(content=hint, tool_call_id=tc_id, name=tool_name)
            )
            tool_events.append(
                {
                    "tool": tool_name,
                    "tool_call_id": tc_id,
                    "args": args,
                    "ok": False,
                    "error": err_msg,
                    "attempt": attempt,
                    "result_summary": {"error": err_msg},
                    "is_sql_retry": tool_name in {"execute_sql", "query_metric"},
                }
            )

    out: dict[str, Any] = {
        "messages": tool_messages,
        "datasets": datasets,
        "charts": charts,
        "evidence": evidence,
        "consecutive_failures": failures,
        "last_tool_events": tool_events,
    }
    if cancel_reason is not None:
        out["cancel_reason"] = cancel_reason
    return out


def synthesize_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    """Stream final structured insights with charts and evidence references."""
    prompt_msgs = build_synthesize_prompt(dict(state), forced=False)
    ai_msg = _invoke_with_usage("synthesize", prompt_msgs, state, config, streaming=True)
    return {
        "messages": [ai_msg],
        "final_answer": str(ai_msg.content or ""),
    }


def force_answer_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    """Stream graceful fallback answer without tools when guardrails trigger."""
    reason = state.get("cancel_reason") or check_guardrails(state) or "limit_reached"
    if reason == "canceled":
        msg = AIMessage(content="本次分析已按您的要求取消。")
        return {"messages": [msg], "final_answer": str(msg.content), "cancel_reason": "canceled"}

    prompt_msgs = build_synthesize_prompt({**state, "cancel_reason": reason}, forced=True)
    ai_msg = _invoke_with_usage("force_answer", prompt_msgs, state, config, streaming=True)
    return {
        "messages": [ai_msg],
        "final_answer": str(ai_msg.content or ""),
        "cancel_reason": reason,
    }


def create_report_card_node(state: AgentState) -> dict[str, Any]:
    """Create an async report task (when possible) and return a structured report card."""
    query = state.get("rewritten_query") or _extract_latest_user_query(state)
    sim_now = state.get("sim_now", "2018-08-31")
    period = sim_now[:7]
    report_id: str | None = None

    try:
        report_id = f"rpt_{uuid.uuid4().hex[:12]}"
        with sync_session_scope() as session:
            session.add(
                Report(
                    id=report_id,
                    user_id=int(state["user_id"]),
                    topic=query[:500],
                    period=period,
                    status="queued",
                )
            )
        from app.workers.report_tasks import plan_report

        plan_report.delay(report_id)
    except Exception as exc:
        logger.warning("create_report_card_dispatch_fallback", error=str(exc))
        report_id = None

    card: dict[str, Any] = {
        "type": "report_card",
        "report_id": report_id,
        "topic": query,
        "period": period,
        "status": "queued" if report_id else "draft",
        "url": f"/reports/{report_id}" if report_id else "/reports",
    }
    if report_id:
        answer = (
            f"已为您创建异步经营研报任务 **《{query}》**（研报 ID: `{report_id}`，周期：`{period}`）。\n\n"
            f"系统正在后台并发生成各章节分析，您可以前往 **经营研报** 页面（`/reports/{report_id}`）实时查看生成进度并导出 Markdown/PDF。"
        )
    else:
        answer = (
            f"已识别您的研报需求：**《{query}》**（建议分析周期：`{period}`）。\n\n"
            "请前往左侧 **经营研报 (`/reports`)** 页面一键发起多章节异步研报生成。"
        )
    return {
        "messages": [AIMessage(content=answer)],
        "final_answer": answer,
        "card_payload": card,
    }


def monitor_draft_card_node(state: AgentState) -> dict[str, Any]:
    """Return a structured monitor rule draft card using RuleExtractor when available."""
    query = state.get("rewritten_query") or _extract_latest_user_query(state)
    draft_data: dict[str, Any] | None = None
    try:
        from app.services.monitor_service import RuleExtractor, dry_run_rule

        extracted = RuleExtractor().extract(query)
        draft_data = dry_run_rule(extracted, seller_id=state.get("seller_id"))
    except Exception as exc:
        logger.debug("monitor_draft_card_extractor_unavailable", error=str(exc))

    card: dict[str, Any] = {
        "type": "monitor_draft_card",
        "nl_text": query,
        "draft": draft_data,
        "url": "/monitors",
    }
    if draft_data:
        name = draft_data.get("name", query)
        op = draft_data.get("operator", ">")
        th = draft_data.get("threshold", "")
        baseline = draft_data.get("baseline_value")
        baseline_str = f"，当前基线值约 `{baseline}`" if baseline is not None else ""
        answer = (
            f"已为您解析监控规则草稿：**{name}**（触发条件：`{op} {th}`{baseline_str}）。\n\n"
            "请前往 **智能监控 (`/monitors`)** 页面查看近 14 天走势预览、配置 Webhook 通知并确认启用。"
        )
    else:
        answer = (
            f"已识别您的监控预警配置需求：**“{query}”**。\n\n"
            "请前往左侧 **智能监控 (`/monitors`)** 页面打开「新建监控规则」向导，系统将自动生成规则 SQL、试跑近 14 天基线走势并支持 Webhook 推送。"
        )
    return {
        "messages": [AIMessage(content=answer)],
        "final_answer": answer,
        "card_payload": card,
    }


def direct_reply_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    """Stream direct response for `chitchat` or `reject` intents."""
    query = state.get("rewritten_query") or _extract_latest_user_query(state)
    route = state.get("route", "chitchat")
    prompt_msgs = build_direct_reply_prompt(query, route, state.get("sim_now", "2018-08-31"))
    ai_msg = _invoke_with_usage("direct_reply", prompt_msgs, state, config, streaming=True)
    return {
        "messages": [ai_msg],
        "final_answer": str(ai_msg.content or ""),
    }


# ---------------------------------------------------------------------------
# Conditional edge routers
# ---------------------------------------------------------------------------


def _route_after_classifier(state: AgentState) -> str:
    route = state.get("route", "analysis")
    if route == "analysis":
        return "retrieve_knowledge"
    if route == "report":
        return "create_report_card"
    if route == "monitor":
        return "monitor_draft_card"
    return "direct_reply"


def _route_after_analyst(state: AgentState) -> str:
    if check_guardrails(state) is not None:
        return "force_answer"
    messages = state.get("messages") or []
    last_msg = messages[-1] if messages else None
    tool_calls = getattr(last_msg, "tool_calls", None) or []
    if tool_calls:
        return "tools"
    return "synthesize"


def _route_after_tools(state: AgentState) -> str:
    if check_guardrails(state) is not None:
        return "force_answer"
    return "analyst"


# ---------------------------------------------------------------------------
# Graph builder & entrypoints
# ---------------------------------------------------------------------------


def build_chat_graph(*, checkpointer: BaseCheckpointSaver[Any] | None = None) -> Any:
    """Compile the ChatBI Olist LangGraph StateGraph (SSOT Section 5.1)."""
    builder: StateGraph[AgentState] = StateGraph(AgentState)

    builder.add_node("rewrite", rewrite_node)
    builder.add_node("route", route_node)
    builder.add_node("retrieve_knowledge", retrieve_knowledge_node)
    builder.add_node("analyst", analyst_node)
    builder.add_node("tools", tools_node)
    builder.add_node("synthesize", synthesize_node)
    builder.add_node("force_answer", force_answer_node)
    builder.add_node("create_report_card", create_report_card_node)
    builder.add_node("monitor_draft_card", monitor_draft_card_node)
    builder.add_node("direct_reply", direct_reply_node)

    builder.add_edge(START, "rewrite")
    builder.add_edge("rewrite", "route")
    builder.add_conditional_edges(
        "route",
        _route_after_classifier,
        {
            "retrieve_knowledge": "retrieve_knowledge",
            "create_report_card": "create_report_card",
            "monitor_draft_card": "monitor_draft_card",
            "direct_reply": "direct_reply",
        },
    )
    builder.add_edge("retrieve_knowledge", "analyst")
    builder.add_conditional_edges(
        "analyst",
        _route_after_analyst,
        {
            "tools": "tools",
            "synthesize": "synthesize",
            "force_answer": "force_answer",
        },
    )
    builder.add_conditional_edges(
        "tools",
        _route_after_tools,
        {
            "analyst": "analyst",
            "force_answer": "force_answer",
        },
    )
    builder.add_edge("synthesize", END)
    builder.add_edge("force_answer", END)
    builder.add_edge("create_report_card", END)
    builder.add_edge("monitor_draft_card", END)
    builder.add_edge("direct_reply", END)

    return builder.compile(checkpointer=checkpointer)


def get_compiled_chat_graph(*, use_checkpointer: bool = True) -> Any:
    """Compile the chat graph with the singleton PostgresSaver checkpointer."""
    cp = get_checkpointer() if use_checkpointer else None
    return build_chat_graph(checkpointer=cp)


def make_initial_state(
    *,
    run_id: str,
    user_id: int,
    user_role: str,
    seller_id: str | None,
    conversation_id: str,
    query: str,
    history_messages: list[dict[str, Any]] | None = None,
    interactive: bool = True,
    deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
    sim_now: str | None = None,
) -> AgentState:
    """Build initial AgentState dictionary for graph execution."""
    return {
        "run_id": run_id,
        "user_id": user_id,
        "user_role": user_role,
        "seller_id": seller_id,
        "conversation_id": conversation_id,
        "history_messages": list(history_messages or []),
        "messages": [HumanMessage(content=query)],
        "rewritten_query": query,
        "route": "analysis",
        "knowledge": {},
        "datasets": {},
        "charts": [],
        "evidence": [],
        "consecutive_failures": {},
        "step_count": 0,
        "deadline_ts": time.monotonic() + deadline_seconds,
        "interactive": interactive,
        "sim_now": sim_now or get_current_sim_now(),
        "cancel_reason": None,
        "final_answer": "",
        "card_payload": None,
        "last_tool_events": [],
    }


def run_analysis_noninteractive(
    query: str,
    *,
    user_id: int,
    user_role: str = "admin",
    seller_id: str | None = None,
    run_id: str | None = None,
    deadline_seconds: float = 90.0,
) -> dict[str, Any]:
    """Execute the analysis graph in non-interactive mode for reports and alert auto-diagnosis.

    Does NOT bind `ask_clarification` and never interrupts waiting for human input.
    """
    resolved_run_id = run_id or f"ni_{uuid.uuid4().hex[:12]}"
    graph = build_chat_graph(checkpointer=None)
    initial_state = make_initial_state(
        run_id=resolved_run_id,
        user_id=user_id,
        user_role=user_role,
        seller_id=seller_id,
        conversation_id="",
        query=query,
        history_messages=[],
        interactive=False,
        deadline_seconds=deadline_seconds,
    )
    final_state: dict[str, Any] = graph.invoke(
        initial_state,
        config={"configurable": {"thread_id": resolved_run_id}, "recursion_limit": 25},
    )
    answer = str(final_state.get("final_answer") or "")
    if not answer:
        for msg in reversed(final_state.get("messages") or []):
            if getattr(msg, "type", "") == "ai" and getattr(msg, "content", ""):
                answer = str(msg.content)
                break

    return {
        "run_id": resolved_run_id,
        "query": query,
        "answer": answer,
        "datasets": final_state.get("datasets") or {},
        "charts": final_state.get("charts") or [],
        "evidence": final_state.get("evidence") or [],
        "step_count": int(final_state.get("step_count") or 0),
        "cancel_reason": final_state.get("cancel_reason"),
        "status": "succeeded" if not final_state.get("cancel_reason") else "partial",
    }
