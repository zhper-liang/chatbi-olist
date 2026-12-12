"""Outbound webhook SSRF protection (SSOT Section 10).

Default policy:
- Strictly `https://` scheme only (blocks `http://`, `file://`, `ftp://`, `gopher://`, etc.).
- Rejects embedded credentials and control characters.
- Resolves ALL DNS A/AAAA records and blocks private, loopback, link-local (incl. cloud metadata
  169.254.169.254), multicast, reserved, unspecified, non-global (e.g. CGNAT 100.64.0.0/10),
  and IPv4-mapped IPv6 addresses targeting any of the above.
- Disables HTTP redirects (`follow_redirects=False`) and explicitly rejects 3xx responses.
- Enforces a 5-second default timeout.

Local mock exception:
- ONLY when `settings.webhook_allow_local_mock` is `True` AND `host:port` is explicitly listed
  in `settings.webhook_local_allowlist_set` (e.g. `127.0.0.1:18080`), local `http://` or
  `https://` delivery to that exact host:port is permitted for end-to-end testing.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.core.config import Settings, get_settings

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


class SSRFError(ValueError):
    """Raised when a webhook URL or redirect violates SSRF protection policy."""


def _check_public_ip(ip: IPAddress, *, raw_host: str) -> None:
    """Raise SSRFError if `ip` is not a globally routable unicast address."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        _check_public_ip(ip.ipv4_mapped, raw_host=raw_host)

    blocked_reasons: list[str] = []
    if ip.is_loopback:
        blocked_reasons.append("loopback")
    if ip.is_private:
        blocked_reasons.append("private")
    if ip.is_link_local:
        blocked_reasons.append("link-local")
    if ip.is_multicast:
        blocked_reasons.append("multicast")
    if ip.is_reserved:
        blocked_reasons.append("reserved")
    if ip.is_unspecified:
        blocked_reasons.append("unspecified")
    if not ip.is_global:
        blocked_reasons.append("non-global")

    if blocked_reasons:
        reason_str = ", ".join(dict.fromkeys(blocked_reasons))
        raise SSRFError(
            f"Webhook target '{raw_host}' resolved to blocked IP {ip} ({reason_str})"
        )


def _format_host_port(hostname: str, port: int) -> str:
    if ":" in hostname:
        return f"[{hostname}]:{port}"
    return f"{hostname}:{port}"


def _try_parse_ip(hostname: str) -> IPAddress | None:
    candidate = hostname.split("%", 1)[0]
    try:
        return ipaddress.ip_address(candidate)
    except ValueError:
        return None


def validate_webhook_url(url: str, *, settings: Settings | None = None) -> str:
    """Validate an outbound webhook URL against SSRF rules and return the normalized URL."""
    if not isinstance(url, str) or not url.strip():
        raise SSRFError("Webhook URL cannot be empty")

    cleaned = url.strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise SSRFError("Webhook URL contains illegal control characters")

    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if not scheme or not parsed.hostname:
        raise SSRFError("Webhook URL must include a valid scheme and hostname")

    if parsed.username is not None or parsed.password is not None:
        raise SSRFError("Webhook URL must not contain embedded credentials")

    try:
        explicit_port = parsed.port
    except ValueError as exc:
        raise SSRFError(f"Webhook URL has an invalid port: {exc}") from exc

    hostname = parsed.hostname.lower()
    if explicit_port is not None:
        port = explicit_port
    elif scheme == "https":
        port = 443
    elif scheme == "http":
        port = 80
    else:
        raise SSRFError(f"Webhook scheme '{scheme}' is not allowed; only https is permitted")

    cfg = settings if settings is not None else get_settings()
    host_port = _format_host_port(hostname, port)

    # Explicit opt-in for local mock webhook receiver during dev/test verification only
    if cfg.webhook_allow_local_mock and host_port in cfg.webhook_local_allowlist_set:
        if scheme not in {"http", "https"}:
            raise SSRFError(
                f"Webhook scheme '{scheme}' is not allowed even for local mock allowlist"
            )
        return cleaned

    if scheme != "https":
        raise SSRFError(
            f"Webhook URL must use https:// (got '{scheme}://'); "
            "http:// is only allowed for explicitly allowlisted local mocks"
        )

    # Immediate check if hostname is already an IP literal
    literal_ip = _try_parse_ip(hostname)
    if literal_ip is not None:
        _check_public_ip(literal_ip, raw_host=hostname)
        return cleaned

    # Resolve all DNS records and validate every returned IP address
    try:
        addrinfo = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise SSRFError(f"Failed to resolve webhook hostname '{hostname}': {exc}") from exc

    if not addrinfo:
        raise SSRFError(f"DNS resolution for webhook hostname '{hostname}' returned no addresses")

    resolved_ips: set[IPAddress] = set()
    for _family, _socktype, _proto, _canonname, sockaddr in addrinfo:
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise SSRFError(f"Invalid IP address '{raw_ip}' resolved for '{hostname}'") from exc
        resolved_ips.add(ip)

    for ip in resolved_ips:
        _check_public_ip(ip, raw_host=hostname)

    return cleaned


def post_webhook_safe(
    url: str,
    payload: dict[str, Any],
    *,
    timeout_s: float = 5.0,
    settings: Settings | None = None,
) -> tuple[int, str]:
    """Validate webhook URL against SSRF and send a JSON POST with redirects disabled."""
    safe_url = validate_webhook_url(url, settings=settings)
    effective_timeout = min(max(float(timeout_s), 0.1), 30.0)

    with httpx.Client(
        follow_redirects=False,
        timeout=httpx.Timeout(effective_timeout),
    ) as client:
        response = client.post(
            safe_url,
            json=payload,
            headers={"User-Agent": "ChatBI-Olist-Webhook/1.0"},
        )

    if 300 <= response.status_code < 400:
        location = response.headers.get("location", "")
        raise SSRFError(
            f"Webhook redirect ({response.status_code} -> {location!r}) is blocked"
        )

    return response.status_code, response.text
