"""Unit tests for password hashing, JWT tokens, and structlog secret redaction."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import jwt
import pytest

from app.core.config import get_settings
from app.core.errors import AuthenticationError
from app.core.logging import redact_secrets
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_password,
    hash_token,
    verify_password,
)


def test_password_hash_and_verify() -> None:
    pw = "SuperSecret!123"
    h1 = hash_password(pw)
    h2 = hash_password(pw)
    assert h1 != pw
    assert h1 != h2  # distinct bcrypt salts
    assert verify_password(pw, h1) is True
    assert verify_password("wrong-password", h1) is False
    assert verify_password(pw, "not-a-bcrypt-hash") is False


def test_access_and_refresh_token_roundtrip() -> None:
    access = create_access_token(
        user_id=42, username="alice", role="seller", seller_id="seller_001"
    )
    payload = decode_token(access, expected_type="access")
    assert payload["sub"] == "42"
    assert payload["username"] == "alice"
    assert payload["role"] == "seller"
    assert payload["seller_id"] == "seller_001"

    with pytest.raises(AuthenticationError, match="Expected refresh token"):
        decode_token(access, expected_type="refresh")

    raw_refresh, token_hash, expires_at = create_refresh_token(user_id=42)
    assert hash_token(raw_refresh) == token_hash
    assert expires_at > datetime.now(UTC) + timedelta(days=6)
    r_payload = decode_token(raw_refresh, expected_type="refresh")
    assert r_payload["sub"] == "42"

    with pytest.raises(AuthenticationError, match="Expected access token"):
        decode_token(raw_refresh, expected_type="access")


def test_expired_and_tampered_tokens_rejected() -> None:
    settings = get_settings()
    expired = jwt.encode(
        {
            "sub": "1",
            "type": "access",
            "exp": datetime.now(UTC) - timedelta(seconds=10),
        },
        settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
    )
    with pytest.raises(AuthenticationError, match="expired"):
        decode_token(expired, expected_type="access")

    with pytest.raises(AuthenticationError, match="Invalid token"):
        decode_token("not.a.valid.jwt", expected_type="access")


def test_log_secret_redaction() -> None:
    event = {
        "event": "auth_debug",
        "password": "my-secret-password",
        "api_key": "sk-live-abcdef1234567890",
        "nested": {"access_token": "tok_123", "ok_field": "hello"},
        "msg": "Header Bearer eyJhbGciOiJIUzI1NiJ9.abc.def dsn postgresql+psycopg://app:secretpw@127.0.0.1:5433/chatbi",
    }
    clean = redact_secrets(None, "info", event)
    assert clean["password"] == "[REDACTED]"
    assert clean["api_key"] == "[REDACTED]"
    assert clean["nested"]["access_token"] == "[REDACTED]"
    assert clean["nested"]["ok_field"] == "hello"
    assert "eyJhbGci" not in clean["msg"]
    assert "secretpw" not in clean["msg"]
