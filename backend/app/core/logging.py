"""Structured JSON logging with automatic secret redaction and trace_id propagation."""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import MutableMapping
from typing import Any

import structlog

SENSITIVE_KEY_PATTERNS = (
    "password",
    "secret",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "credential",
)
SECRET_VALUE_REGEX = re.compile(
    r"(Bearer\s+[A-Za-z0-9\-._~+/]+=*|sk-[A-Za-z0-9\-_]{8,}|postgresql(?:\+\w+)?://[^:\s]+:[^@\s]+@)",
    re.IGNORECASE,
)


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return SECRET_VALUE_REGEX.sub("[REDACTED]", value)
    if isinstance(value, dict):
        return {
            k: "[REDACTED]" if _is_sensitive_key(str(k)) else _redact_value(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    return value


def _is_sensitive_key(key: str) -> bool:
    low = key.lower()
    return any(pat in low for pat in SENSITIVE_KEY_PATTERNS)


def redact_secrets(
    _logger: Any, _method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    sanitized: dict[str, Any] = {}
    for k, v in event_dict.items():
        if _is_sensitive_key(k):
            sanitized[k] = "[REDACTED]"
        else:
            sanitized[k] = _redact_value(v)
    return sanitized


def configure_logging(level: int = logging.INFO) -> None:
    logging.basicConfig(format="%(message)s", stream=sys.stdout, level=level)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            structlog.stdlib.add_logger_name,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            redact_secrets,
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(ensure_ascii=False),
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)
