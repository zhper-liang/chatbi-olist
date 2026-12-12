"""Redis-backed LLM response cache for reproducible evaluation runs."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import redis

from app.core.config import get_settings


class RedisLLMCache:
    """Stores deterministic LLM responses keyed by sha256(model + effort + messages + tools)."""

    def __init__(self, redis_url: str | None = None, ttl_seconds: int = 7 * 86400):
        settings = get_settings()
        self._client = redis.from_url(
            redis_url or settings.redis_url,
            decode_responses=True,
            socket_connect_timeout=3,
        )
        self.ttl_seconds = ttl_seconds

    @staticmethod
    def build_key(
        *,
        model: str,
        effort: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> str:
        payload = json.dumps(
            {
                "model": model,
                "effort": effort,
                "messages": messages,
                "tools": tools or [],
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        return f"llm_cache:{digest}"

    def get(self, key: str) -> dict[str, Any] | None:
        raw = self._client.get(key)
        if not raw:
            return None
        return json.loads(raw)

    def set(self, key: str, value: dict[str, Any]) -> None:
        self._client.setex(
            key,
            self.ttl_seconds,
            json.dumps(value, ensure_ascii=False),
        )
