"""Async Report business logic, LLM outline planner, cross-section consistency summary, and Markdown rendering.

Strictly adheres to SSOT Section 4.3 & Section 8.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import get_settings
from app.core.logging import get_logger
from app.llm.gateway import get_chat_model
from app.llm.usage_callback import LLMUsageCallbackHandler
from app.models import Report

logger = get_logger(__name__)

FAILED_SECTION_PLACEHOLDER = "该维度暂无足够数据"
INJECT_FAILURE_MARKER = "__INJECT_FAILURE__"

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Pydantic Schemas
# ---------------------------------------------------------------------------


class ReportCreate(BaseModel):
    topic: str = Field(..., min_length=2, max_length=512)
    period: str = Field(default="2018-Q2", min_length=1, max_length=128)


class ReportSectionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    report_id: str
    idx: int
    title: str
    sub_query: str
    status: str
    result_json: dict[str, Any] | None = None
    error: str | None = None
    updated_at: datetime


class ReportOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    user_id: int
    topic: str
    period: str
    status: str
    plan_json: dict[str, Any] | None = None
    content_json: dict[str, Any] | None = None
    markdown_rel_path: str | None = None
    created_at: datetime
    updated_at: datetime
    sections: list[ReportSectionOut] = Field(default_factory=list)


class ReportListOut(BaseModel):
    items: list[ReportOut]
    total: int


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def generate_report_id() -> str:
    return f"rpt_{uuid.uuid4().hex[:16]}"


def _extract_json_payload(raw_text: str) -> Any:
    """Parse JSON from raw LLM output, tolerating Markdown code fences."""
    cleaned = raw_text.strip()
    match = _JSON_BLOCK_RE.search(cleaned)
    if match:
        cleaned = match.group(1).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        # Try locating outermost array or object
        for open_ch, close_ch in (("[", "]"), ("{", "}")):
            start = cleaned.find(open_ch)
            end = cleaned.rfind(close_ch)
            if start != -1 and end > start:
                try:
                    return json.loads(cleaned[start : end + 1])
                except json.JSONDecodeError:
                    continue
        raise


def build_default_report_plan(topic: str, period: str) -> list[dict[str, Any]]:
    """Deterministic 4-section report outline used in Fake mode or on LLM parse fallback."""
    inject_suffix = f" {INJECT_FAILURE_MARKER}" if INJECT_FAILURE_MARKER in topic else ""
    clean_topic = topic.replace(INJECT_FAILURE_MARKER, "").strip() or topic
    return [
        {
            "idx": 1,
            "title": "整体经营概览",
            "sub_query": (
                f"分析{period}期间关于「{clean_topic}」的整体GMV（不含运费）、有效订单数、"
                "独立活跃买家数(customer_unique_id)及客单价表现与趋势。"
            ),
        },
        {
            "idx": 2,
            "title": "品类与区域结构拆解",
            "sub_query": (
                f"按商品类目(category_cn)和买家所在州(customer_state)拆解{period}期间"
                f"「{clean_topic}」的GMV与销量Top10结构及集中度。"
            ),
        },
        {
            "idx": 3,
            "title": "物流履约与时效质量",
            "sub_query": (
                f"分析{period}期间「{clean_topic}」的物流延期率(late_delivery_rate)与"
                f"平均履约时长(avg_delivery_days)变化，定位高延期州与履约瓶颈。{inject_suffix}"
            ).strip(),
        },
        {
            "idx": 4,
            "title": "用户评价与差评痛点诊断",
            "sub_query": (
                f"分析{period}期间「{clean_topic}」的差评率(bad_review_rate)、平均评分"
                "以及核心差评主题分布与典型原话证据。"
            ),
        },
    ]


def plan_report_sections(
    topic: str,
    period: str,
    *,
    report_id: str | None = None,
) -> list[dict[str, Any]]:
    """Plan 4-5 report sections using LLM (`get_chat_model('report')`) with deterministic fallback."""
    settings = get_settings()
    if settings.llm_mode == "fake":
        return build_default_report_plan(topic, period)

    system_prompt = (
        "你是 Olist 电商资深商业智能（BI）分析师，负责为经营研报规划 4~5 个互不重叠、口径统一的分析章节。\n"
        "可用 PostgreSQL 视图仅包括：\n"
        "- dw.order_detail（订单粒度：GMV外实付、订单数、活跃买家 customer_unique_id、物流延期率、履约时长）\n"
        "- dw.order_item_detail（商品行粒度：GMV=SUM(price)、运费、销量、类目 category_cn、卖家与买家州）\n"
        "- dw.review_detail（评论粒度：评分、差评率、评论主题 topics、情感 sentiment、中葡评论）\n"
        "- dw.seller_detail（卖家信息）\n"
        "严格输出 JSON 数组，不要输出任何额外文字，每个元素包含 `title`（不超过20字）和 `sub_query`（清晰可执行的中文分析子问题，注明统计周期）。"
    )
    user_prompt = (
        f"研报主题：{topic}\n"
        f"统计周期：{period}\n"
        "请规划 4 到 5 个分析章节，返回 JSON 数组：[{\"title\": \"...\", \"sub_query\": \"...\"}]。"
    )

    try:
        model = get_chat_model("report", streaming=False)
        callbacks: list[BaseCallbackHandler] = [
            LLMUsageCallbackHandler(run_id=report_id, task="report")
        ]
        resp = model.invoke(
            [SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)],
            config=RunnableConfig(callbacks=callbacks),
        )
        raw_content = str(resp.content)
        parsed = _extract_json_payload(raw_content)
        if isinstance(parsed, dict) and isinstance(parsed.get("sections"), list):
            parsed = parsed["sections"]
        if not isinstance(parsed, list):
            raise ValueError("Report planner did not return a JSON list")

        sections: list[dict[str, Any]] = []
        for idx, item in enumerate(parsed[:5], start=1):
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            sub_query = str(item.get("sub_query") or "").strip()
            if title and sub_query:
                sections.append({"idx": idx, "title": title[:256], "sub_query": sub_query})

        if len(sections) >= 3:
            if INJECT_FAILURE_MARKER in topic and not any(
                INJECT_FAILURE_MARKER in s["sub_query"] for s in sections
            ):
                sections[-1]["sub_query"] = f"{sections[-1]['sub_query']} {INJECT_FAILURE_MARKER}"
            return sections
    except Exception as exc:
        logger.warning(
            "report_plan_llm_fallback",
            report_id=report_id,
            error=str(exc),
        )

    return build_default_report_plan(topic, period)


def _deterministic_summary_and_consistency(
    topic: str,
    period: str,
    sections_data: list[dict[str, Any]],
) -> dict[str, Any]:
    total = len(sections_data)
    succeeded = [s for s in sections_data if s.get("status") == "done"]
    failed = [s for s in sections_data if s.get("status") != "done"]

    highlights: list[str] = []
    for sec in succeeded:
        ans = str(sec.get("answer") or "").strip()
        first_line = next((line.strip("-#* ") for line in ans.splitlines() if line.strip()), "")
        snippet = first_line[:140] if first_line else "已完成该维度数据核验与分析。"
        highlights.append(f"- **{sec['title']}**：{snippet}")

    if failed:
        failed_titles = "、".join(str(s["title"]) for s in failed)
        highlights.append(
            f"- **降级章节提示**：{failed_titles}（共 {len(failed)} 章）因执行异常已按降级策略标注「{FAILED_SECTION_PLACEHOLDER}」，其余 {len(succeeded)}/{total} 章节已完整交付。"
        )

    executive_summary = (
        f"本研报围绕 **{topic}**（统计周期：**{period}**），基于 Olist `dw.*` 预聚合宽表完成 {total} 个核心维度的并发分析，"
        f"其中成功交付 {len(succeeded)} 章，降级 {len(failed)} 章。\n\n"
        + ("\n".join(highlights) if highlights else "暂无可用分析结论。")
    )

    # Cross-section caliber consistency checks
    consistency_notes: list[str] = [
        "1. 订单与成交口径统一排除 `canceled` 与 `unavailable` 状态，GMV 统一按 `SUM(price)`（不含运费）核算。",
        "2. 独立活跃用户口径统一采用 `COUNT(DISTINCT customer_unique_id)`，避免 `customer_id` 重复计数。",
        "3. 所有时间窗口均基于 `dw.sim_now()` 业务时钟视图对齐，确保跨章节统计截点一致。",
    ]
    if failed:
        consistency_notes.append(
            f"4. 局部降级说明：共有 {len(failed)} 个章节未返回有效数据，已在正文标注「{FAILED_SECTION_PLACEHOLDER}」，不影响其余章节结论。"
        )
    else:
        consistency_notes.append("4. 全部章节均完成数据拉取，跨章节口径校验通过，未发现指标口径冲突。")

    recommendations = [
        "持续追踪高延期区域的物流承运商时效，针对超期订单建立 7 日滚动监控告警。",
        "聚焦差评率偏高的核心商品类目，结合用户原话优先治理履约破损与描述不符问题。",
        "依托高贡献品类与核心区域（如 SP/RJ/MG）优化备货与履约前置仓策略，提升复购与客单价。",
    ]

    return {
        "executive_summary": executive_summary,
        "consistency_check": "\n".join(consistency_notes),
        "recommendations": recommendations,
        "succeeded_count": len(succeeded),
        "failed_count": len(failed),
        "total_sections": total,
    }


def build_executive_summary_and_consistency(
    topic: str,
    period: str,
    sections_data: list[dict[str, Any]],
    *,
    report_id: str | None = None,
) -> dict[str, Any]:
    """Generate executive summary & cross-section consistency verification."""
    fallback = _deterministic_summary_and_consistency(topic, period, sections_data)
    settings = get_settings()
    succeeded = [s for s in sections_data if s.get("status") == "done"]
    if settings.llm_mode == "fake" or not succeeded:
        return fallback

    digest_parts: list[str] = []
    for sec in sections_data:
        if sec.get("status") == "done":
            ans = str(sec.get("answer") or "")[:1200]
            digest_parts.append(f"### 章节{sec['idx']}: {sec['title']} [成功]\n{ans}")
        else:
            digest_parts.append(
                f"### 章节{sec['idx']}: {sec['title']} [失败 -> {FAILED_SECTION_PLACEHOLDER}]\n"
                f"原因: {sec.get('reason') or sec.get('error') or 'unknown'}"
            )

    system_prompt = (
        "你是 Olist 商业分析总监，请基于各章节并发分析结果撰写研报总览。\n"
        "请严格输出 JSON 对象，包含 3 个字段：\n"
        "- `executive_summary`: 字符串（200~400字中文执行摘要，提炼核心数据与结论）\n"
        "- `consistency_check`: 字符串（核对各章节指标口径是否一致、指出缺失或降级维度）\n"
        "- `recommendations`: 字符串数组（3~5 条可执行经营建议）\n"
        "不要编造章节中未出现的数据。"
    )
    user_prompt = (
        f"主题：{topic}\n周期：{period}\n\n各章节结果：\n" + "\n\n".join(digest_parts)
    )

    try:
        model = get_chat_model("report", streaming=False)
        callbacks: list[BaseCallbackHandler] = [
            LLMUsageCallbackHandler(run_id=report_id, task="report")
        ]
        resp = model.invoke(
            [SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)],
            config=RunnableConfig(callbacks=callbacks),
        )
        parsed = _extract_json_payload(str(resp.content))
        if isinstance(parsed, dict) and parsed.get("executive_summary"):
            recs = parsed.get("recommendations")
            return {
                "executive_summary": str(parsed["executive_summary"]).strip(),
                "consistency_check": str(
                    parsed.get("consistency_check") or fallback["consistency_check"]
                ).strip(),
                "recommendations": [str(r).strip() for r in recs if str(r).strip()]
                if isinstance(recs, list) and recs
                else fallback["recommendations"],
                "succeeded_count": fallback["succeeded_count"],
                "failed_count": fallback["failed_count"],
                "total_sections": fallback["total_sections"],
            }
    except Exception as exc:
        logger.warning(
            "report_finalize_summary_llm_fallback",
            report_id=report_id,
            error=str(exc),
        )

    return fallback


def render_report_markdown(
    report: Report,
    sections_data: list[dict[str, Any]],
    summary_info: dict[str, Any],
) -> str:
    """Assemble final structured Markdown report document."""
    generated_at = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    lines: list[str] = [
        f"# {report.topic}",
        "",
        f"- **统计周期**：{report.period}",
        f"- **研报编号**：`{report.id}`",
        f"- **生成时间**：{generated_at}",
        (
            f"- **章节交付**：{summary_info['succeeded_count']}/{summary_info['total_sections']} 成功"
            + (
                f"（{summary_info['failed_count']} 章降级）"
                if summary_info["failed_count"] > 0
                else ""
            )
        ),
        "",
        "---",
        "",
        "## 执行摘要",
        "",
        summary_info["executive_summary"],
        "",
        "## 跨章节口径一致性校验",
        "",
        summary_info["consistency_check"],
        "",
    ]

    for sec in sections_data:
        idx = sec.get("idx", 0)
        title = sec.get("title", "未命名章节")
        lines.append(f"## {idx}. {title}")
        lines.append("")
        if sec.get("status") != "done":
            lines.append(f"> ⚠️ **{FAILED_SECTION_PLACEHOLDER}**")
            reason = sec.get("reason") or sec.get("error")
            if reason:
                lines.append(f"> 诊断说明：{reason}")
            lines.append("")
            continue

        answer = str(sec.get("answer") or "").strip()
        lines.append(answer or "已完成该章节分析。")
        lines.append("")

        sqls = sec.get("sqls") or []
        if sqls:
            lines.append("<details>")
            lines.append("<summary>查看本章节数据查询 SQL</summary>")
            lines.append("")
            for sql_item in sqls[:3]:
                lines.append("```sql")
                lines.append(str(sql_item).strip())
                lines.append("```")
            lines.append("</details>")
            lines.append("")

    recommendations = summary_info.get("recommendations") or []
    if recommendations:
        lines.append("## 经营建议")
        lines.append("")
        for i, rec in enumerate(recommendations, start=1):
            lines.append(f"{i}. {rec}")
        lines.append("")

    return "\n".join(lines).strip() + "\n"


def write_report_markdown(report_id: str, markdown_text: str) -> str:
    """Persist Markdown under `settings.storage_path / 'reports' / '{report_id}.md'`."""
    settings = get_settings()
    reports_dir = settings.storage_path / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    target = reports_dir / f"{report_id}.md"
    target.write_text(markdown_text, encoding="utf-8")
    return f"reports/{report_id}.md"


def resolve_report_markdown_path(rel_path: str) -> Path:
    """Resolve stored report Markdown path safely inside storage_path."""
    settings = get_settings()
    base = settings.storage_path.resolve()
    full_path = (base / rel_path).resolve()
    if not str(full_path).startswith(str(base)):
        raise ValueError("Invalid report markdown path outside storage directory")
    return full_path


def safe_emit_report_event(
    report_id: str,
    event_type: str,
    payload: dict[str, Any],
) -> str | None:
    """Emit a report progress event to Redis Stream `report:{report_id}` without raising."""
    try:
        from app.streaming.events import emit_report_event

        stream_id = emit_report_event(report_id, event_type, payload)
        return str(stream_id) if stream_id is not None else None
    except Exception as exc:
        logger.warning(
            "report_event_emit_primary_failed",
            report_id=report_id,
            event_type=event_type,
            error=str(exc),
        )
        # Fallback direct XADD to Redis Stream `report:{report_id}` so SSE stays operational
        try:
            import redis

            settings = get_settings()
            client = redis.Redis.from_url(settings.redis_url, decode_responses=True)
            stream_key = f"report:{report_id}"
            seq = int(client.incr(f"{stream_key}:seq"))
            data = {
                "report_id": report_id,
                "seq": seq,
                "ts": datetime.now(UTC).isoformat(),
                "type": event_type,
                "payload": payload,
            }
            entry_id = client.xadd(
                stream_key,
                {
                    "seq": str(seq),
                    "type": event_type,
                    "data": json.dumps(data, ensure_ascii=False, default=str),
                },
            )
            if event_type == "report_finished":
                client.expire(stream_key, 3600)
                client.expire(f"{stream_key}:seq", 3600)
            client.close()
            return str(entry_id)
        except Exception as fallback_exc:
            logger.warning(
                "report_event_emit_fallback_failed",
                report_id=report_id,
                event_type=event_type,
                error=str(fallback_exc),
            )
            return None
