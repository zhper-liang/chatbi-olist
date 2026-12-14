"""CLI tool for testing Feishu Bot SDK connectivity and sending test messages.

Usage:
  uv --project backend run python scripts/test_feishu_bot.py --check
  uv --project backend run python scripts/test_feishu_bot.py --send-to <id> --receive-id-type open_id --text "Hello"
  uv --project backend run python scripts/test_feishu_bot.py --send-to <id> --receive-id-type chat_id --card
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.services.feishu_service import (  # noqa: E402
    build_lark_client,
    send_card_message,
    send_text_message,
    test_feishu_connection,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="ChatBI Olist Feishu SDK connection test CLI")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify Feishu SDK credentials, tenant_access_token, bot info, and joined chats",
    )
    parser.add_argument(
        "--send-to",
        default="",
        help="Target receive_id (chat_id / open_id / user_id / email) to send a test message",
    )
    parser.add_argument(
        "--receive-id-type",
        default="chat_id",
        choices=["chat_id", "open_id", "user_id", "union_id", "email"],
        help="Feishu receive_id_type for --send-to",
    )
    parser.add_argument(
        "--text",
        default="你好！这是来自 ChatBI Olist 飞书 SDK（lark-oapi）的连接测试消息。",
        help="Message text or card body",
    )
    parser.add_argument(
        "--card",
        action="store_true",
        help="Send an interactive card instead of plain text",
    )
    args = parser.parse_args()

    run_check = args.check or not args.send_to
    exit_code = 0

    if run_check:
        result = test_feishu_connection()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if not result.get("ok"):
            exit_code = 1

    if args.send_to:
        client = build_lark_client()
        if args.card:
            send_res = send_card_message(
                client,
                args.send_to,
                title="ChatBI Olist 飞书 SDK 联调测试",
                markdown_body=args.text,
                receive_id_type=args.receive_id_type,
                template="green",
                footer="Powered by lark-oapi",
            )
        else:
            send_res = send_text_message(
                client,
                args.send_to,
                args.text,
                receive_id_type=args.receive_id_type,
            )
        print(json.dumps(send_res, ensure_ascii=False, indent=2))
        if not send_res.get("ok"):
            exit_code = 1

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
