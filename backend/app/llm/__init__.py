"""LLM Gateway package: task-routed chat models, fallbacks, telemetry, cache & fake mode."""

from app.llm.fake_llm import FakeChatModel, ScriptedResponse
from app.llm.gateway import (
    MODEL_ALLOWED_EFFORTS,
    TASK_ROUTING,
    extract_cost_and_reasoning,
    get_chat_model,
    validate_model_effort,
)
from app.llm.usage_callback import LLMUsageCallbackHandler

__all__ = [
    "FakeChatModel",
    "ScriptedResponse",
    "MODEL_ALLOWED_EFFORTS",
    "TASK_ROUTING",
    "extract_cost_and_reasoning",
    "get_chat_model",
    "validate_model_effort",
    "LLMUsageCallbackHandler",
]
