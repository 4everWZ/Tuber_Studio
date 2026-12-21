"""Real playable proactive voice messages in Chat and media binding for arrangements.

Standalone helper designed for direct Chat use and for J-line's owner_contact adapter
without modifying `agent/heartbeat/contact_*` or `agent/heartbeat/service.py`.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import time
import wave
from typing import Any, Literal
from urllib.parse import quote

from fastapi import HTTPException
from fastapi.responses import Response

from ...core.store import dump
from ..heartbeat.state import sanitize_pulse_text

VoiceMessageStatus = Literal["ready", "failed", "revoked", "expired"]
ArrangementMedia = Literal["text", "voice", "call"]

CALL_PREAUTH_KEY = "owner_call_preauthorized"
_VOICE_CUES = ("发语音", "用语音", "语音提醒", "语音告诉", "语音通知", "发条语音", "发个语音", "语音消息")
_CALL_CUES = ("打电话", "来电提醒", "给我来电", "拨打电话", "语音通话提醒", "打个电话", "来电叫我")


def install_chat_voice_storage(store: Any) -> None:
    """Create the private SQLite table backing playable Chat voice messages."""
    with store.db:
        store.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS chat_voice_messages(
                id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL DEFAULT '',
                account_id TEXT NOT NULL DEFAULT '',
                character_id TEXT NOT NULL DEFAULT '',
                character_version INTEGER NOT NULL DEFAULT 1,
                conversation_id TEXT NOT NULL DEFAULT '',
                authority_epoch TEXT NOT NULL DEFAULT '',
                contact_request_id TEXT NOT NULL DEFAULT '',
                text TEXT NOT NULL DEFAULT '',
                voice_profile TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'failed',
                audio_blob BLOB,
                mime_type TEXT NOT NULL DEFAULT 'audio/wav',
                sha256 TEXT NOT NULL DEFAULT '',
                duration_ms INTEGER NOT NULL DEFAULT 0,
                diagnostic TEXT NOT NULL DEFAULT '',
                expires_at REAL,
                created_at REAL NOT NULL DEFAULT 0.0
            );
            CREATE INDEX IF NOT EXISTS idx_chat_voice_scope
                ON chat_voice_messages(owner_id, character_id, account_id, conversation_id, created_at DESC);
            """
        )


def is_call_preauthorized(runtime: Any, *, now: float | None = None) -> bool:
    """Return True only when explicit owner call pre-authorization is active."""
    store = getattr(runtime, "store", None)
    if store is None:
        return False
    saved = store.get(CALL_PREAUTH_KEY)
    current = time.time() if now is None else float(now)
    if isinstance(saved, dict):
        if not saved.get("enabled"):
            return False
        expires_at = saved.get("expires_at")
        if expires_at is not None and current >= float(expires_at):
            return False
        return True
    return bool(saved is True)


def resolve_arrangement_required_media(
    message: str,
    *,
    requested_media: ArrangementMedia | None = None,
    runtime: Any = None,
    call_preauthorized: bool | None = None,
    now: float | None = None,
) -> tuple[list[ArrangementMedia], str | None]:
    """Bind arrangement `required_media` strictly to the owner's explicit choice and call pre-auth."""
    cleaned = str(message or "").strip()
    chosen: ArrangementMedia = "text"
    if requested_media in {"text", "voice", "call"}:
        chosen = requested_media
    elif any(cue in cleaned for cue in _CALL_CUES):
        chosen = "call"
    elif any(cue in cleaned for cue in _VOICE_CUES):
        chosen = "voice"

    if chosen == "call":
        preauth = call_preauthorized if call_preauthorized is not None else is_call_preauthorized(runtime, now=now)
        if not preauth:
            return (
                ["text"],
                "未开启来电预授权，不能自动发起工坊来电；本次预约已改按文字提醒保存。",
            )
        return ["call"], None
    return [chosen], None


def _wav_duration_ms(data: bytes) -> int:
    if not data or len(data) < 44:
        raise ValueError("音频数据不完整")
    with wave.open(io.BytesIO(data), "rb") as wav:
        frames = wav.getnframes()
        rate = wav.getframerate()
        if frames <= 0 or rate <= 0:
            raise ValueError("音频帧数或采样率无效")
        return max(1, int(round((frames / rate) * 1000)))


