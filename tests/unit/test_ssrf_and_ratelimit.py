"""Unit tests for outbound webhook SSRF protection and Redis Lua rate limiter."""

from __future__ import annotations

import socket
import uuid
from typing import Any

import httpx
import pytest
import redis

from app.core.config import Settings
from app.core.errors import RateLimitError
from app.core.ratelimit import RateLimiter
from app.security.ssrf import SSRFError, post_webhook_safe, validate_webhook_url


def _make_settings(*, allow_local: bool = False, allowlist: str = "127.0.0.1:18080") -> Settings:
    return Settings(
        WEBHOOK_ALLOW_LOCAL_MOCK=allow_local,
        WEBHOOK_LOCAL_MOCK_ALLOWLIST=allowlist,
    )


def _fake_addrinfo(*ips: str) -> list[tuple[Any, ...]]:
    rows: list[tuple[Any, ...]] = []
    for ip in ips:
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        sockaddr = (ip, 443, 0, 0) if family == socket.AF_INET6 else (ip, 443)
        rows.append((family, socket.SOCK_STREAM, 6, "", sockaddr))
    return rows


# ---------------------------------------------------------------------------
# SSRF Protection Tests
# ---------------------------------------------------------------------------


def test_ssrf_allows_public_https(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda host, port, **kw: _fake_addrinfo("93.184.216.34")
    )
    url = validate_webhook_url("https://hooks.example.com/notify", settings=_make_settings())
    assert url == "https://hooks.example.com/notify"


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "http://hooks.example.com/notify",
        "file:///etc/passwd",
        "ftp://hooks.example.com/file",
        "gopher://127.0.0.1:6380/_INFO",
        "javascript:alert(1)",
        "https://user:pass@hooks.example.com/notify",
        "https://hooks.example.com/notify\r\nX-Inject: 1",
        "https://127.0.0.1/hook",
        "https://127.0.0.2:8443/hook",
        "https://[::1]/hook",
        "https://10.0.0.1/hook",
        "https://172.16.0.1/hook",
        "https://192.168.1.10/hook",
        "https://169.254.169.254/latest/meta-data/",
        "https://[fe80::1]/hook",
        "https://100.64.0.1/hook",
        "https://0.0.0.0/hook",
        "https://[::]/hook",
        "https://224.0.0.1/hook",
        "https://[fc00::1]/hook",
        "https://[fd12:3456::1]/hook",
        "https://[::ffff:127.0.0.1]/hook",
        "https://[::ffff:169.254.169.254]/hook",
        "https://[::ffff:10.0.0.5]/hook",
        "http://127.0.0.1:18080/webhook",
    ],
)
def test_ssrf_blocks_dangerous_urls_by_default(bad_url: str) -> None:
    with pytest.raises(SSRFError):
        validate_webhook_url(bad_url, settings=_make_settings(allow_local=False))


def test_ssrf_blocks_dns_resolving_to_private_or_mixed_ips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Single private IP via DNS
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda host, port, **kw: _fake_addrinfo("169.254.169.254")
    )
    with pytest.raises(SSRFError, match="link-local"):
        validate_webhook_url("https://metadata.evil.example/hook", settings=_make_settings())

    # Mixed public + private IP (DNS rebinding / multi-A record) must still be blocked
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **kw: _fake_addrinfo("93.184.216.34", "10.0.0.8"),
    )
    with pytest.raises(SSRFError, match="private"):
        validate_webhook_url("https://dual.evil.example/hook", settings=_make_settings())

    # DNS failure must raise SSRFError
    def _fail_dns(*_args: Any, **_kwargs: Any) -> list[Any]:
        raise socket.gaierror("NXDOMAIN")

    monkeypatch.setattr(socket, "getaddrinfo", _fail_dns)
    with pytest.raises(SSRFError, match="Failed to resolve"):
        validate_webhook_url("https://nonexistent.invalid/hook", settings=_make_settings())


def test_ssrf_local_mock_allowlist_behavior() -> None:
    local_cfg = _make_settings(allow_local=True, allowlist="127.0.0.1:18080")

    # Explicitly allowlisted mock target passes
    ok = validate_webhook_url("http://127.0.0.1:18080/webhook", settings=local_cfg)
    assert ok == "http://127.0.0.1:18080/webhook"

    # Non-allowlisted local ports / hosts remain strictly blocked
    with pytest.raises(SSRFError):
        validate_webhook_url("http://127.0.0.1:8001/healthz", settings=local_cfg)
    with pytest.raises(SSRFError):
        validate_webhook_url("http://169.254.169.254/latest/meta-data/", settings=local_cfg)
    with pytest.raises(SSRFError):
        validate_webhook_url("https://127.0.0.1:5433/", settings=local_cfg)
    with pytest.raises(SSRFError):
        validate_webhook_url("ftp://127.0.0.1:18080/file", settings=local_cfg)


