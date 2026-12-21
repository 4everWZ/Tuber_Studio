"""Shared Omni realtime ticket minting and HMAC voice-origin verification helpers."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from urllib.parse import urlsplit

import httpx

from ...core.config import omni_base
from ...core.models import content_hash
from ...core.validation import endpoint


class VoiceOriginError(ValueError):
    """Raised when an Omni realtime ticket or signed ASR transcript fails verification."""


def browser_socket_origin(service_origin: str) -> str:
    """Resolve the browser WebSocket origin for the configured Omni gateway."""
    public = os.environ.get("TUBER_PRIVATE_REALTIME_PUBLIC_ORIGIN")
    deployed = os.environ.get("OMNI_GATEWAY_URL")
    if public and deployed and omni_base(deployed) == service_origin + "/v1":
        public = endpoint(public)
        if urlsplit(public).scheme != "https" or urlsplit(public).path:
            raise ValueError("私聊浏览器入口须为 HTTPS 源")
        return public.replace("https", "wss", 1)
    parsed = urlsplit(service_origin)
    if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("私聊浏览器入口须为 HTTPS 或回环源")
    return service_origin.replace("http", "ws", 1)


def private_service(settings) -> tuple[str, str] | None:
    """Return `(origin, token)` when Omni realtime credentials and origin are configured."""
    origin = settings.data["omni"]["base_url"].removesuffix("/v1")
    token = settings.provider_key("omni")
    if not token:
        return None
    try:
        browser_socket_origin(origin)
    except ValueError:
        return None
    return origin, token


async def mint_ticket(origin: str, token: str, *, path: str = "/v1/realtime") -> str:
    """Mint a single-use browser WebSocket ticket from Omni `/v1/browser-tickets`."""
    from .http_api import prepare_media_service

    async with httpx.AsyncClient(
        base_url=origin + "/v1/", headers={"Authorization": "Bearer " + token},
        timeout=8, trust_env=False, follow_redirects=False,
    ) as client:
        await prepare_media_service(client, "omni")
        response = await client.post(
            origin + "/v1/browser-tickets",
            headers={"Authorization": "Bearer " + token},
            json={"path": path},
        )
        response.raise_for_status()
        data = response.json()
    ticket = data.get("ticket") if isinstance(data, dict) else None
    if not isinstance(ticket, str) or ticket == token or not re.fullmatch(r"[A-Za-z0-9_-]{20,128}", ticket):
        raise ValueError("invalid ticket")
    return ticket


def sign_voice_fields(key: str, fields: list | tuple) -> str:
    """Compute canonical HMAC-SHA256 signature over compact JSON fields."""
    encoded = json.dumps(list(fields), ensure_ascii=False, separators=(",", ":")).encode()
    return hmac.digest(key.encode(), encoded, "sha256").hex()


def build_ticket_context(key: str, ticket: str, scope) -> dict[str, str]:
    """Bind a minted realtime ticket hash to an authorized studio scope."""
    digest = hashlib.sha256(ticket.encode()).hexdigest()
    return {
        "ticket_hash": digest,
        "scope_signature": sign_voice_fields(key, ["studio.mic.v1", digest, content_hash(scope)]),
    }


def verify_call_signature(ticket_hash: str, scope_signature: str, key: str, scope) -> None:
    """Verify the `studio.mic.v1` scope signature bound to a realtime call ticket."""
    expected = sign_voice_fields(key, ["studio.mic.v1", ticket_hash, content_hash(scope)])
    if not hmac.compare_digest(expected, scope_signature):
        raise VoiceOriginError("通话授权已变化，请重新开始通话")


def verify_voice_origin(
    *,
    ticket_hash: str,
    scope_signature: str,
    capture_id: str,
    samples: int,
    machine_text: str,
    receipt: str,
    transcript_receipt: str | None,
    key: str,
    scope,
    for_routing: bool = False,
) -> None:
    """Verify `studio.mic.v1`, `omni.mic.v1`, and `omni.asr.v1` signatures for an utterance."""
    verify_call_signature(ticket_hash, scope_signature, key, scope)
    fields = [ticket_hash, capture_id, samples, machine_text]
    expected = sign_voice_fields(key, ["omni.mic.v1", *fields])
    if not hmac.compare_digest(expected, receipt):
        raise VoiceOriginError("无法核实通话录音来源或当前号主、角色已变化")
    if for_routing and not hmac.compare_digest(
        sign_voice_fields(key, ["omni.asr.v1", *fields]), transcript_receipt or ""
    ):
        raise VoiceOriginError("这段转写可在通话里确认后交办。")