def _safe_diagnostic(exc: Exception | str) -> str:
    raw = str(exc) if isinstance(exc, Exception) else str(exc or "")
    cleaned = sanitize_pulse_text(raw, owner_label="你")
    cleaned = re.sub(r"https?://\S+", "[redacted]", cleaned)
    return (cleaned or "语音合成失败，请检查当前角色音色或语音服务")[:240]


def _resolve_scope(runtime: Any) -> tuple[str, str, str, int, str, str]:
    store = runtime.store
    char = runtime.character
    char_id = str(char.get("id") or "")
    char_version = int(char.get("version") or 1)
    tasks = getattr(runtime, "tasks", None)
    identity = getattr(tasks, "identity", None)
    owner_id = str(getattr(identity, "principal", "") or "")
    epoch = ""
    if tasks is not None and callable(getattr(tasks, "scope", None)):
        try:
            scope = tasks.scope()
            if scope:
                epoch = str(scope[-1])
        except Exception:
            epoch = ""
    account_id = ""
    browsing = getattr(runtime, "browsing", None)
    if browsing is not None:
        from ...operations.facade import history_scope

        account_id = str(history_scope(browsing)[0] or "")
    elif (acct := getattr(runtime, "account", None)) is not None and callable(getattr(acct, "display_account_id", None)):
        account_id = str(acct.display_account_id() or "")
    conversation_id = str(store.get(f"operator_conversation:{owner_id}:{char_id}", char_id))
    return owner_id, account_id, char_id, char_version, conversation_id, epoch


def _ensure_turns_table(store: Any) -> None:
    store.execute(
        "CREATE TABLE IF NOT EXISTS operator_chat_turns ("
        "request_id TEXT PRIMARY KEY, character_id TEXT NOT NULL, character_version INTEGER NOT NULL, "
        "message TEXT NOT NULL, result TEXT NOT NULL, created_at REAL NOT NULL)"
    )


def chat_voice_audio_url(request_id: str) -> str:
    return f"/api/v1/agent/chat/turns/{quote(str(request_id), safe='')}/voice-audio"


def _persist_failed_voice(
    store: Any,
    *,
    msg_id: str,
    owner_id: str,
    account_id: str,
    char_id: str,
    char_version: int,
    conversation_id: str,
    epoch: str,
    contact_request_id: str,
    text: str,
    voice_profile: str,
    diagnostic: str,
    expires_at: float | None,
    now: float,
) -> dict[str, Any]:
    with store.db:
        store.db.execute(
            """
            INSERT OR REPLACE INTO chat_voice_messages(
                id, owner_id, account_id, character_id, character_version, conversation_id,
                authority_epoch, contact_request_id, text, voice_profile, status,
                audio_blob, mime_type, sha256, duration_ms, diagnostic, expires_at, created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL,'audio/wav','',0,?,?,?)
            """,
            (
                msg_id, owner_id, account_id, char_id, char_version, conversation_id,
                epoch, contact_request_id, text, voice_profile, "failed",
                diagnostic, expires_at, now,
            ),
        )
    return {
        "ok": False,
        "status": "unavailable",
        "media_kind": "voice",
        "voice_message_id": msg_id,
        "external_message_id": "",
        "provider_receipt": "",
        "audio_url": "",
        "duration_ms": 0,
        "diagnostic": diagnostic,
    }