def test_post_webhook_safe_blocks_redirects_and_posts_ok(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda host, port, **kw: _fake_addrinfo("93.184.216.34")
    )

    seen_follow_redirects: list[bool] = []

    class _FakeClient:
        def __init__(self, *, status_code: int, text: str, headers: dict[str, str] | None = None):
            self._status_code = status_code
            self._text = text
            self._headers = headers or {}

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def post(self, url: str, *, json: dict[str, Any], headers: dict[str, str]) -> httpx.Response:
            return httpx.Response(
                self._status_code,
                text=self._text,
                headers=self._headers,
                request=httpx.Request("POST", url, json=json, headers=headers),
            )

    # 1. Normal 200 delivery with follow_redirects=False verified
    def _ok_client(*, follow_redirects: bool, timeout: Any) -> _FakeClient:
        seen_follow_redirects.append(follow_redirects)
        return _FakeClient(status_code=200, text='{"ok":true}')

    monkeypatch.setattr(httpx, "Client", _ok_client)
    code, body = post_webhook_safe(
        "https://hooks.example.com/ok",
        {"alert": "late_delivery_rate"},
        timeout_s=5.0,
        settings=_make_settings(),
    )
    assert code == 200
    assert body == '{"ok":true}'
    assert seen_follow_redirects == [False]

    # 2. 302 redirect to internal IP is blocked with SSRFError
    def _redirect_client(*, follow_redirects: bool, timeout: Any) -> _FakeClient:
        seen_follow_redirects.append(follow_redirects)
        return _FakeClient(
            status_code=302,
            text="",
            headers={"location": "http://169.254.169.254/latest/meta-data/"},
        )

    monkeypatch.setattr(httpx, "Client", _redirect_client)
    with pytest.raises(SSRFError, match="redirect"):
        post_webhook_safe(
            "https://hooks.example.com/redir",
            {"alert": "test"},
            settings=_make_settings(),
        )
    assert seen_follow_redirects == [False, False]


# ---------------------------------------------------------------------------
# RateLimiter (Redis Lua Token Bucket, Quota, Concurrency & Global Semaphore)
# ---------------------------------------------------------------------------


@pytest.fixture
def isolated_limiter() -> tuple[RateLimiter, list[float], redis.Redis, str]:
    now_box = [1_700_000_000.0]
    prefix = f"test_rl_{uuid.uuid4().hex[:10]}"
    client = redis.from_url("redis://127.0.0.1:6380/0", decode_responses=True)
    limiter = RateLimiter(
        redis_client=client,
        runs_per_minute=10,
        max_user_concurrency=2,
        user_slot_ttl_seconds=60,
        max_global_llm_concurrency=3,
        llm_slot_ttl_seconds=30,
        key_prefix=prefix,
        time_fn=lambda: now_box[0],
    )
    try:
        yield limiter, now_box, client, prefix
    finally:
        keys = list(client.scan_iter(f"{prefix}:*"))
        if keys:
            client.delete(*keys)
        client.close()


def test_lua_token_bucket_burst_refill_and_isolation(
    isolated_limiter: tuple[RateLimiter, list[float], redis.Redis, str],
) -> None:
    limiter, now_box, _, _ = isolated_limiter

    # Burst of 10 runs within the same second succeeds
    for i in range(10):
        res = limiter.check_run_rate_limit(user_id=101)
        assert res.allowed is True
        assert bool(res) is True
        assert res.remaining == pytest.approx(9 - i, abs=1e-6)

    # 11th run is rejected with RateLimitError
    with pytest.raises(RateLimitError):
        limiter.check_run_rate_limit(user_id=101)

    # Non-raising probe returns retry_after ~ 6.0s (1 token / (10/60 tokens/sec))
    probe = limiter.check_run_rate_limit(user_id=101, raise_on_limit=False)
    assert probe.allowed is False
    assert bool(probe) is False
    assert probe.retry_after_seconds == pytest.approx(6.0, abs=0.05)

    # Different user has an independent bucket
    other = limiter.check_run_rate_limit(user_id=202)
    assert other.allowed is True

    # Advance virtual clock by 6.0s -> exactly 1 token refilled
    now_box[0] += 6.0
    refilled = limiter.check_run_rate_limit(user_id=101)
    assert refilled.allowed is True
    assert refilled.remaining == pytest.approx(0.0, abs=1e-4)

    # Next call immediately rejected again
    assert limiter.check_run_rate_limit(user_id=101, raise_on_limit=False).allowed is False

    # Advance virtual clock by 120s -> capped at full capacity (10), not 20
    now_box[0] += 120.0
    capped = limiter.check_run_rate_limit(user_id=101)
    assert capped.allowed is True
    assert capped.remaining == pytest.approx(9.0, abs=1e-4)


