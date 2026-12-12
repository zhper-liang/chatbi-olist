"""Redis-backed rate limiting, daily token quota, and concurrency guards (SSOT Section 11).

Provides:
- Atomic Redis Lua token bucket for per-user run creation rate limit (default 10 runs/min).
- Per-user daily token quota tracking and enforcement.
- Per-user active run concurrency check/slot tracking (default <= 2 concurrent runs).
- Global LLM concurrency semaphore backed by an atomic Redis Lua ZSET lease.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import redis

from app.core.config import get_settings
from app.core.errors import RateLimitError
from app.core.logging import get_logger

logger = get_logger(__name__)

# Atomic Redis Lua token bucket:
# KEYS[1] = bucket key
# ARGV[1] = capacity (max burst tokens)
# ARGV[2] = refill_rate (tokens per second)
# ARGV[3] = current unix timestamp (float)
# ARGV[4] = requested tokens (float)
# ARGV[5] = key expiration in seconds (int)
# Returns: {allowed (0|1), remaining_tokens_str, retry_after_seconds_str}
TOKEN_BUCKET_LUA = """
local key = KEYS[1]
local capacity = tonumber(ARGV[1])
local refill_rate = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local requested = tonumber(ARGV[4])
local ttl = tonumber(ARGV[5])

local data = redis.call('HMGET', key, 'tokens', 'last_ts')
local tokens = tonumber(data[1])
local last_ts = tonumber(data[2])

if tokens == nil or last_ts == nil then
  tokens = capacity
  last_ts = now
else
  local elapsed = now - last_ts
  if elapsed > 0 then
    tokens = math.min(capacity, tokens + elapsed * refill_rate)
    last_ts = now
  end
end

local allowed = 0
local retry_after = 0
if tokens >= requested then
  tokens = tokens - requested
  allowed = 1
else
  if refill_rate > 0 then
    retry_after = (requested - tokens) / refill_rate
  else
    retry_after = ttl
  end
end

redis.call('HSET', key, 'tokens', tostring(tokens), 'last_ts', tostring(last_ts))
redis.call('EXPIRE', key, ttl)
return {allowed, tostring(tokens), tostring(retry_after)}
"""

# Atomic Redis Lua ZSET semaphore lease:
# KEYS[1] = semaphore key
# ARGV[1] = max_concurrency
# ARGV[2] = now unix timestamp (float)
# ARGV[3] = slot TTL seconds (float)
# ARGV[4] = unique lease token
# Returns: {acquired (0|1), active_count}
SEMAPHORE_ACQUIRE_LUA = """
local key = KEYS[1]
local max_conc = tonumber(ARGV[1])
local now = tonumber(ARGV[2])
local ttl = tonumber(ARGV[3])
local member = ARGV[4]

redis.call('ZREMRANGEBYSCORE', key, '-inf', now - ttl)
local current = redis.call('ZCARD', key)
if current < max_conc then
  redis.call('ZADD', key, now, member)
  redis.call('EXPIRE', key, math.ceil(ttl) + 60)
  return {1, current + 1}
end
return {0, current}
"""

SEMAPHORE_COUNT_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local ttl = tonumber(ARGV[2])

redis.call('ZREMRANGEBYSCORE', key, '-inf', now - ttl)
return redis.call('ZCARD', key)
"""


@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    remaining: float
    retry_after_seconds: float = 0.0

    def __bool__(self) -> bool:
        return self.allowed


