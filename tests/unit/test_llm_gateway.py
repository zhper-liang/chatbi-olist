"""Unit tests for LLM Gateway effort validation, fallback mapping, FakeChatModel, and usage callback."""

from __future__ import annotations

import json

import pytest
from langchain_core.messages import HumanMessage

from app.core.config import Settings
from app.llm import (
    TASK_ROUTING,
    FakeChatModel,
    LLMUsageCallbackHandler,
    ScriptedResponse,
    get_chat_model,
    validate_model_effort,
)


def test_validate_model_effort_enforces_legal_tiers() -> None:
    # Qwen4-35B-A3B: none, low, high, xhigh (NO medium)
    for tier in ("none", "low", "high", "xhigh"):
        assert validate_model_effort("amd/Qwen4-35B-A3B", tier) == tier
    with pytest.raises(ValueError, match="Illegal reasoning_effort"):
        validate_model_effort("amd/Qwen4-35B-A3B", "medium")

    # Flash-Next: low, medium, xhigh (NO high, NO none)
    for tier in ("low", "medium", "xhigh"):
        assert validate_model_effort("amd/Qwen3.8-Flash-Next", tier) == tier
    with pytest.raises(ValueError, match="Illegal reasoning_effort"):
        validate_model_effort("amd/Qwen3.8-Flash-Next", "high")
    with pytest.raises(ValueError, match="Illegal reasoning_effort"):
        validate_model_effort("amd/Qwen3.8-Flash-Next", "none")


def test_all_task_routes_build_valid_primary_and_fallback_models() -> None:
    cfg = Settings(
        llm_mode="real",
        llm_api_key="sk-test-placeholder",
        llm_model_main="amd/Qwen4-35B-A3B",
        llm_model_fast="amd/Qwen3.8-Flash-Next",
    )
    for task_name in TASK_ROUTING:
        model = get_chat_model(task_name, streaming=(task_name == "synthesize"), settings=cfg)
        # RunnableWithFallbacks has .runnable and .fallbacks
        primary = model.runnable  # type: ignore[attr-defined]
        fallbacks = model.fallbacks  # type: ignore[attr-defined]
        assert len(fallbacks) == 1
        # Reasoning tokens share max_tokens quota: never set a tiny max_tokens
        assert primary.max_tokens is None
        assert fallbacks[0].max_tokens is None


def test_fake_chat_model_routing_tools_streaming_and_callback() -> None:
    cfg = Settings(llm_mode="fake")
    cb = LLMUsageCallbackHandler(run_id="run_test_1", task="route", persist=False)

    route_model = get_chat_model("route", settings=cfg)
    assert isinstance(route_model, FakeChatModel)
    out = route_model.invoke([HumanMessage(content="帮我生成一份2018 Q2经营研报")], config={"callbacks": [cb]})
    assert json.loads(str(out.content))["route"] == "report"
    assert len(cb.records) == 1
    assert cb.records[0]["ok"] is True
    assert cb.records[0]["tokens_in"] == 120
    assert cb.records[0]["tokens_out"] == 45

    scripted = get_chat_model(
        "analyst",
        settings=cfg,
        fake_script=[
            ScriptedResponse(
                content="",
                tool_calls=[{"name": "query_metric", "args": {"metrics": ["gmv"]}}],
            )
        ],
    )
    bound = scripted.bind_tools([{"name": "query_metric"}])
    res = bound.invoke([HumanMessage(content="查询总GMV")])
    assert len(res.tool_calls) == 1
    assert res.tool_calls[0]["name"] == "query_metric"

    stream_model = get_chat_model(
        "synthesize",
        streaming=True,
        settings=cfg,
        fake_script=[ScriptedResponse(content="第一季度GMV表现稳健增长。")],
    )
    chunks = list(stream_model.stream([HumanMessage(content="总结")]))
    assert len(chunks) > 1
    assert "".join(str(c.content) for c in chunks) == "第一季度GMV表现稳健增长。"