async def deliver_chat_voice_message(
    runtime: Any,
    *,
    request_id: str,
    text: str,
    conversation_id: str = "",
    contact_request_id: str = "",
    title: str = "主动语音消息",
    kind: str = "proactive_voice",
    expires_at: float | None = None,
    expected_owner_id: str | None = None,
    expected_account_id: str | None = None,
    expected_character_id: str | None = None,
    expected_authority_epoch: str | None = None,
    notify_delivery: Any = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Synthesize real private speech and deliver a playable, non-autoplay voice message into Chat.

    Intended to be called by J-line's contact adapter when `target.channel == "chat"` and
    `"voice"` is in `request.required_media`. Never fabricates audio or external sends on failure.
    """
    store = runtime.store
    install_chat_voice_storage(store)
    _ensure_turns_table(store)
    current = time.time() if now is None else float(now)
    msg_id = str(request_id or "").strip()
    spoken = sanitize_pulse_text(text, owner_label="你").strip()
    if not msg_id or not spoken:
        return {
            "ok": False,
            "status": "rejected",
            "media_kind": "voice",
            "voice_message_id": msg_id,
            "external_message_id": "",
            "provider_receipt": "",
            "audio_url": "",
            "duration_ms": 0,
            "diagnostic": "缺少有效的语音消息编号或正文",
        }

    existing = store.one("SELECT * FROM chat_voice_messages WHERE id=?", (msg_id,))
    if existing is not None:
        if existing["status"] == "ready":
            return {
                "ok": True,
                "status": "delivered",
                "media_kind": "voice",
                "voice_message_id": msg_id,
                "external_message_id": msg_id,
                "provider_receipt": f"chat_voice:{msg_id}:{str(existing['sha256'])[:16]}",
                "audio_url": chat_voice_audio_url(msg_id),
                "duration_ms": int(existing["duration_ms"] or 0),
                "diagnostic": "",
            }
        return {
            "ok": False,
            "status": "unavailable",
            "media_kind": "voice",
            "voice_message_id": msg_id,
            "external_message_id": "",
            "provider_receipt": "",
            "audio_url": "",
            "duration_ms": 0,
            "diagnostic": str(existing["diagnostic"] or "语音消息不可用"),
        }

    owner_id, account_id, char_id, char_version, active_conv, epoch = _resolve_scope(runtime)
    target_conv = str(conversation_id or active_conv)

    def _scope_valid() -> str | None:
        cur_owner, cur_acct, cur_char, cur_ver, cur_conv, cur_epoch = _resolve_scope(runtime)
        if expected_owner_id is not None and cur_owner != expected_owner_id:
            return "号主身份已变化，取消语音投递"
        if expected_account_id is not None and cur_acct != expected_account_id:
            return "账号已切换，取消语音投递"
        if expected_character_id is not None and cur_char != expected_character_id:
            return "角色已切换，取消语音投递"
        if expected_authority_epoch and cur_epoch and cur_epoch != expected_authority_epoch:
            return "授权版本已变化，取消语音投递"
        if (cur_owner, cur_acct, cur_char, cur_ver, cur_epoch) != (owner_id, account_id, char_id, char_version, epoch):
            return "合成期间会话或角色授权已变化"
        if target_conv != cur_conv:
            return "目标对话已清空或切换，取消语音投递"
        if expires_at is not None and current >= float(expires_at):
            return "主动语音请求已超过有效时间"
        ops = getattr(runtime, "operations", None)
        if ops is not None and callable(getattr(ops, "policy", None)) and ops.policy().get("emergency"):
            return "紧急停止中，暂不投递主动语音"
        if store.get("browsing_review_session", {}).get("state") in {"starting", "running"}:
            return "验收期间不投递主动语音"
        return None

    if pre_err := _scope_valid():
        return {
            "ok": False,
            "status": "cancelled",
            "media_kind": "voice",
            "voice_message_id": msg_id,
            "external_message_id": "",
            "provider_receipt": "",
            "audio_url": "",
            "duration_ms": 0,
            "diagnostic": pre_err,
        }

    char = runtime.character
    voice_profile_name = str(char.get("voice_profile") or "")
    try:
        voice = runtime.settings.voice(voice_profile_name)
    except Exception as exc:
        return _persist_failed_voice(
            store, msg_id=msg_id, owner_id=owner_id, account_id=account_id, char_id=char_id,
            char_version=char_version, conversation_id=target_conv, epoch=epoch,
            contact_request_id=contact_request_id, text=spoken, voice_profile=voice_profile_name,
            diagnostic=_safe_diagnostic(exc), expires_at=expires_at, now=current,
        )

    voices = getattr(runtime, "voices", None)
    if voices is None or not callable(getattr(voices, "private_speech", None)):
        return _persist_failed_voice(
            store, msg_id=msg_id, owner_id=owner_id, account_id=account_id, char_id=char_id,
            char_version=char_version, conversation_id=target_conv, epoch=epoch,
            contact_request_id=contact_request_id, text=spoken, voice_profile=voice_profile_name,
            diagnostic="语音合成服务不可用", expires_at=expires_at, now=current,
        )

    try:
        wav_bytes = await voices.private_speech(spoken, voice)
        if not isinstance(wav_bytes, (bytes, bytearray)):
            raise ValueError("语音服务未返回有效音频字节")
        raw_wav = bytes(wav_bytes)
        duration_ms = _wav_duration_ms(raw_wav)
        digest = hashlib.sha256(raw_wav).hexdigest()
    except Exception as exc:
        return _persist_failed_voice(
            store, msg_id=msg_id, owner_id=owner_id, account_id=account_id, char_id=char_id,
            char_version=char_version, conversation_id=target_conv, epoch=epoch,
            contact_request_id=contact_request_id, text=spoken, voice_profile=voice_profile_name,
            diagnostic=_safe_diagnostic(exc), expires_at=expires_at, now=current,
        )

    # Re-verify scope after async synthesis; never persist audio for a revoked/switched session.
    if post_err := _scope_valid():
        return {
            "ok": False,
            "status": "cancelled",
            "media_kind": "voice",
            "voice_message_id": msg_id,
            "external_message_id": "",
            "provider_receipt": "",
            "audio_url": "",
            "duration_ms": 0,
            "diagnostic": post_err,
        }

    audio_url = chat_voice_audio_url(msg_id)
    turn_payload = {
        "account_id": account_id,
        "owner_source": owner_id,
        "conversation_id": target_conv,
        "reply_text": spoken,
        "reply_format": "plain",
        "assistant_only": True,
        "memory_intent": "proactive_voice",
        "character_name": char.get("name") or "Aqua",
        "heartbeat_pulse": {
            "id": msg_id,
            "kind": kind,
            "title": str(title or "主动语音消息")[:120],
            "created_at": current,
        },
        "card": {
            "type": "voice_message",
            "data": {
                "id": msg_id,
                "status": "ready",
                "audio_url": audio_url,
                "duration_ms": duration_ms,
                "mime_type": "audio/wav",
                "autoplay": False,
                "transcript": spoken,
                "expires_at": expires_at,
            },
        },
    }
    with store.db:
        store.db.execute(
            """
            INSERT INTO chat_voice_messages(
                id, owner_id, account_id, character_id, character_version, conversation_id,
                authority_epoch, contact_request_id, text, voice_profile, status,
                audio_blob, mime_type, sha256, duration_ms, diagnostic, expires_at, created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                msg_id, owner_id, account_id, char_id, char_version, target_conv,
                epoch, contact_request_id, spoken, voice_profile_name, "ready",
                raw_wav, "audio/wav", digest, duration_ms, "", expires_at, current,
            ),
        )
        store.db.execute(
            "INSERT OR IGNORE INTO operator_chat_turns VALUES(?,?,?,?,?,?)",
            (msg_id, char_id, char_version, "", dump(turn_payload), current),
        )

    if callable(notify_delivery):
        notify_delivery(msg_id, kind)
    else:
        chat_svc = getattr(runtime, "operator_chat", None)
        transport = getattr(chat_svc, "transport", None)
        notifier = getattr(transport, "notify_heartbeat_pulse", None)
        if callable(notifier):
            notifier(msg_id, kind)

    return {
        "ok": True,
        "status": "delivered",
        "media_kind": "voice",
        "voice_message_id": msg_id,
        "external_message_id": msg_id,
        "provider_receipt": f"chat_voice:{msg_id}:{digest[:16]}",
        "audio_url": audio_url,
        "duration_ms": duration_ms,
        "diagnostic": "",
    }