class RateLimiter:
    """Redis Lua token bucket, daily token quota, user concurrency, and global LLM semaphore."""

    def __init__(
        self,
        redis_client: redis.Redis | None = None,
        *,
        redis_url: str | None = None,
        runs_per_minute: int = 10,
        max_user_concurrency: int = 2,
        user_slot_ttl_seconds: int = 240,
        max_global_llm_concurrency: int = 16,
        llm_slot_ttl_seconds: int = 120,
        key_prefix: str = "rl",
        time_fn: Callable[[], float] | None = None,
    ) -> None:
        if redis_client is not None:
            self._client: redis.Redis = redis_client
        else:
            settings = get_settings()
            self._client = redis.from_url(
                redis_url or settings.redis_url,
                decode_responses=True,
                socket_connect_timeout=3,
            )
        self.runs_per_minute = runs_per_minute
        self.max_user_concurrency = max_user_concurrency
        self.user_slot_ttl_seconds = user_slot_ttl_seconds
        self.max_global_llm_concurrency = max_global_llm_concurrency
        self.llm_slot_ttl_seconds = llm_slot_ttl_seconds
        self.key_prefix = key_prefix
        self._time_fn: Callable[[], float] = time_fn or time.time

        self._token_bucket_script: Any = self._client.register_script(TOKEN_BUCKET_LUA)
        self._sem_acquire_script: Any = self._client.register_script(SEMAPHORE_ACQUIRE_LUA)
        self._sem_count_script: Any = self._client.register_script(SEMAPHORE_COUNT_LUA)

    def _run_bucket_key(self, user_id: int) -> str:
        return f"{self.key_prefix}:run_bucket:{user_id}"

    def _daily_token_key(self, user_id: int, day_str: str | None = None) -> str:
        day = day_str or datetime.now(UTC).strftime("%Y-%m-%d")
        return f"{self.key_prefix}:daily_tokens:{user_id}:{day}"

    def _user_concurrency_key(self, user_id: int) -> str:
        return f"{self.key_prefix}:user_conc:{user_id}"

    def _global_llm_sem_key(self) -> str:
        return f"{self.key_prefix}:global_llm_sem"

    def check_run_rate_limit(
        self,
        user_id: int,
        *,
        limit: int | None = None,
        window_seconds: int = 60,
        cost: float = 1.0,
        raise_on_limit: bool = True,
    ) -> RateLimitResult:
        """Enforce per-user run creation rate limit via Redis Lua token bucket (10 runs/min)."""
        capacity = float(limit if limit is not None else self.runs_per_minute)
        refill_rate = capacity / float(window_seconds)
        now = self._time_fn()
        ttl = max(int(window_seconds * 2), 60)

        raw = self._token_bucket_script(
            keys=[self._run_bucket_key(user_id)],
            args=[capacity, refill_rate, now, cost, ttl],
        )
        allowed = bool(int(raw[0]))
        remaining = float(raw[1])
        retry_after = float(raw[2])

        result = RateLimitResult(
            allowed=allowed,
            remaining=remaining,
            retry_after_seconds=retry_after,
        )
        if not allowed and raise_on_limit:
            raise RateLimitError(
                f"请求过于频繁（限制 {int(capacity)} 次/{window_seconds} 秒），"
                f"请在 {max(1, int(retry_after + 0.999))} 秒后重试。"
            )
        return result

    def get_daily_tokens_used(self, user_id: int, *, day_str: str | None = None) -> int:
        val = self._client.get(self._daily_token_key(user_id, day_str))
        if val is None:
            return 0
        return int(val)

    def record_token_usage(
        self,
        user_id: int,
        tokens: int,
        *,
        day_str: str | None = None,
    ) -> int:
        """Increment a user's daily token counter in Redis and return the updated total."""
        if tokens <= 0:
            return self.get_daily_tokens_used(user_id, day_str=day_str)
        key = self._daily_token_key(user_id, day_str)
        pipe = self._client.pipeline()
        pipe.incrby(key, int(tokens))
        pipe.expire(key, 48 * 3600)
        results = pipe.execute()
        return int(results[0])

    def check_daily_token_quota(
        self,
        user_id: int,
        quota: int,
        *,
        used_tokens: int | None = None,
        additional_tokens: int = 0,
        day_str: str | None = None,
        raise_on_limit: bool = True,
    ) -> RateLimitResult:
        """Check whether user is within their daily token quota."""
        current_used = (
            int(used_tokens)
            if used_tokens is not None
            else self.get_daily_tokens_used(user_id, day_str=day_str)
        )
        projected = current_used + max(0, int(additional_tokens))
        allowed = projected < quota if additional_tokens == 0 else projected <= quota
        if quota <= 0:
            allowed = False
        remaining = float(max(0, quota - current_used))

        result = RateLimitResult(allowed=allowed, remaining=remaining)
        if not allowed and raise_on_limit:
            raise RateLimitError(
                f"今日 Token 配额已用尽（已用 {current_used} / 上限 {quota}），请明日再试或联系管理员调整配额。"
            )
        return result

    def check_user_concurrency(
        self,
        user_id: int,
        *,
        active_count: int | None = None,
        max_concurrent: int | None = None,
        raise_on_limit: bool = True,
    ) -> RateLimitResult:
        """Check whether user is below the concurrent run limit (default <= 2)."""
        limit = max_concurrent if max_concurrent is not None else self.max_user_concurrency
        if active_count is not None:
            current = int(active_count)
        else:
            now = self._time_fn()
            current = int(
                self._sem_count_script(
                    keys=[self._user_concurrency_key(user_id)],
                    args=[now, self.user_slot_ttl_seconds],
                )
            )

        allowed = current < limit
        remaining = float(max(0, limit - current))
        result = RateLimitResult(allowed=allowed, remaining=remaining)
        if not allowed and raise_on_limit:
            raise RateLimitError(
                f"当前运行中任务数已达上限（最多同时运行 {limit} 个任务），请等待已有任务完成后再试。"
            )
        return result

    def acquire_user_concurrency_slot(
        self,
        user_id: int,
        run_id: str,
        *,
        max_concurrent: int | None = None,
        ttl_seconds: int | None = None,
        raise_on_limit: bool = True,
    ) -> bool:
        """Atomically acquire a per-user concurrency slot in Redis."""
        limit = max_concurrent if max_concurrent is not None else self.max_user_concurrency
        ttl = ttl_seconds if ttl_seconds is not None else self.user_slot_ttl_seconds
        now = self._time_fn()
        raw = self._sem_acquire_script(
            keys=[self._user_concurrency_key(user_id)],
            args=[limit, now, ttl, run_id],
        )
        acquired = bool(int(raw[0]))
        if not acquired and raise_on_limit:
            raise RateLimitError(
                f"当前运行中任务数已达上限（最多同时运行 {limit} 个任务），请等待已有任务完成后再试。"
            )
        return acquired

    def release_user_concurrency_slot(self, user_id: int, run_id: str) -> None:
        self._client.zrem(self._user_concurrency_key(user_id), run_id)

    def acquire_llm_slot(
        self,
        *,
        token: str | None = None,
        max_concurrency: int | None = None,
        ttl_seconds: int | None = None,
        wait_timeout_s: float = 0.0,
        poll_interval_s: float = 0.05,
    ) -> str | None:
        """Acquire a slot in the global Redis-backed LLM concurrency semaphore."""
        limit = (
            max_concurrency
            if max_concurrency is not None
            else self.max_global_llm_concurrency
        )
        ttl = ttl_seconds if ttl_seconds is not None else self.llm_slot_ttl_seconds
        lease_token = token or f"llm_{uuid.uuid4().hex}"
        deadline = time.monotonic() + max(0.0, wait_timeout_s)

        while True:
            now = self._time_fn()
            raw = self._sem_acquire_script(
                keys=[self._global_llm_sem_key()],
                args=[limit, now, ttl, lease_token],
            )
            if int(raw[0]) == 1:
                return lease_token
            if time.monotonic() >= deadline:
                return None
            time.sleep(min(poll_interval_s, max(0.005, deadline - time.monotonic())))

    def release_llm_slot(self, token: str) -> None:
        """Release a previously acquired global LLM semaphore slot."""
        self._client.zrem(self._global_llm_sem_key(), token)

    def get_active_llm_slots(self, *, ttl_seconds: int | None = None) -> int:
        ttl = ttl_seconds if ttl_seconds is not None else self.llm_slot_ttl_seconds
        now = self._time_fn()
        return int(
            self._sem_count_script(
                keys=[self._global_llm_sem_key()],
                args=[now, ttl],
            )
        )

    @contextmanager
    def llm_concurrency_slot(
        self,
        *,
        max_concurrency: int | None = None,
        ttl_seconds: int | None = None,
        wait_timeout_s: float = 10.0,
    ) -> Iterator[str]:
        """Context manager holding a global LLM concurrency semaphore slot."""
        token = self.acquire_llm_slot(
            max_concurrency=max_concurrency,
            ttl_seconds=ttl_seconds,
            wait_timeout_s=wait_timeout_s,
        )
        if token is None:
            raise RateLimitError(
                "系统当前大模型并发已满，请稍后重试。(Global LLM concurrency limit reached.)"
            )
        try:
            yield token
        finally:
            try:
                self.release_llm_slot(token)
            except Exception as exc:  # pragma: no cover - defensive cleanup
                logger.warning("llm_slot_release_failed", token=token, error=str(exc))


_default_rate_limiter: RateLimiter | None = None


def get_rate_limiter() -> RateLimiter:
    global _default_rate_limiter
    if _default_rate_limiter is None:
        _default_rate_limiter = RateLimiter()
    return _default_rate_limiter
