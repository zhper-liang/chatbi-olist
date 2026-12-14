"""Standalone Feishu SDK Long-Connection Bot Worker (`python -m app.workers.feishu_bot`).

Establishes an outbound persistent WebSocket connection to Feishu Open Platform via
`lark_oapi.ws.Client` so no public webhook domain is needed during local development.
"""

from __future__ import annotations

import sys

import lark_oapi as lark

from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.services.feishu_service import (
    FeishuBotHandler,
    FeishuConfigError,
    create_ws_client,
    test_feishu_connection,
)

configure_logging()
logger = get_logger(__name__)


def main() -> int:
    settings = get_settings()
    try:
        probe = test_feishu_connection(settings)
    except FeishuConfigError as exc:
        logger.error("feishu_bot_config_error", error=str(exc))
        return 1

    bot_info = probe.get("bot_info", {})
    bot_meta = bot_info.get("bot", {}) if isinstance(bot_info, dict) else {}
    logger.info(
        "feishu_bot_preflight",
        ok=probe.get("ok"),
        app_id=settings.feishu_app_id,
        bot_name=bot_meta.get("app_name"),
        bot_open_id=bot_meta.get("open_id"),
        activate_status=bot_meta.get("activate_status"),
        elapsed_ms=probe.get("elapsed_ms"),
    )

    handler = FeishuBotHandler(settings=settings)
    ws_client = create_ws_client(settings, handler=handler, log_level=lark.LogLevel.INFO)
    logger.info(
        "feishu_ws_client_starting",
        app_id=settings.feishu_app_id,
        domain=settings.feishu_domain,
    )
    try:
        ws_client.start()
    except KeyboardInterrupt:
        logger.info("feishu_ws_client_stopped_by_user")
    finally:
        handler.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