def revoke_chat_voice_messages(
    store: Any,
    *,
    request_id: str | None = None,
    conversation_id: str | None = None,
    owner_id: str | None = None,
    character_id: str | None = None,
    reason: str = "会话已撤销或清空",
) -> int:
    """Revoke playable voice messages and scrub stored audio bytes."""
    install_chat_voice_storage(store)
    clauses: list[str] = ["status='ready'"]
    args: list[Any] = []
    if request_id is not None:
        clauses.append("id=?")
        args.append(request_id)
    if conversation_id is not None:
        clauses.append("conversation_id=?")
        args.append(conversation_id)
    if owner_id is not None:
        clauses.append("owner_id=?")
        args.append(owner_id)
    if character_id is not None:
        clauses.append("character_id=?")
        args.append(character_id)
    with store.db:
        res = store.db.execute(
            f"UPDATE chat_voice_messages SET status='revoked', audio_blob=NULL, diagnostic=? WHERE {' AND '.join(clauses)}",
            (str(reason or "已撤销")[:240], *args),
        )
    return int(res.rowcount or 0)


def _current_task_epoch(runtime: Any) -> str:
    tasks = getattr(runtime, "tasks", None)
    if tasks is not None and callable(getattr(tasks, "scope", None)):
        try:
            scope = tasks.scope()
            if scope:
                return str(scope[-1])
        except Exception:
            pass
    return ""


