"""LLM Gateway with strict model-specific reasoning_effort validation and fallbacks.

Per SSOT Section 2.1-2.3:
- `amd/Qwen4-35B-A3B` supports reasoning_effort in {"none", "low", "high", "xhigh"} (NO "medium").
- `amd/Qwen3.8-Flash-Next` supports reasoning_effort in {"low", "medium", "xhigh"} (NO "high", NO "none").
- Never pass small `max_tokens` when reasoning is enabled (shared budget causes empty content).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from langchain_core.messages import BaseMessage
from langchain_core.runnables import Runnable
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from app.core.config import Settings, get_settings
from app.llm.fake_llm import FakeChatModel, ScriptedResponse

MODEL_ALLOWED_EFFORTS: dict[str, frozenset[str]] = {
    "amd/Qwen4-35B-A3B": frozenset({"none", "low", "high", "xhigh"}),
    "amd/Qwen3.8-Flash-Next": frozenset({"low", "medium", "xhigh"}),
}


@dataclass(frozen=True)
class ModelRouteSpec:
    primary_slot: str  # "main" | "fast"
    primary_effort: str
    fallback_slot: str  # "main" | "fast"
    fallback_effort: str


TASK_ROUTING: dict[str, ModelRouteSpec] = {
    "rewrite": ModelRouteSpec("fast", "low", "main", "none"),
    "route": ModelRouteSpec("fast", "low", "main", "none"),
    "tag_reviews": ModelRouteSpec("fast", "low", "main", "none"),
    "analyst": ModelRouteSpec("main", "low", "fast", "low"),
    "dsl": ModelRouteSpec("main", "low", "fast", "low"),
    "nl2sql": ModelRouteSpec("main", "low", "fast", "low"),
    "sql_retry": ModelRouteSpec("main", "high", "fast", "medium"),
    "synthesize": ModelRouteSpec("main", "low", "fast", "medium"),
    "force_answer": ModelRouteSpec("main", "low", "fast", "medium"),
    "direct_reply": ModelRouteSpec("main", "low", "fast", "medium"),
    "report": ModelRouteSpec("main", "low", "fast", "medium"),
    "rule_extract": ModelRouteSpec("main", "low", "fast", "medium"),
}


def validate_model_effort(model_id: str, effort: str) -> str:
    """Validate that `effort` is legal for `model_id` so fallbacks never send invalid tiers."""
    allowed = MODEL_ALLOWED_EFFORTS.get(model_id)
    if allowed is not None and effort not in allowed:
        raise ValueError(
            f"Illegal reasoning_effort='{effort}' for model '{model_id}'. "
            f"Allowed values: {sorted(allowed)}"
        )
    return effort


def _resolve_slot_model(slot: str, settings: Settings) -> str:
    return settings.llm_model_main if slot == "main" else settings.llm_model_fast


def _build_chat_openai(
    *,
    model_id: str,
    effort: str,
    streaming: bool,
    settings: Settings,
    temperature: float = 0.0,
) -> ChatOpenAI:
    validate_model_effort(model_id, effort)
    return ChatOpenAI(
        model=model_id,
        api_key=SecretStr(settings.llm_api_key or "dummy"),
        base_url=settings.llm_base_url,
        timeout=settings.llm_timeout_s,
        max_retries=1,
        streaming=streaming,
        stream_usage=True,
        temperature=temperature,
        # Intentionally omit max_tokens: reasoning_tokens share max_tokens quota on local gateway
        extra_body={"reasoning_effort": effort},
    )


def get_chat_model(
    task: str,
    *,
    streaming: bool = False,
    temperature: float = 0.0,
    settings: Settings | None = None,
    fake_script: list[ScriptedResponse] | None = None,
    with_fallback: bool = True,
) -> Runnable[Any, BaseMessage]:
    """Return configured primary (+ optional fallback) chat model for the given task."""
    cfg = settings or get_settings()
    if cfg.llm_mode == "fake":
        return FakeChatModel(
            task=task,
            streaming_enabled=streaming,
            script=fake_script or [],
        )

    spec = TASK_ROUTING.get(task, TASK_ROUTING["analyst"])
    primary_model = _resolve_slot_model(spec.primary_slot, cfg)
    primary = _build_chat_openai(
        model_id=primary_model,
        effort=spec.primary_effort,
        streaming=streaming,
        settings=cfg,
        temperature=temperature,
    )
    if not with_fallback:
        return primary

    fallback_model = _resolve_slot_model(spec.fallback_slot, cfg)
    fallback = _build_chat_openai(
        model_id=fallback_model,
        effort=spec.fallback_effort,
        streaming=streaming,
        settings=cfg,
        temperature=temperature,
    )
    return primary.with_fallbacks([fallback])


def extract_cost_and_reasoning(message: BaseMessage) -> tuple[float | None, str | None]:
    """Extract gateway-specific `usage.cost` and `message.reasoning` when present."""
    rm = getattr(message, "response_metadata", None) or {}
    ak = getattr(message, "additional_kwargs", None) or {}
    usage = rm.get("token_usage") or {}
    cost = usage.get("cost")
    reasoning = ak.get("reasoning") or rm.get("reasoning")
    return (float(cost) if cost is not None else None, str(reasoning) if reasoning else None)
