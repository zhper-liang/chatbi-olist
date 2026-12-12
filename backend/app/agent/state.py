"""AgentState and structured metadata TypedDict definitions (SSOT Section 5.3)."""

from __future__ import annotations

from typing import Annotated, Any, Literal, NotRequired, TypedDict

from langchain_core.messages import BaseMessage
from langgraph.graph.message import add_messages


class DatasetMeta(TypedDict, total=False):
    dataset_id: str
    row_count: int
    columns: list[str]
    dtypes: dict[str, str]
    preview_rows: list[dict[str, Any]]
    truncated: bool
    sql: str


class ChartMeta(TypedDict, total=False):
    chart_id: str
    title: str
    chart_type: str
    dataset_id: str
    option: dict[str, Any]


class Evidence(TypedDict, total=False):
    kind: str  # "dsl" | "sql" | "attribution" | "forecast" | "review"
    title: str
    sql: str
    dsl: dict[str, Any]
    dataset_id: str
    content: Any


class ToolEventRecord(TypedDict, total=False):
    tool: str
    tool_call_id: str
    args: dict[str, Any]
    ok: bool
    error: str | None
    attempt: int
    result_summary: dict[str, Any]
    is_sql_retry: bool


RouteType = Literal["analysis", "report", "monitor", "chitchat", "reject"]


class AgentState(TypedDict):
    run_id: str
    user_id: int
    user_role: str
    seller_id: str | None
    conversation_id: str
    history_messages: list[dict[str, Any]]
    messages: Annotated[list[BaseMessage], add_messages]
    rewritten_query: str
    route: RouteType
    knowledge: dict[str, Any]
    datasets: dict[str, DatasetMeta]
    charts: list[ChartMeta]
    evidence: list[Evidence]
    consecutive_failures: dict[str, int]
    step_count: int
    deadline_ts: float
    interactive: bool
    sim_now: str
    cancel_reason: NotRequired[str | None]
    final_answer: NotRequired[str]
    card_payload: NotRequired[dict[str, Any] | None]
    last_tool_events: NotRequired[list[ToolEventRecord]]
