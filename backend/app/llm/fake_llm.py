"""Deterministic FakeChatModel for unit/integration tests and Locust concurrency load tests."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, ToolCall
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.runnables import Runnable
from langchain_core.tools import BaseTool
from pydantic import Field


@dataclass
class ScriptedResponse:
    content: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    reasoning: str | None = None
    tokens_in: int = 120
    tokens_out: int = 45
    cost: float = 0.00001


class FakeChatModel(BaseChatModel):
    """OpenAI-compatible deterministic mock model with tool binding and token streaming."""

    task: str = "analyst"
    model_name: str = "fake/chatbi-model"
    streaming_enabled: bool = False
    script: list[ScriptedResponse] = Field(default_factory=list)
    bound_tools: list[str] = Field(default_factory=list)
    call_index: int = 0

    @property
    def _llm_type(self) -> str:
        return "fake-chatbi"

    @property
    def _identifying_params(self) -> dict[str, Any]:
        return {"model_name": self.model_name, "task": self.task}

    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type | Any | BaseTool],
        *,
        tool_choice: str | None = None,
        **kwargs: Any,
    ) -> Runnable[Any, AIMessage]:
        names: list[str] = []
        for t in tools:
            if hasattr(t, "name"):
                names.append(str(t.name))
            elif isinstance(t, dict) and "function" in t:
                names.append(str(t["function"].get("name", "")))
            elif isinstance(t, dict) and "name" in t:
                names.append(str(t["name"]))
        return FakeChatModel(
            task=self.task,
            model_name=self.model_name,
            streaming_enabled=self.streaming_enabled,
            script=list(self.script),
            bound_tools=names,
            call_index=self.call_index,
        )

    def _next_response(self, messages: list[BaseMessage]) -> ScriptedResponse:
        if self.script:
            idx = min(self.call_index, len(self.script) - 1)
            self.call_index += 1
            return self.script[idx]

        last_text = str(messages[-1].content) if messages else ""
        if self.task == "rewrite":
            return ScriptedResponse(content=last_text)
        if self.task == "route":
            low = last_text.lower()
            if "研报" in last_text or "报告" in last_text:
                route = "report"
            elif "监控" in last_text or "告警" in last_text or "预警" in last_text:
                route = "monitor"
            elif any(w in low for w in ("你好", "hello", "hi", "谢谢")):
                route = "chitchat"
            else:
                route = "analysis"
            return ScriptedResponse(content=json.dumps({"route": route}, ensure_ascii=False))
        if self.task in {"synthesize", "force_answer", "direct_reply"}:
            return ScriptedResponse(
                content=f"[Fake:{self.task}] 已根据查询结果完成分析总结。"
            )
        return ScriptedResponse(content=f"[Fake:{self.task}] OK")

    def _to_ai_message(self, resp: ScriptedResponse) -> AIMessage:
        formatted_tcs: list[ToolCall] = []
        for tc in resp.tool_calls:
            formatted_tcs.append(
                ToolCall(
                    name=tc["name"],
                    args=tc.get("args", {}),
                    id=tc.get("id", f"call_{uuid.uuid4().hex[:12]}"),
                )
            )
        return AIMessage(
            content=resp.content,
            tool_calls=formatted_tcs,
            additional_kwargs={"reasoning": resp.reasoning} if resp.reasoning else {},
            response_metadata={
                "model_name": self.model_name,
                "token_usage": {
                    "prompt_tokens": resp.tokens_in,
                    "completion_tokens": resp.tokens_out,
                    "total_tokens": resp.tokens_in + resp.tokens_out,
                    "cost": resp.cost,
                },
            },
            usage_metadata={
                "input_tokens": resp.tokens_in,
                "output_tokens": resp.tokens_out,
                "total_tokens": resp.tokens_in + resp.tokens_out,
            },
        )

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        resp = self._next_response(messages)
        ai_msg = self._to_ai_message(resp)
        return ChatResult(
            generations=[ChatGeneration(message=ai_msg)],
            llm_output={
                "model_name": self.model_name,
                "token_usage": ai_msg.response_metadata["token_usage"],
            },
        )

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        resp = self._next_response(messages)
        if resp.tool_calls or not resp.content:
            ai_msg = self._to_ai_message(resp)
            chunk = AIMessageChunk(
                content=ai_msg.content,
                tool_calls=ai_msg.tool_calls,
                response_metadata=ai_msg.response_metadata,
                usage_metadata=ai_msg.usage_metadata,
            )
            yield ChatGenerationChunk(message=chunk)
            return

        # Emit deterministic small chunks to exercise SSE token streaming
        step = 4
        text = resp.content
        for i in range(0, len(text), step):
            piece = text[i : i + step]
            is_last = i + step >= len(text)
            chunk = AIMessageChunk(
                content=piece,
                response_metadata=(
                    {
                        "model_name": self.model_name,
                        "token_usage": {
                            "prompt_tokens": resp.tokens_in,
                            "completion_tokens": resp.tokens_out,
                            "total_tokens": resp.tokens_in + resp.tokens_out,
                            "cost": resp.cost,
                        },
                    }
                    if is_last
                    else {}
                ),
                usage_metadata=(
                    {
                        "input_tokens": resp.tokens_in,
                        "output_tokens": resp.tokens_out,
                        "total_tokens": resp.tokens_in + resp.tokens_out,
                    }
                    if is_last
                    else None
                ),
            )
            if run_manager:
                run_manager.on_llm_new_token(piece)
            yield ChatGenerationChunk(message=chunk)
