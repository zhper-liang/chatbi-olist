"""Unit tests for Feishu SDK (`lark-oapi`) bot integration service."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.core.config import Settings
from app.services.feishu_service import (
    FeishuBotHandler,
    FeishuConfigError,
    MessageDeduplicator,
    build_feishu_alert_card,
    build_interactive_card,
    build_lark_client,
    parse_incoming_message,
    strip_bot_mentions,
)


def _make_settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "jwt_secret": "test-secret-key-at-least-32-bytes-long",
        "feishu_app_id": "cli_test123456",
        "feishu_app_secret": "secret_test_value",
        "feishu_domain": "https://open.feishu.cn",
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


def test_build_lark_client_requires_credentials() -> None:
    cfg = _make_settings(feishu_app_id="", feishu_app_secret="")
    with pytest.raises(FeishuConfigError):
        build_lark_client(cfg)


def test_strip_bot_mentions() -> None:
    mentions = [SimpleNamespace(key="@_user_1", name="ChatBI Olist 机器人")]
    cleaned = strip_bot_mentions("@_user_1   /ping   @_user_2 ", mentions)
    assert cleaned == "/ping"


def test_parse_incoming_text_message() -> None:
    event = SimpleNamespace(
        header=SimpleNamespace(event_id="evt_001"),
        event=SimpleNamespace(
            sender=SimpleNamespace(sender_id=SimpleNamespace(open_id="ou_sender_1")),
            message=SimpleNamespace(
                message_id="om_msg_1",
                chat_id="oc_chat_1",
                chat_type="group",
                message_type="text",
                content=json.dumps({"text": "@_user_1 2018年GMV前5州"}),
                mentions=[SimpleNamespace(key="@_user_1")],
            ),
        ),
    )
    parsed = parse_incoming_message(event)  # type: ignore[arg-type]
    assert parsed is not None
    assert parsed.event_id == "evt_001"
    assert parsed.message_id == "om_msg_1"
    assert parsed.chat_id == "oc_chat_1"
    assert parsed.chat_type == "group"
    assert parsed.sender_open_id == "ou_sender_1"
    assert parsed.clean_text == "2018年GMV前5州"


def test_message_deduplicator() -> None:
    dedup = MessageDeduplicator(ttl_seconds=60.0, max_size=3)
    assert dedup.seen_or_add("m1") is False
    assert dedup.seen_or_add("m1") is True
    assert dedup.seen_or_add("m2") is False
    assert dedup.seen_or_add("m3") is False
    assert dedup.seen_or_add("m4") is False
    assert dedup.seen_or_add("m2") is True


def test_build_interactive_and_alert_cards() -> None:
    card = build_interactive_card("测试标题", "**正文**", template="green", footer="页脚")
    assert card["header"]["template"] == "green"
    assert card["header"]["title"]["content"] == "测试标题"
    assert len(card["elements"]) == 3

    alert_card = build_feishu_alert_card(
        {
            "rule_id": 7,
            "alert_event_id": 42,
            "rule_name": "延迟率告警",
            "metric_value": 0.15,
            "operator": ">",
            "threshold": 0.1,
            "triggered_at": "2018-08-31T00:00:00",
            "diagnosis_summary": "SP 州履约延迟上升",
        }
    )
    assert alert_card["header"]["template"] == "red"
    assert "延迟率告警" in alert_card["header"]["title"]["content"]
    assert "SP 州履约延迟上升" in alert_card["elements"][0]["content"]


def test_handler_ping_command_replies_with_card() -> None:
    cfg = _make_settings()
    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.success.return_value = True
    mock_resp.code = 0
    mock_resp.msg = "ok"
    mock_resp.get_log_id.return_value = "log_test_1"
    mock_resp.data = SimpleNamespace(message_id="om_reply_1")
    mock_client.im.v1.message.reply.return_value = mock_resp

    handler = FeishuBotHandler(client=mock_client, settings=cfg)
    try:
        event = SimpleNamespace(
            header=SimpleNamespace(event_id="evt_ping"),
            event=SimpleNamespace(
                sender=SimpleNamespace(sender_id=SimpleNamespace(open_id="ou_user_1")),
                message=SimpleNamespace(
                    message_id="om_ping_1",
                    chat_id="oc_p2p_1",
                    chat_type="p2p",
                    message_type="text",
                    content=json.dumps({"text": "/ping"}),
                    mentions=[],
                ),
            ),
        )
        msg = parse_incoming_message(event)  # type: ignore[arg-type]
        assert msg is not None
        handler._process_message(msg)

        assert mock_client.im.v1.message.reply.call_count == 1
        req = mock_client.im.v1.message.reply.call_args[0][0]
        assert req.message_id == "om_ping_1"
        assert req.request_body.msg_type == "interactive"
        payload = json.loads(req.request_body.content)
        assert "PONG" in payload["header"]["title"]["content"]
    finally:
        handler.shutdown()
