"""Feishu (Lark) Bot integration powered by the official `lark-oapi` Python SDK.

Supports:
- Outbound Open API calls via `lark.Client` (bot info probe, chat listing, text/card send & reply)
- Persistent WebSocket long-connection event intake via `lark.ws.Client` (`im.message.receive_v1`)
- Built-in diagnostic commands (`/ping`, `/status`, `/help`) and ChatBI Olist natural-language Q&A
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    ListChatRequest,
    P2ImMessageReceiveV1,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)

from app.core.config import Settings, get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_MENTION_KEY_RE = re.compile(r"@_user_\d+\s*")


class FeishuConfigError(RuntimeError):
    """Raised when required Feishu SDK credentials are missing."""


@dataclass(slots=True)
class IncomingFeishuMessage:
    event_id: str
    message_id: str
    chat_id: str
    chat_type: str
    message_type: str
    sender_open_id: str
    raw_text: str
    clean_text: str


class MessageDeduplicator:
    """Thread-safe TTL deduplicator to avoid double-processing retried Feishu events."""

    def __init__(self, *, ttl_seconds: float = 600.0, max_size: int = 2048) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_size = max_size
        self._lock = threading.Lock()
        self._seen: dict[str, float] = {}

    def seen_or_add(self, key: str) -> bool:
        """Return True if `key` was already seen within TTL; otherwise record it and return False."""
        if not key:
            return False
        now = time.monotonic()
        with self._lock:
            expired = [k for k, ts in self._seen.items() if now - ts > self._ttl_seconds]
            for k in expired:
                self._seen.pop(k, None)

            if key in self._seen:
                return True

            if len(self._seen) >= self._max_size:
                oldest_key = min(self._seen, key=self._seen.get)  # type: ignore[arg-type]
                self._seen.pop(oldest_key, None)
            self._seen[key] = now
            return False


def _require_feishu_settings(settings: Settings | None = None) -> Settings:
    cfg = settings or get_settings()
    if not cfg.feishu_app_id.strip() or not cfg.feishu_app_secret.strip():
        raise FeishuConfigError(
            "FEISHU_APP_ID and FEISHU_APP_SECRET must be configured in .env before using the Feishu SDK."
        )
    return cfg


def build_lark_client(
    settings: Settings | None = None,
    *,
    log_level: lark.LogLevel = lark.LogLevel.INFO,
) -> lark.Client:
    """Build an official `lark_oapi.Client` configured from application settings."""
    cfg = _require_feishu_settings(settings)
    return (
        lark.Client.builder()
        .app_id(cfg.feishu_app_id.strip())
        .app_secret(cfg.feishu_app_secret.strip())
        .domain(cfg.feishu_domain.strip() or lark.FEISHU_DOMAIN)
        .log_level(log_level)
        .build()
    )


def get_bot_info(client: lark.Client) -> dict[str, Any]:
    """Query `/open-apis/bot/v3/info` using tenant_access_token to verify credentials & Bot status."""
    request = (
        lark.BaseRequest.builder()
        .http_method(lark.HttpMethod.GET)
        .uri("/open-apis/bot/v3/info")
        .token_types({lark.AccessTokenType.TENANT})
        .build()
    )
    response = client.request(request)
    parsed: dict[str, Any] = {}
    if response.raw and response.raw.content:
        try:
            parsed = json.loads(response.raw.content.decode("utf-8"))
        except Exception:
            parsed = {"raw": response.raw.content.decode("utf-8", errors="replace")}

    return {
        "ok": response.success(),
        "code": response.code,
        "msg": response.msg,
        "log_id": response.get_log_id(),
        "bot": parsed.get("bot", {}),
    }


def list_bot_chats(client: lark.Client, *, page_size: int = 20) -> dict[str, Any]:
    """List groups/chats the bot currently belongs to via `im.v1.chat.list`."""
    request = ListChatRequest.builder().page_size(page_size).build()
    response = client.im.v1.chat.list(request)
    items: list[dict[str, Any]] = []
    if response.success() and response.data and response.data.items:
        for item in response.data.items:
            items.append(
                {
                    "chat_id": item.chat_id,
                    "name": item.name,
                    "description": item.description,
                    "owner_id": item.owner_id,
                    "chat_status": getattr(item, "chat_status", None),
                }
            )
    return {
        "ok": response.success(),
        "code": response.code,
        "msg": response.msg,
        "log_id": response.get_log_id(),
        "items": items,
    }


def test_feishu_connection(settings: Settings | None = None) -> dict[str, Any]:
    """Verify Feishu SDK credentials, tenant token acquisition, Bot info, and chat listing."""
    cfg = _require_feishu_settings(settings)
    client = build_lark_client(cfg, log_level=lark.LogLevel.WARNING)
    started = time.perf_counter()
    bot_info = get_bot_info(client)
    chats_info = list_bot_chats(client)
    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    return {
        "ok": bool(bot_info["ok"]),
        "app_id": cfg.feishu_app_id,
        "domain": cfg.feishu_domain,
        "elapsed_ms": elapsed_ms,
        "bot_info": bot_info,
        "chats": chats_info,
    }


def build_interactive_card(
    title: str,
    markdown_body: str,
    *,
    template: str = "blue",
    footer: str | None = None,
) -> dict[str, Any]:
    """Build a clean Feishu interactive card payload."""
    elements: list[dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": markdown_body,
        }
    ]
    if footer:
        elements.append({"tag": "hr"})
        elements.append(
            {
                "tag": "note",
                "elements": [{"tag": "plain_text", "content": footer}],
            }
        )
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": title},
        },
        "elements": elements,
    }


def build_feishu_alert_card(alert_payload: dict[str, Any]) -> dict[str, Any]:
    """Format a ChatBI monitor alert dict into a Feishu interactive card."""
    rule_name = str(alert_payload.get("rule_name") or "未命名规则")
    metric_value = alert_payload.get("metric_value")
    operator = str(alert_payload.get("operator") or "")
    threshold = alert_payload.get("threshold")
    triggered_at = str(alert_payload.get("triggered_at") or "")
    diagnosis_summary = str(alert_payload.get("diagnosis_summary") or "暂无自动诊断结论")

    body = (
        f"**触发规则**：{rule_name}\n"
        f"**当前指标**：`{metric_value}`（条件：`{operator} {threshold}`）\n"
        f"**触发时间**：{triggered_at}\n\n"
        f"**AI 诊断摘要**：\n{diagnosis_summary[:1800]}"
    )
    return build_interactive_card(
        title=f"ChatBI 监控告警 · {rule_name}",
        markdown_body=body,
        template="red",
        footer=f"Rule #{alert_payload.get('rule_id', '-')} · Alert #{alert_payload.get('alert_event_id', '-')}",
    )


def send_text_message(
    client: lark.Client,
    receive_id: str,
    text: str,
    *,
    receive_id_type: str = "chat_id",
) -> dict[str, Any]:
    """Send a plain text message via `im.v1.message.create`."""
    request = (
        CreateMessageRequest.builder()
        .receive_id_type(receive_id_type)
        .request_body(
            CreateMessageRequestBody.builder()
            .receive_id(receive_id)
            .msg_type("text")
            .content(json.dumps({"text": text}, ensure_ascii=False))
            .build()
        )
        .build()
    )
    response = client.im.v1.message.create(request)
    return {
        "ok": response.success(),
        "code": response.code,
        "msg": response.msg,
        "log_id": response.get_log_id(),
        "message_id": response.data.message_id if response.success() and response.data else None,
    }


def send_card_message(
    client: lark.Client,
    receive_id: str,
    title: str,
    markdown_body: str,
    *,
    receive_id_type: str = "chat_id",
    template: str = "blue",
    footer: str | None = None,
) -> dict[str, Any]:
    """Send a Feishu interactive card via `im.v1.message.create`."""
    card = build_interactive_card(title, markdown_body, template=template, footer=footer)
    request = (
        CreateMessageRequest.builder()
        .receive_id_type(receive_id_type)
        .request_body(
            CreateMessageRequestBody.builder()
            .receive_id(receive_id)
            .msg_type("interactive")
            .content(json.dumps(card, ensure_ascii=False))
            .build()
        )
        .build()
    )
    response = client.im.v1.message.create(request)
    return {
        "ok": response.success(),
        "code": response.code,
        "msg": response.msg,
        "log_id": response.get_log_id(),
        "message_id": response.data.message_id if response.success() and response.data else None,
    }


def reply_text_message(client: lark.Client, message_id: str, text: str) -> dict[str, Any]:
    """Reply to an existing message with plain text via `im.v1.message.reply`."""
    request = (
        ReplyMessageRequest.builder()
        .message_id(message_id)
        .request_body(
            ReplyMessageRequestBody.builder()
            .msg_type("text")
            .content(json.dumps({"text": text}, ensure_ascii=False))
            .build()
        )
        .build()
    )
    response = client.im.v1.message.reply(request)
    return {
        "ok": response.success(),
        "code": response.code,
        "msg": response.msg,
        "log_id": response.get_log_id(),
        "message_id": response.data.message_id if response.success() and response.data else None,
    }


def reply_card_message(
    client: lark.Client,
    message_id: str,
    title: str,
    markdown_body: str,
    *,
    template: str = "blue",
    footer: str | None = None,
) -> dict[str, Any]:
    """Reply to an existing message with an interactive card via `im.v1.message.reply`."""
    card = build_interactive_card(title, markdown_body, template=template, footer=footer)
    request = (
        ReplyMessageRequest.builder()
        .message_id(message_id)
        .request_body(
            ReplyMessageRequestBody.builder()
            .msg_type("interactive")
            .content(json.dumps(card, ensure_ascii=False))
            .build()
        )
        .build()
    )
    response = client.im.v1.message.reply(request)
    return {
        "ok": response.success(),
        "code": response.code,
        "msg": response.msg,
        "log_id": response.get_log_id(),
        "message_id": response.data.message_id if response.success() and response.data else None,
    }


def strip_bot_mentions(text: str, mentions: list[Any] | None = None) -> str:
    """Remove Feishu `@_user_N` mention placeholders from message text."""
    cleaned = text or ""
    if mentions:
        for mention in mentions:
            key = getattr(mention, "key", None)
            if isinstance(key, str) and key:
                cleaned = cleaned.replace(key, " ")
    cleaned = _MENTION_KEY_RE.sub(" ", cleaned)
    return " ".join(cleaned.split()).strip()


def _extract_text_from_content(message_type: str, content: str) -> str:
    if not content:
        return ""
    try:
        payload = json.loads(content)
    except json.JSONDecodeError:
        return content.strip()

    if message_type == "text":
        return str(payload.get("text") or "")

    if message_type == "post":
        parts: list[str] = []
        title = payload.get("title")
        if title:
            parts.append(str(title))
        for block in payload.get("content") or []:
            if isinstance(block, list):
                for elem in block:
                    if isinstance(elem, dict) and elem.get("tag") == "text":
                        parts.append(str(elem.get("text") or ""))
        return " ".join(parts).strip()

    return ""


def parse_incoming_message(data: P2ImMessageReceiveV1) -> IncomingFeishuMessage | None:
    """Extract normalized fields from a `P2ImMessageReceiveV1` event."""
    event = getattr(data, "event", None)
    if event is None or getattr(event, "message", None) is None:
        return None

    message = event.message
    header = getattr(data, "header", None)
    sender = getattr(event, "sender", None)
    sender_id = getattr(sender, "sender_id", None) if sender is not None else None

    msg_type = str(getattr(message, "message_type", "") or "")
    raw_text = _extract_text_from_content(msg_type, str(getattr(message, "content", "") or ""))
    clean_text = strip_bot_mentions(raw_text, getattr(message, "mentions", None))

    return IncomingFeishuMessage(
        event_id=str(getattr(header, "event_id", "") or ""),
        message_id=str(getattr(message, "message_id", "") or ""),
        chat_id=str(getattr(message, "chat_id", "") or ""),
        chat_type=str(getattr(message, "chat_type", "") or ""),
        message_type=msg_type,
        sender_open_id=str(getattr(sender_id, "open_id", "") or ""),
        raw_text=raw_text,
        clean_text=clean_text,
    )


def _check_local_backend_status(settings: Settings) -> dict[str, str]:
    """Quick local PostgreSQL & Redis connectivity probe for `/status`."""
    import psycopg
    import redis

    checks: dict[str, str] = {}
    try:
        with psycopg.connect(settings.psycopg_dsn, connect_timeout=2) as conn, conn.cursor() as cur:
            cur.execute("SELECT 1")
        checks["PostgreSQL"] = "OK"
    except Exception as exc:
        checks["PostgreSQL"] = f"Unavailable ({type(exc).__name__})"

    try:
        r = redis.from_url(settings.redis_url, socket_connect_timeout=2, decode_responses=True)
        r.ping()
        r.close()
        checks["Redis"] = "OK"
    except Exception as exc:
        checks["Redis"] = f"Unavailable ({type(exc).__name__})"

    checks["LLM Mode"] = f"{settings.llm_mode} ({settings.llm_model_main})"
    return checks


class FeishuBotHandler:
    """Handles incoming Feishu bot messages asynchronously so WS ACKs stay under 3 seconds."""

    def __init__(
        self,
        *,
        client: lark.Client | None = None,
        settings: Settings | None = None,
        max_workers: int = 4,
    ) -> None:
        self.settings = _require_feishu_settings(settings)
        self.client = client or build_lark_client(self.settings)
        self.dedup = MessageDeduplicator()
        self.executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="feishu-bot")

    def handle_event(self, data: P2ImMessageReceiveV1) -> None:
        """SDK event callback registered on `EventDispatcherHandler`."""
        msg = parse_incoming_message(data)
        if msg is None or not msg.message_id:
            return
        if self.dedup.seen_or_add(msg.message_id):
            logger.debug("feishu_message_deduplicated", message_id=msg.message_id)
            return

        logger.info(
            "feishu_message_received",
            event_id=msg.event_id,
            message_id=msg.message_id,
            chat_id=msg.chat_id,
            chat_type=msg.chat_type,
            message_type=msg.message_type,
            sender_open_id=msg.sender_open_id,
            text_preview=msg.clean_text[:120],
        )
        self.executor.submit(self._process_message_safe, msg)

    def _process_message_safe(self, msg: IncomingFeishuMessage) -> None:
        try:
            self._process_message(msg)
        except Exception as exc:
            logger.error(
                "feishu_message_processing_failed",
                message_id=msg.message_id,
                error=str(exc),
                exc_info=True,
            )
            reply_card_message(
                self.client,
                msg.message_id,
                title="ChatBI 处理异常",
                markdown_body=f"处理请求时发生异常：`{type(exc).__name__}: {exc}`",
                template="red",
                footer=f"Message ID: {msg.message_id}",
            )

    def _process_message(self, msg: IncomingFeishuMessage) -> None:
        started = time.perf_counter()
        text = msg.clean_text.strip()
        lower = text.lower()

        if msg.message_type not in {"text", "post"} or not text:
            reply_text_message(
                self.client,
                msg.message_id,
                "目前支持文本消息问答，输入 `/help` 查看可用指令，或直接向我提问 Olist 业务数据问题。",
            )
            return

        if lower in {"/ping", "ping", "测试", "连接测试"}:
            now_str = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
            elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
            res = reply_card_message(
                self.client,
                msg.message_id,
                title="ChatBI Olist 机器人连接正常 (PONG)",
                markdown_body=(
                    f"- **连接方式**：飞书官方 Python SDK (`lark-oapi`) 长连接\n"
                    f"- **App ID**：`{self.settings.feishu_app_id}`\n"
                    f"- **会话类型**：`{msg.chat_type}` (`{msg.chat_id}`)\n"
                    f"- **响应时间**：{now_str} ({elapsed_ms} ms)"
                ),
                template="green",
                footer="发送 /status 查看本地数仓与模型状态 · 发送 /help 查看提问示例",
            )
            logger.info("feishu_reply_sent", command="ping", result=res)
            return

        if lower in {"/help", "help", "帮助"}:
            res = reply_card_message(
                self.client,
                msg.message_id,
                title="ChatBI Olist 飞书助手 · 使用说明",
                markdown_body=(
                    "**快捷指令**\n"
                    "- `/ping` — 验证飞书 SDK 长连接与消息回复链路\n"
                    "- `/status` — 检查本地 PostgreSQL / Redis / LLM 配置状态\n"
                    "- `/help` — 查看本帮助信息\n\n"
                    "**自然语言数据问答（直接发送问题即可）**\n"
                    "- `2018年上半年各州GMV排名前5的是哪些？`\n"
                    "- `近30天延迟履约率最高的3个商品类目是什么？`\n"
                    "- `对比圣保罗州(SP)和里约州(RJ)的平均客单价与评分`"
                ),
                template="blue",
                footer="ChatBI Olist Data Agent · Powered by lark-oapi",
            )
            logger.info("feishu_reply_sent", command="help", result=res)
            return

        if lower in {"/status", "status", "状态"}:
            checks = _check_local_backend_status(self.settings)
            lines = [f"- **{k}**：`{v}`" for k, v in checks.items()]
            all_ok = checks.get("PostgreSQL") == "OK" and checks.get("Redis") == "OK"
            res = reply_card_message(
                self.client,
                msg.message_id,
                title="ChatBI Olist 系统状态",
                markdown_body="\n".join(lines),
                template="green" if all_ok else "orange",
                footer=f"App ID: {self.settings.feishu_app_id}",
            )
            logger.info("feishu_reply_sent", command="status", result=res)
            return

        query = text[4:].strip() if lower.startswith("/ask ") else text
        self._run_chatbi_query(msg, query, started)

    def _run_chatbi_query(self, msg: IncomingFeishuMessage, query: str, started: float) -> None:
        from app.agent.chat_graph import run_analysis_noninteractive

        run_id = f"feishu_{uuid.uuid4().hex[:12]}"
        try:
            result = run_analysis_noninteractive(
                query,
                user_id=self.settings.feishu_bot_default_user_id,
                user_role=self.settings.feishu_bot_default_role,
                seller_id=None,
                run_id=run_id,
                deadline_seconds=90.0,
            )
        except Exception as exc:
            logger.warning("feishu_chatbi_analysis_failed", run_id=run_id, error=str(exc))
            reply_card_message(
                self.client,
                msg.message_id,
                title="ChatBI 分析引擎暂不可用",
                markdown_body=(
                    f"已通过飞书 SDK 收到问题：**{query}**\n\n"
                    f"但调用本地 ChatBI 分析引擎时失败：`{type(exc).__name__}: {exc}`\n"
                    "请确认本地 PostgreSQL、Redis、Embedding 与 LLM Gateway 服务已启动（可发送 `/status` 查看）。"
                ),
                template="orange",
                footer=f"Run ID: {run_id}",
            )
            return

        answer = ""
        evidence_count = 0
        if isinstance(result, dict):
            answer = str(
                result.get("answer")
                or result.get("final_answer")
                or result.get("content")
                or result.get("summary")
                or ""
            ).strip()
            evidence = result.get("evidence") or []
            if isinstance(evidence, list):
                evidence_count = len(evidence)

        if not answer:
            answer = "分析已完成，但未生成文本结论，请尝试补充更具体的时间范围或指标名称。"

        elapsed_s = round(time.perf_counter() - started, 2)
        res = reply_card_message(
            self.client,
            msg.message_id,
            title="ChatBI Olist 分析结论",
            markdown_body=f"**问题**：{query}\n\n{answer[:3500]}",
            template="blue",
            footer=f"Run ID: {run_id} · 证据条数: {evidence_count} · 耗时: {elapsed_s}s",
        )
        logger.info("feishu_chatbi_reply_sent", run_id=run_id, elapsed_s=elapsed_s, result=res)

    def shutdown(self) -> None:
        self.executor.shutdown(wait=False)


def create_ws_client(
    settings: Settings | None = None,
    *,
    handler: FeishuBotHandler | None = None,
    log_level: lark.LogLevel = lark.LogLevel.INFO,
) -> lark.ws.Client:
    """Create a configured Feishu SDK long-connection (`lark.ws.Client`) instance."""
    cfg = _require_feishu_settings(settings)
    bot_handler = handler or FeishuBotHandler(settings=cfg)
    event_dispatcher = (
        lark.EventDispatcherHandler.builder(
            cfg.feishu_encrypt_key.strip(),
            cfg.feishu_verification_token.strip(),
        )
        .register_p2_im_message_receive_v1(bot_handler.handle_event)
        .build()
    )
    return lark.ws.Client(
        cfg.feishu_app_id.strip(),
        cfg.feishu_app_secret.strip(),
        event_handler=event_dispatcher,
        log_level=log_level,
        domain=cfg.feishu_domain.strip() or lark.FEISHU_DOMAIN,
        auto_reconnect=True,
    )
