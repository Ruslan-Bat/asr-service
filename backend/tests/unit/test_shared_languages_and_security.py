"""Unit tests for Whisper language codes, webhook HMAC signing, and SSRF protection."""

from __future__ import annotations

import asyncio
import importlib
import socket
from typing import Any

import pytest

from backend.shared.languages import (
    WHISPER_LANGUAGE_CODES,
    WHISPER_LANGUAGES,
    is_valid_whisper_language,
)
from backend.shared.security import (
    API_KEY_PREFIX,
    WebhookValidationError,
    generate_api_key,
    hash_api_key,
    is_globally_routable_ip,
    sign_webhook_payload,
    validate_and_resolve_webhook_url,
    verify_webhook_signature,
)


def test_whisper_languages_has_exact_100_unique_codes_including_yue() -> None:
    assert len(WHISPER_LANGUAGE_CODES) == 100
    assert len(WHISPER_LANGUAGES) == 100
    assert is_valid_whisper_language("en")
    assert is_valid_whisper_language("ru")
    assert is_valid_whisper_language("yue")
    assert not is_valid_whisper_language("xx")
    assert not is_valid_whisper_language("")


def test_whisper_languages_matches_faster_whisper_when_installed() -> None:
    try:
        tokenizer_mod = importlib.import_module("faster_whisper.tokenizer")
    except ModuleNotFoundError:
        pytest.skip("faster_whisper is not installed in this environment")

    upstream_codes = frozenset(tokenizer_mod._LANGUAGE_CODES)
    assert upstream_codes == WHISPER_LANGUAGES


def test_generate_and_hash_api_key() -> None:
    plaintext, prefix, digest = generate_api_key()
    assert plaintext.startswith(API_KEY_PREFIX)
    assert prefix == plaintext[:16]
    assert len(digest) == 64
    assert digest == hash_api_key(plaintext)
    assert digest != plaintext


def test_webhook_hmac_sign_and_verify() -> None:
    secret = "super-secret-signing-key"
    body = b'{"event":"job.completed","job_id":"11111111-1111-1111-1111-111111111111"}'
    ts, header = sign_webhook_payload(body, secret, timestamp=1_700_000_000)

    assert ts == 1_700_000_000
    assert header.startswith("t=1700000000,v1=")
    assert verify_webhook_signature(body, header, secret, now_ts=1_700_000_100)
    assert not verify_webhook_signature(body + b" ", header, secret, now_ts=1_700_000_100)
    assert not verify_webhook_signature(body, header, "wrong-secret", now_ts=1_700_000_100)
    assert not verify_webhook_signature(
        body,
        header,
        secret,
        tolerance_sec=60,
        now_ts=1_700_000_200,
    )
    assert not verify_webhook_signature(body, "malformed-header", secret, now_ts=1_700_000_100)


@pytest.mark.parametrize(
    ("ip_str", "expected"),
    [
        ("93.184.216.34", True),
        ("1.1.1.1", True),
        ("2606:2800:220:1:248:1893:25c8:1946", True),
        ("127.0.0.1", False),
        ("10.0.0.5", False),
        ("172.16.0.1", False),
        ("192.168.1.10", False),
        ("169.254.169.254", False),
        ("100.64.0.1", False),
        ("0.0.0.0", False), # noqa: S104
        ("224.0.0.1", False),
        ("::1", False),
        ("fc00::1", False),
        ("fd12:3456::1", False),
        ("fe80::1", False),
        ("::ffff:127.0.0.1", False),
        ("::ffff:10.1.2.3", False),
        ("::ffff:169.254.169.254", False),
        ("not-an-ip", False),
    ],
)
def test_is_globally_routable_ip(ip_str: str, expected: bool) -> None:
    assert is_globally_routable_ip(ip_str) is expected


async def test_validate_webhook_url_blocks_http_by_default_and_allows_when_enabled() -> None:
    with pytest.raises(WebhookValidationError, match="Unsupported webhook URL scheme"):
        await validate_and_resolve_webhook_url("http://93.184.216.34/hook", allow_http=False)

    target = await validate_and_resolve_webhook_url("http://93.184.216.34/hook", allow_http=True)
    assert target.scheme == "http"
    assert target.resolved_ip == "93.184.216.34"
    assert target.pinned_url == "http://93.184.216.34:80/hook"


async def test_validate_webhook_url_blocks_credentials_and_private_ips() -> None:
    with pytest.raises(WebhookValidationError, match="credentials"):
        await validate_and_resolve_webhook_url("https://user:pass@93.184.216.34/hook")

    for forbidden in (
        "https://127.0.0.1/hook",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/hook",
        "https://[::ffff:127.0.0.1]/hook",
    ):
        with pytest.raises(WebhookValidationError, match="non-global IP"):
            await validate_and_resolve_webhook_url(forbidden)


async def test_validate_webhook_url_rejects_mixed_public_and_private_dns_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()

    async def fake_getaddrinfo(*_args: Any, **_kwargs: Any) -> list[Any]:
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 443, 0, 0)),
        ]

    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(WebhookValidationError, match="non-global IP"):
        await validate_and_resolve_webhook_url("https://hooks.example.com/asr")


async def test_validate_webhook_url_pins_resolved_public_ip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()

    async def fake_getaddrinfo(*_args: Any, **_kwargs: Any) -> list[Any]:
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 8443)),
        ]

    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)
    target = await validate_and_resolve_webhook_url("https://hooks.example.com:8443/cb?x=1")
    assert target.hostname == "hooks.example.com"
    assert target.resolved_ip == "93.184.216.34"
    assert target.host_header == "hooks.example.com:8443"
    assert target.pinned_url == "https://93.184.216.34:8443/cb?x=1"