def test_daily_token_quota_tracking_and_enforcement(
    isolated_limiter: tuple[RateLimiter, list[float], redis.Redis, str],
) -> None:
    limiter, _, _, _ = isolated_limiter
    day = "2026-12-13"

    assert limiter.get_daily_tokens_used(user_id=5, day_str=day) == 0
    assert limiter.check_daily_token_quota(user_id=5, quota=1000, day_str=day).allowed is True

    total = limiter.record_token_usage(user_id=5, tokens=600, day_str=day)
    assert total == 600
    assert limiter.check_daily_token_quota(user_id=5, quota=1000, day_str=day).remaining == 400.0

    # Additional projection exceeding quota fails
    with pytest.raises(RateLimitError):
        limiter.check_daily_token_quota(
            user_id=5, quota=1000, additional_tokens=401, day_str=day
        )

    # Recording up to 1000 exhausts quota
    limiter.record_token_usage(user_id=5, tokens=400, day_str=day)
    with pytest.raises(RateLimitError):
        limiter.check_daily_token_quota(user_id=5, quota=1000, day_str=day)


def test_user_concurrency_and_global_llm_semaphore(
    isolated_limiter: tuple[RateLimiter, list[float], redis.Redis, str],
) -> None:
    limiter, now_box, _, _ = isolated_limiter

    # Explicit DB active_count mode
    assert limiter.check_user_concurrency(user_id=7, active_count=1).allowed is True
    with pytest.raises(RateLimitError):
        limiter.check_user_concurrency(user_id=7, active_count=2)

    # Redis-tracked per-user concurrency slots (max 2)
    assert limiter.acquire_user_concurrency_slot(user_id=8, run_id="r1") is True
    assert limiter.acquire_user_concurrency_slot(user_id=8, run_id="r2") is True
    with pytest.raises(RateLimitError):
        limiter.acquire_user_concurrency_slot(user_id=8, run_id="r3")
    with pytest.raises(RateLimitError):
        limiter.check_user_concurrency(user_id=8)

    limiter.release_user_concurrency_slot(user_id=8, run_id="r1")
    assert limiter.check_user_concurrency(user_id=8).allowed is True
    assert limiter.acquire_user_concurrency_slot(user_id=8, run_id="r3") is True

    # Global LLM concurrency semaphore (max_global_llm_concurrency=3)
    tok1 = limiter.acquire_llm_slot()
    tok2 = limiter.acquire_llm_slot()
    tok3 = limiter.acquire_llm_slot()
    assert tok1 and tok2 and tok3
    assert limiter.get_active_llm_slots() == 3
    assert limiter.acquire_llm_slot(wait_timeout_s=0.0) is None

    with pytest.raises(RateLimitError), limiter.llm_concurrency_slot(wait_timeout_s=0.0):
        pass  # pragma: no cover

    # Releasing one slot allows context manager to acquire & auto-release even on error
    limiter.release_llm_slot(tok1)
    assert limiter.get_active_llm_slots() == 2

    with pytest.raises(RuntimeError, match="boom"), limiter.llm_concurrency_slot(
        wait_timeout_s=0.0
    ):
        assert limiter.get_active_llm_slots() == 3
        raise RuntimeError("boom")
    assert limiter.get_active_llm_slots() == 2

    # Advancing clock past llm_slot_ttl_seconds (30s) automatically expires stale leases
    now_box[0] += 35.0
    assert limiter.get_active_llm_slots() == 0
    tok4 = limiter.acquire_llm_slot()
    assert tok4 is not None
    limiter.release_llm_slot(tok4)
