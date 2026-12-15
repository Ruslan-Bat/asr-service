"""Security utilities: API key hashing, webhook HMAC signing, and SSRF/DNS-rebinding defense."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import secrets
import socket
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

API_KEY_PREFIX = "asr_live_"
MAX_WEBHOOK_URL_LENGTH = 2048


class WebhookValidationError(ValueError):
    """Raised when a webhook URL fails syntax, scheme, DNS, or SSRF validation."""


def generate_api_key() -> tuple[str, str, str]:
    """Generate a new API key returning (plaintext_key, key_prefix, sha256_hex)."""
    plaintext = f"{API_KEY_PREFIX}{secrets.token_urlsafe(32)}"
    key_prefix = plaintext[:16]
    key_hash = hash_api_key(plaintext)
    return plaintext, key_prefix, key_hash


def hash_api_key(plaintext_key: str) -> str:
    """Return hex SHA-256 hash of a plaintext API key."""
    return hashlib.sha256(plaintext_key.encode("utf-8")).hexdigest()


def sign_webhook_payload(
    raw_body: bytes,
    secret: str,
    timestamp: int | None = None,
) -> tuple[int, str]:
    """Compute X-ASR-Signature header value: t=<unix_ts>,v1=<hmac_sha256_hex>."""
    ts = int(time.time()) if timestamp is None else timestamp
    signed_payload = f"{ts}.".encode() + raw_body
    digest = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return ts, f"t={ts},v1={digest}"


def verify_webhook_signature(
    raw_body: bytes,
    signature_header: str,
    secret: str,
    *,
    tolerance_sec: int = 300,
    now_ts: int | None = None,
) -> bool:
    """Verify an X-ASR-Signature header using constant-time HMAC comparison."""
    parts: dict[str, str] = {}
    for token in signature_header.split(","):
        if "=" not in token:
            return False
        k, v = token.split("=", 1)
        parts[k.strip()] = v.strip()

    if "t" not in parts or "v1" not in parts:
        return False
    try:
        ts = int(parts["t"])
    except ValueError:
        return False

    current_ts = int(time.time()) if now_ts is None else now_ts
    if abs(current_ts - ts) > tolerance_sec:
        return False

    _, expected_header = sign_webhook_payload(raw_body, secret, timestamp=ts)
    expected_v1 = expected_header.split("v1=", 1)[1]
    return hmac.compare_digest(parts["v1"], expected_v1)


def is_globally_routable_ip(ip_str: str) -> bool:
    """Return True strictly if ip_str is a publicly routable IPv4 or IPv6 address."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False

    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped

    return bool(
        addr.is_global
        and not addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_multicast
        and not addr.is_reserved
        and not addr.is_unspecified,
    )


@dataclass(frozen=True, slots=True)
class ResolvedWebhookTarget:
    """Validated and IP-pinned webhook destination to prevent DNS rebinding."""

    original_url: str
    scheme: str
    hostname: str
    port: int
    path_and_query: str
    resolved_ip: str
    host_header: str
    pinned_url: str


async def validate_and_resolve_webhook_url(
    url: str,
    *,
    allow_http: bool = False,
) -> ResolvedWebhookTarget:
    """Validate webhook URL and resolve DNS, ensuring every A/AAAA record is globally routable."""
    if not url or len(url) > MAX_WEBHOOK_URL_LENGTH:
        msg = "Webhook URL is empty or exceeds maximum length"
        raise WebhookValidationError(msg)

    if any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        msg = "Webhook URL contains invalid control characters"
        raise WebhookValidationError(msg)

    parsed = urlsplit(url)
    allowed_schemes = {"https", "http"} if allow_http else {"https"}
    if parsed.scheme.lower() not in allowed_schemes:
        msg = f"Unsupported webhook URL scheme: {parsed.scheme!r}"
        raise WebhookValidationError(msg)

    if parsed.username is not None or parsed.password is not None:
        msg = "Webhook URL must not contain embedded credentials"
        raise WebhookValidationError(msg)

    hostname = parsed.hostname
    if not hostname:
        msg = "Webhook URL must include a valid hostname"
        raise WebhookValidationError(msg)

    scheme = parsed.scheme.lower()
    default_port = 443 if scheme == "https" else 80
    try:
        port = parsed.port if parsed.port is not None else default_port
    except ValueError as exc:
        msg = "Webhook URL contains an invalid port"
        raise WebhookValidationError(msg) from exc

    if port < 1 or port > 65535:
        msg = "Webhook URL port out of range"
        raise WebhookValidationError(msg)

    resolved_ips: list[str] = []
    try:
        ipaddress.ip_address(hostname)
        resolved_ips.append(hostname)
    except ValueError:
        loop = asyncio.get_running_loop()
        try:
            addrinfo = await loop.getaddrinfo(
                hostname,
                port,
                family=socket.AF_UNSPEC,
                type=socket.SOCK_STREAM,
            )
        except socket.gaierror as exc:
            msg = f"Failed to resolve webhook hostname {hostname!r}"
            raise WebhookValidationError(msg) from exc

        for entry in addrinfo:
            sockaddr = entry[4]
            ip_str = str(sockaddr[0])
            if ip_str not in resolved_ips:
                resolved_ips.append(ip_str)

    if not resolved_ips:
        msg = f"Webhook hostname {hostname!r} resolved to no IP addresses"
        raise WebhookValidationError(msg)

    for ip_str in resolved_ips:
        if not is_globally_routable_ip(ip_str):
            msg = f"Webhook destination resolves to non-global IP address: {ip_str}"
            raise WebhookValidationError(msg)

    chosen_ip = resolved_ips[0]
    ip_host = f"[{chosen_ip}]" if ":" in chosen_ip else chosen_ip
    path = parsed.path or "/"
    path_and_query = f"{path}?{parsed.query}" if parsed.query else path
    host_header = hostname if port == default_port else f"{hostname}:{port}"
    pinned_url = f"{scheme}://{ip_host}:{port}{path_and_query}"

    return ResolvedWebhookTarget(
        original_url=url,
        scheme=scheme,
        hostname=hostname,
        port=port,
        path_and_query=path_and_query,
        resolved_ip=chosen_ip,
        host_header=host_header,
        pinned_url=pinned_url,
    )