def _validate_voice_access(ctx: Any, row: dict[str, Any], *, now: float) -> tuple[bool, str, int]:
    char = ctx.runtime.character
    if (
        row["owner_id"] != ctx.private_owner
        or row["character_id"] != char["id"]
        or int(row["character_version"]) != int(char["version"])
        or row["account_id"] != ctx.account()
        or row["conversation_id"] != ctx.conversation(char)
    ):
        return False, "仅原号主当前会话、角色与账号可播放此语音", 404
    if row["status"] == "revoked":
        return False, str(row.get("diagnostic") or "语音消息已撤权"), 410
    if row["status"] == "expired":
        return False, "语音消息已过期", 410
    if row["status"] != "ready":
        return False, str(row.get("diagnostic") or "语音消息不可播放"), 404
    cur_epoch = _current_task_epoch(ctx.runtime)
    if row.get("authority_epoch") and cur_epoch and str(row["authority_epoch"]) != cur_epoch:
        return False, "授权版本已变化，语音消息已失效", 410
    expires_at = row.get("expires_at")
    if expires_at is not None and now >= float(expires_at):
        with ctx.store.db:
            ctx.store.db.execute(
                "UPDATE chat_voice_messages SET status='expired', audio_blob=NULL, diagnostic='语音消息已过期' WHERE id=?",
                (row["id"],),
            )
        return False, "语音消息已过期", 410
    return True, "", 200


def project_voice_message_card(ctx: Any, card_data: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
    """Project live playable vs expired/revoked/failed state for a `voice_message` card."""
    current = time.time() if now is None else float(now)
    msg_id = str(card_data.get("id") or "")
    install_chat_voice_storage(ctx.store)
    row = ctx.store.one("SELECT * FROM chat_voice_messages WHERE id=?", (msg_id,)) if msg_id else None
    if row is None:
        return {"id": msg_id, "status": "unavailable", "autoplay": False, "diagnostic": "语音消息不可用"}
    ok, reason, _ = _validate_voice_access(ctx, dict(row), now=current)
    if not ok:
        status = row["status"] if row["status"] in {"revoked", "expired", "failed"} else "unavailable"
        if "过期" in reason:
            status = "expired"
        elif "撤权" in reason or "授权" in reason:
            status = "revoked"
        return {
            "id": msg_id,
            "status": status,
            "autoplay": False,
            "transcript": str(row.get("text") or ""),
            "diagnostic": reason,
        }
    return {
        "id": msg_id,
        "status": "ready",
        "audio_url": chat_voice_audio_url(msg_id),
        "duration_ms": int(row["duration_ms"] or 0),
        "mime_type": str(row.get("mime_type") or "audio/wav"),
        "autoplay": False,
        "transcript": str(row.get("text") or ""),
        "expires_at": row.get("expires_at"),
    }


def read_chat_voice_audio(ctx: Any, request_id: str, *, now: float | None = None) -> Response:
    """Serve private playable WAV bytes strictly to the matching owner, session, character, and account."""
    current = time.time() if now is None else float(now)
    install_chat_voice_storage(ctx.store)
    row = ctx.store.one("SELECT * FROM chat_voice_messages WHERE id=?", (str(request_id),))
    if row is None:
        raise HTTPException(404, "找不到这条语音消息")
    if ctx.turn(str(request_id)) is None:
        raise HTTPException(404, "语音消息所属会话记录已不可用")
    ok, reason, status_code = _validate_voice_access(ctx, dict(row), now=current)
    if not ok:
        raise HTTPException(status_code, reason)
    blob = row["audio_blob"]
    if not blob or hashlib.sha256(bytes(blob)).hexdigest() != str(row["sha256"] or ""):
        raise HTTPException(410, "语音音频已不可用")
    return Response(
        content=bytes(blob),
        media_type=str(row.get("mime_type") or "audio/wav"),
        headers={"Cache-Control": "no-store"},
    )


def get_voice_message_diagnostic(store: Any, request_id: str) -> dict[str, Any] | None:
    """Read sanitized metadata & failure diagnostic for a Chat voice message (never exposes raw audio bytes)."""
    install_chat_voice_storage(store)
    row = store.one(
        "SELECT id, owner_id, account_id, character_id, conversation_id, contact_request_id, "
        "status, mime_type, duration_ms, diagnostic, expires_at, created_at FROM chat_voice_messages WHERE id=?",
        (str(request_id),),
    )
    return dict(row) if row is not None else None
