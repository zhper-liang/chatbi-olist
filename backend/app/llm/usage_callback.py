"""LangChain callback handler persisting every LLM invocation to `app.llm_calls`."""

from __future__ import annotations

import time
from decimal import Decimal
from typing import Any
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.outputs import LLMResult

from app.core.database import sync_session_scope
from app.core.logging import get_logger
from app.models import LLMCall

logger = get_logger(__name__)


class LLMUsageCallbackHandler(BaseCallbackHandler):
    """Records token usage, latency, cost, and ok/error status into `app.llm_calls`."""

    def __init__(self, *, run_id: str | None, task: str, persist: bool = True):
        super().__init__()
        self.run_id = run_id
        self.task = task
        self.persist = persist
        self._starts: dict[UUID, tuple[float, str]] = {}
        self.records: list[dict[str, Any]] = []

    def on_chat_model_start(
        self,
        serialized: dict[str, Any],
        messages: list[list[Any]],
        *,
        run_id: UUID,
        **kwargs: Any,
    ) -> None:
        model = (
            kwargs.get("invocation_params", {}).get("model")
            or kwargs.get("invocation_params", {}).get("model_name")
            or serialized.get("kwargs", {}).get("model_name")
            or serialized.get("kwargs", {}).get("model")
            or "unknown"
        )
        self._starts[run_id] = (time.perf_counter(), str(model))

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: Any) -> None:
        t0, model = self._starts.pop(run_id, (time.perf_counter(), "unknown"))
        latency_ms = max(0, int((time.perf_counter() - t0) * 1000))

        tokens_in = 0
        tokens_out = 0
        cost = Decimal("0")

        llm_output = response.llm_output or {}
        if llm_output.get("model_name"):
            model = str(llm_output["model_name"])
        usage = llm_output.get("token_usage") or {}
        if usage:
            tokens_in = int(usage.get("prompt_tokens", 0) or 0)
            tokens_out = int(usage.get("completion_tokens", 0) or 0)
            if usage.get("cost") is not None:
                cost = Decimal(str(usage["cost"]))

        # Also inspect first generation message metadata (ChatOpenAI / FakeChatModel)
        if response.generations and response.generations[0]:
            gen = response.generations[0][0]
            msg = getattr(gen, "message", None)
            if msg is not None:
                um = getattr(msg, "usage_metadata", None) or {}
                rm = getattr(msg, "response_metadata", None) or {}
                if tokens_in == 0:
                    tokens_in = int(um.get("input_tokens", 0) or 0)
                if tokens_out == 0:
                    tokens_out = int(um.get("output_tokens", 0) or 0)
                if rm.get("model_name"):
                    model = str(rm["model_name"])
                rm_usage = rm.get("token_usage") or {}
                if cost == Decimal("0") and rm_usage.get("cost") is not None:
                    cost = Decimal(str(rm_usage["cost"]))

        self._record(
            model=model,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            latency_ms=latency_ms,
            cost=cost,
            ok=True,
            error=None,
        )

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        t0, model = self._starts.pop(run_id, (time.perf_counter(), "unknown"))
        latency_ms = max(0, int((time.perf_counter() - t0) * 1000))
        self._record(
            model=model,
            tokens_in=0,
            tokens_out=0,
            latency_ms=latency_ms,
            cost=Decimal("0"),
            ok=False,
            error=f"{type(error).__name__}: {error}"[:1000],
        )

    def _record(
        self,
        *,
        model: str,
        tokens_in: int,
        tokens_out: int,
        latency_ms: int,
        cost: Decimal,
        ok: bool,
        error: str | None,
    ) -> None:
        item = {
            "run_id": self.run_id,
            "task": self.task,
            "model": model,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "latency_ms": latency_ms,
            "cost": cost,
            "ok": ok,
            "error": error,
        }
        self.records.append(item)
        if not self.persist:
            return
        try:
            with sync_session_scope() as session:
                session.add(LLMCall(**item))
        except Exception as exc:
            logger.warning("llm_call_persist_failed", error=str(exc), task=self.task)
