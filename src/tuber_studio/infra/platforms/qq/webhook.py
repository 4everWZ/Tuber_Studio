"""QQ Bot dispatch verification and event decoding. Never trust text for identity."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tuber_studio.core.inbound import InboundKind
from tuber_studio.core.social import Inbound, Webhook

from ..social_http import required
from .voice import proof, voice_source

_MEMBERSHIP = {
    "GROUP_ADD_ROBOT": "joined",
    "GROUP_DEL_ROBOT": "left",
    "FRIEND_ADD": "joined",
    "FRIEND_DEL": "left",
}


def _timestamp(value) -> float:
    if type(value) is int:
        return float(value)
    when = datetime.fromisoformat(value)
    if when.tzinfo is None:
        raise ValueError
    return when.timestamp()


def _event(payload: dict) -> Inbound | None:
    kind = required(payload, "t")
    data = payload["d"]
    if kind in _MEMBERSHIP:
        group = kind.startswith("GROUP_")
        peer = required(data, "group_openid" if group else "openid")
        return Inbound(
            id=required(payload, "id"),
            scope="group" if group else "direct",
            peer=peer,
            sender=required(data, "op_member_openid") if group else peer,
            kind=_MEMBERSHIP[kind],
            at=_timestamp(data["timestamp"]),
        )
    if kind not in {"C2C_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"}:
        return None

    group = kind != "C2C_MESSAGE_CREATE"
    author = data["author"]
    sender = required(author, "member_openid" if group else "user_openid")
    peer = required(data, "group_openid") if group else sender
    message_id = required(data, "id")
    # Ignore unrelated scene fields (including authentication tokens).
    scene = {}
    for entry in (data.get("message_scene") or {}).get("ext") or ():
        key, _, value = entry.partition("=")
        if key in {"msg_idx", "ref_msg_idx"} and value:
            scene[key] = value
    index = scene.get("msg_idx", "")
    mentioned = group and (
        kind == "GROUP_AT_MESSAGE_CREATE"
        or any(
            item.get("is_you") is True and item.get("scope") != "all" for item in data.get("mentions") or ()
        )
    )
    attachments = data.get("attachments") or []
    message_type = data.get("message_type", 0)
    origin = InboundKind.GROUP if group else InboundKind.USER
    if author.get("bot") is True:
        origin = InboundKind.SERVICE
    elif type(message_type) is not int or message_type not in (0, 103):
        origin = InboundKind.UNKNOWN
    voice = (
        origin in (InboundKind.USER, InboundKind.GROUP)
        and isinstance(attachments, list)
        and len(attachments) == 1
        and isinstance(attachments[0], dict)
        and attachments[0].get("content_type") == "voice"
        and (message_type == 0 or (message_type == 103 and bool(scene.get("ref_msg_idx"))))
    )
    context = {"msg_id": message_id, "msg_idx": index, "peer": peer, "group": group}
    if voice:
        context["voice_source"] = voice_source(attachments[0])
    return Inbound(
        id=index or message_id,
        source_kind=origin,
        scope="group" if group else "direct",
        peer=peer,
        sender=sender,
        name=author.get("member_nickname") or author.get("username") or "",
        text="" if voice else data.get("content") or "",
        voice=voice,
        mentioned=mentioned,
        quote=scene.get("ref_msg_idx", ""),
        # Preserve an original native voice message; the domain separately gates
        # voice transcripts from owner-command handling.
        forwarded=bool(
            (attachments and not voice)
            or message_type not in (0, 103)
            or (message_type == 103 and not scene.get("ref_msg_idx"))
        ),
        at=_timestamp(data["timestamp"]),
        context=context,
    )


def _fresh(stamp: str) -> bool:
    return bool(re.fullmatch("[0-9]{10}", stamp)) and abs(time.time() - int(stamp)) <= 300


def verify(session: dict, headers: dict[str, str], body: bytes) -> Webhook:
    headers = {k.lower(): v for k, v in headers.items()}
    denied = Webhook(status=403)
    if headers.get("x-bot-appid") != required(session, "app_id"):
        return denied
    seed = (required(session, "secret").encode() * 32)[:32]
    private = Ed25519PrivateKey.from_private_bytes(seed)
    try:
        payload = json.loads(body)
        if payload["op"] == 13:
            # This handshake is unsigned. Restrict its signing input to a token,
            # never permit arbitrary JSON that could be reused as a dispatch.
            token = required(payload["d"], "plain_token")
            stamp = required(payload["d"], "event_ts")
            if not _fresh(stamp) or not re.fullmatch("[A-Za-z0-9_=-]{1,256}", token):
                return denied
            signature = private.sign((stamp + token).encode()).hex()
            return Webhook(body={"plain_token": token, "signature": signature})

        stamp = headers.get("x-signature-timestamp", "")
        signature = headers.get("x-signature-ed25519", "")
        if not _fresh(stamp) or not re.fullmatch("[A-Fa-f0-9]{128}", signature):
            return denied
        private.public_key().verify(bytes.fromhex(signature), stamp.encode() + body)
        if payload["op"] != 0:
            return Webhook(status=400)
        event = _event(payload)
        if event and event.voice:
            event.context["voice_source"]["proof"] = proof(session, event.context)
    except InvalidSignature:
        return denied
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        return Webhook(status=400)
    return Webhook(events=[event] if event else [], body={"op": 12, "d": 0})
