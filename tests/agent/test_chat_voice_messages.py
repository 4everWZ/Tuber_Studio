"""Focused tests for playable Chat proactive voice messages and arrangement `required_media` binding."""

from __future__ import annotations

import asyncio
import io
import wave
from datetime import date as date_cls
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from tests.support.operations_helpers import ControlledPlatform
from tuber_studio.agent.chat.lookup import operator_facts
from tuber_studio.agent.chat.lookup.personal_agent import Arrangement
from tuber_studio.agent.chat.models import ChatIntent, ChatTurn
from tuber_studio.agent.chat.voice_messages import (
    deliver_chat_voice_message,
    get_voice_message_diagnostic,
    project_voice_message_card,
    revoke_chat_voice_messages,
)
from tuber_studio.agent.heartbeat.service import HeartbeatService
from tuber_studio.app.factory import create_app


def _make_wav_bytes(duration_ms: int = 800, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    nframes = int(sample_rate * (duration_ms / 1000.0))
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(b"\x01\x00" * nframes)
    return buf.getvalue()


def _ts_taipei(year: int, month: int, day: int, hour: int, minute: int = 0) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo("Asia/Taipei")).timestamp()


async def test_owner_dispatch_routes_voice_once_and_rechecks_call_permission(settings, monkeypatch):
    settings.data["omni"]["base_url"] = "https://voice.example/v1"
    settings.provider_keys = {"omni": "test-key"}
    app = create_app(settings, adapter=ControlledPlatform())
    runtime = app.state.runtime
    contacts = runtime.owner_contact
    runtime.heartbeat.configure({"quiet_hours_start": "", "quiet_hours_end": ""})
    spoken = []

    async def synthesize(text, _voice):
        spoken.append(text)
        return _make_wav_bytes()

    monkeypatch.setattr(runtime.voices, "private_speech", synthesize)
    request = contacts.plan_contact_request(
        kind="daily_share", share_source="experience", reason="看完了", summary="那段鼓点我又听了一遍。",
        dedup_key="voice-once", required_media=["voice"],
    )
    result = await contacts.dispatch_request(request.id)
    assert result.status == "delivered", result.unavailable_reason
    await contacts.dispatch_request(request.id)
    assert spoken == [request.summary]
    receipts = contacts.contact_store.list_receipts(request_id=request.id)
    assert len(receipts) == 1 and receipts[0].media_kind == "voice"
    assert receipts[0].provider_receipt.startswith("chat_voice:")
    assert runtime.store.one("SELECT status FROM chat_voice_messages WHERE id=?", (request.id,))["status"] == "ready"
    runtime.private_call.update_policy({"incoming_enabled": True})
    call = contacts.plan_contact_request(
        kind="commitment_followup", reason="复盘", summary="一起复盘", dedup_key="revoked-call",
        required_media=["call"],
    )
    assert call.target_channel == "studio"
    assert call.status == "planned", call.unavailable_reason
    runtime.private_call.update_policy({"incoming_enabled": False})
    stopped = await contacts.dispatch_request(call.id)
    assert stopped.status in {"unavailable", "cancelled", "rejected"}
    assert not runtime.private_call.has_active_or_ringing()
    runtime.private_call.update_policy({"incoming_enabled": True})
    video = contacts.plan_contact_request(
        kind="commitment_followup", reason="约好的视频通话", summary="一起看回放", dedup_key="video-invitation",
        required_media=["video_call"],
    )
    ringing = await contacts.dispatch_request(video.id)
    assert ringing.status == "accepted", ringing.unavailable_reason
    receipt, = contacts.contact_store.list_receipts(request_id=video.id)
    invitation = runtime.private_call.get_call(receipt.external_message_id)
    assert invitation["requested_media"] == ["audio", "camera"]
    assert not invitation["active_media"]["camera"]["enabled"]


def test_chat_proactive_voice_message_synthesis_playback_and_auth(settings, monkeypatch):
    monkeypatch.setenv("TUBER_ADMIN_TOKEN", "secret-admin-token")
    app = create_app(settings, adapter=ControlledPlatform())
    runtime = app.state.runtime
    wav_sample = _make_wav_bytes(800)
    tts_calls: list[str] = []

    async def fake_private_speech(text: str, _voice: dict) -> bytes:
        tts_calls.append(text)
        return wav_sample

    monkeypatch.setattr(runtime.voices, "private_speech", fake_private_speech)

    msg_id = str(uuid4())
    now = 1_800_000_000.0
    delivery = asyncio.run(
        deliver_chat_voice_message(
            runtime,
            request_id=msg_id,
            text="早安，记得把今天的周报发出去。",
            contact_request_id="req_voice_1",
            expires_at=now + 3600.0,
            now=now,
        )
    )
    assert delivery["ok"] is True
    assert delivery["status"] == "delivered"
    assert delivery["media_kind"] == "voice"
    assert delivery["external_message_id"] == msg_id
    assert delivery["provider_receipt"].startswith(f"chat_voice:{msg_id}:")
    assert delivery["duration_ms"] == 800
    assert delivery["audio_url"] == f"/api/v1/agent/chat/turns/{msg_id}/voice-audio"
    assert len(tts_calls) == 1

    # Idempotent replay with the same request_id reuses receipt without re-synthesizing.
    replay = asyncio.run(
        deliver_chat_voice_message(
            runtime,
            request_id=msg_id,
            text="早安，记得把今天的周报发出去。",
            contact_request_id="req_voice_1",
            expires_at=now + 3600.0,
            now=now + 10.0,
        )
    )
    assert replay["ok"] is True
    assert replay["provider_receipt"] == delivery["provider_receipt"]
    assert len(tts_calls) == 1

    client = TestClient(app)
    headers = {"Authorization": "Bearer secret-admin-token"}

    # Unauthenticated playback is rejected.
    unauth = client.get(delivery["audio_url"])
    assert unauth.status_code == 401

    # Authenticated Chat history exposes playable voice_message card with autoplay explicitly False.
    chat_resp = client.get("/api/v1/agent/chat", headers=headers)
    assert chat_resp.status_code == 200
    turns = chat_resp.json()["turns"]
    voice_turn = next(t for t in turns if t["request_id"] == msg_id)
    assert voice_turn["card"]["type"] == "voice_message"
    card_data = voice_turn["card"]["data"]
    assert card_data["status"] == "ready"
    assert card_data["autoplay"] is False
    assert card_data["audio_url"] == delivery["audio_url"]
    assert card_data["duration_ms"] == 800

    # Authenticated playback serves exact WAV bytes with no-store.
    audio_resp = client.get(delivery["audio_url"], headers=headers)
    assert audio_resp.status_code == 200
    assert audio_resp.headers["content-type"].startswith("audio/wav")
    assert "no-store" in audio_resp.headers.get("cache-control", "")
    assert audio_resp.content == wav_sample


def test_chat_voice_message_scope_isolation_revocation_and_expiry(settings, monkeypatch):
    monkeypatch.setenv("TUBER_ADMIN_TOKEN", "secret-admin-token")
    app = create_app(settings, adapter=ControlledPlatform())
    runtime = app.state.runtime
    chat = app.state.operator_chat
    wav_sample = _make_wav_bytes(600)

    async def fake_private_speech(_text: str, _voice: dict) -> bytes:
        return wav_sample

    monkeypatch.setattr(runtime.voices, "private_speech", fake_private_speech)

    now = 1_800_000_000.0
    msg_id = str(uuid4())
    delivery = asyncio.run(
        deliver_chat_voice_message(
            runtime,
            request_id=msg_id,
            text="测试作用域隔离和失效。",
            expires_at=now + 1800.0,
            now=now,
        )
    )
    assert delivery["ok"] is True

    client = TestClient(app)
    headers = {"Authorization": "Bearer secret-admin-token"}

    # 1. Wrong owner principal cannot read audio and card omits audio_url.
    with monkeypatch.context() as mp:
        mp.setattr(chat.context, "private_owner", "other-owner-principal")
        assert client.get(delivery["audio_url"], headers=headers).status_code == 404
        projected_wrong_owner = project_voice_message_card(chat.context, {"id": msg_id}, now=now + 10)
        assert "audio_url" not in projected_wrong_owner

    # 2. Wrong account cannot read audio and card omits audio_url.
    with monkeypatch.context() as mp:
        mp.setattr(chat.context, "account", lambda: "other-account-999")
        assert client.get(delivery["audio_url"], headers=headers).status_code == 404
        projected_wrong_acct = project_voice_message_card(chat.context, {"id": msg_id}, now=now + 10)
        assert "audio_url" not in projected_wrong_acct

    # 3. Switched character cannot read audio.
    orig_char = runtime.character
    with monkeypatch.context() as mp:
        mp.setattr(type(runtime), "character", property(lambda _self: {**orig_char, "id": "other_character_id"}))
        assert client.get(delivery["audio_url"], headers=headers).status_code == 404

    # 4. Authority epoch change invalidates playback (410) and strips audio_url.
    orig_scope = runtime.tasks.scope
    with monkeypatch.context() as mp:
        mp.setattr(runtime.tasks, "scope", lambda: (*orig_scope()[:-1], "epoch-rotated"))
        assert client.get(delivery["audio_url"], headers=headers).status_code == 410
        projected_epoch = project_voice_message_card(chat.context, {"id": msg_id}, now=now + 10)
        assert projected_epoch["status"] == "revoked"
        assert "audio_url" not in projected_epoch

    # 5. Expiration marks message expired, scrubs audio_blob, and strips audio_url.
    projected_expired = project_voice_message_card(chat.context, {"id": msg_id}, now=now + 2000.0)
    assert projected_expired["status"] == "expired"
    assert "audio_url" not in projected_expired
    row_after_expire = runtime.store.one("SELECT status, audio_blob FROM chat_voice_messages WHERE id=?", (msg_id,))
    assert row_after_expire["status"] == "expired"
    assert row_after_expire["audio_blob"] is None
    assert client.get(delivery["audio_url"], headers=headers).status_code == 410

    # 6. Clearing Chat revokes fresh voice messages and scrubs audio bytes.
    msg2 = str(uuid4())
    delivery2 = asyncio.run(
        deliver_chat_voice_message(runtime, request_id=msg2, text="第二条语音。", expires_at=now + 7200.0, now=now)
    )
    assert delivery2["ok"] is True
    assert client.get(delivery2["audio_url"], headers=headers).status_code == 200

    cleared = client.delete("/api/v1/agent/chat", headers=headers)
    assert cleared.status_code == 200
    assert client.get(delivery2["audio_url"], headers=headers).status_code == 404
    row2 = runtime.store.one("SELECT status, audio_blob FROM chat_voice_messages WHERE id=?", (msg2,))
    assert row2["status"] == "revoked"
    assert row2["audio_blob"] is None

    # Explicit revoke helper also works directly.
    msg3 = str(uuid4())
    delivery3 = asyncio.run(
        deliver_chat_voice_message(runtime, request_id=msg3, text="第三条语音。", expires_at=now + 7200.0, now=now)
    )
    assert delivery3["ok"] is True
    assert revoke_chat_voice_messages(runtime.store, request_id=msg3, reason="号主撤权") == 1
    assert client.get(delivery3["audio_url"], headers=headers).status_code == 410


def test_chat_voice_message_synthesis_failure_keeps_diagnostic_no_fake_audio_or_receipt(settings, monkeypatch):
    monkeypatch.setenv("TUBER_ADMIN_TOKEN", "secret-admin-token")
    app = create_app(settings, adapter=ControlledPlatform())
    runtime = app.state.runtime
    tts_attempts: list[str] = []

    async def failing_private_speech(text: str, _voice: dict) -> bytes:
        tts_attempts.append(text)
        raise RuntimeError("tts upstream https://192.0.2.9:8000/v1/audio failed")

    monkeypatch.setattr(runtime.voices, "private_speech", failing_private_speech)

    # 1. Pre-check failure (character mismatch) cancels BEFORE synthesis (0 TTS calls).
    cancelled = asyncio.run(
        deliver_chat_voice_message(
            runtime,
            request_id=str(uuid4()),
            text="不应触发合成",
            expected_character_id="mismatch_char",
        )
    )
    assert cancelled["ok"] is False
    assert cancelled["status"] == "cancelled"
    assert cancelled["provider_receipt"] == ""
    assert len(tts_attempts) == 0

    # 2. Synthesis failure preserves sanitized diagnostic, writes NO fake chat turn or receipt.
    msg_id = str(uuid4())
    failed = asyncio.run(
        deliver_chat_voice_message(
            runtime,
            request_id=msg_id,
            text="这条语音合成会失败。",
            contact_request_id="req_fail_1",
        )
    )
    assert failed["ok"] is False
    assert failed["status"] == "unavailable"
    assert failed["provider_receipt"] == ""
    assert failed["external_message_id"] == ""
    assert failed["audio_url"] == ""
    assert "192.0.2.9" not in failed["diagnostic"]
    assert "[redacted]" in failed["diagnostic"]

    diag = get_voice_message_diagnostic(runtime.store, msg_id)
    assert diag is not None
    assert diag["status"] == "failed"
    assert "192.0.2.9" not in diag["diagnostic"]
    raw_row = runtime.store.one("SELECT audio_blob FROM chat_voice_messages WHERE id=?", (msg_id,))
    assert raw_row["audio_blob"] is None
    assert runtime.store.one("SELECT 1 FROM operator_chat_turns WHERE request_id=?", (msg_id,)) is None

    client = TestClient(app)
    headers = {"Authorization": "Bearer secret-admin-token"}
    assert client.get(f"/api/v1/agent/chat/turns/{msg_id}/voice-audio", headers=headers).status_code == 404


def test_chat_arrangement_binds_required_media_and_guards_call_preauth(settings, monkeypatch):
    async def scenario():
        now_dt = datetime(2026, 11, 25, 10, 0, tzinfo=ZoneInfo("Asia/Taipei"))
        clock_now = [now_dt.timestamp()]
        app = create_app(settings, adapter=ControlledPlatform())
        runtime = app.state.runtime
        store = runtime.store
        chat = app.state.operator_chat

        monkeypatch.setattr(
            operator_facts,
            "now",
            lambda _browsing: datetime.fromtimestamp(clock_now[0], ZoneInfo("Asia/Taipei")),
        )

        hb = HeartbeatService(runtime, store, clock=lambda: clock_now[0])
        runtime.heartbeat = hb
        runtime.owner_contact = hb.owner_contact
        hb.configure({
            "proactive_contact_enabled": True,
            "quiet_hours_start": "",
            "quiet_hours_end": "",
            "commitment_followup_interval_seconds": 3600.0,
            "commitment_max_reminders": 2,
        })

        # 1. Plain text arrangement -> required_media=["text"].
        turn_text = ChatTurn(
            request_id=uuid4(),
            message="明天 09:00 提醒我交周报",
            intent=ChatIntent(
                action="agent_task",
                arrangement=Arrangement(
                    kind="once",
                    quote="明天 09:00 提醒我交周报",
                    local_date=date_cls(2026, 11, 26),
                    local_time="09:00",
                ),
            ),
        )
        res_text = await chat.send(turn_text)
        assert "已预约" in res_text["reply_text"]
        comm_text = next(c for c in hb.owner_contact.list_commitments() if c.task_id == str(turn_text.request_id))
        assert comm_text.required_media == ["text"]

        # 2. Voice arrangement by natural cue -> required_media=["voice"].
        turn_voice = ChatTurn(
            request_id=uuid4(),
            message="明天 09:30 发语音提醒我交周报",
            intent=ChatIntent(
                action="agent_task",
                arrangement=Arrangement(
                    kind="once",
                    quote="明天 09:30 发语音提醒我交周报",
                    local_date=date_cls(2026, 11, 26),
                    local_time="09:30",
                ),
            ),
        )
        res_voice = await chat.send(turn_voice)
        assert "语音提醒" in res_voice["reply_text"]
        comm_voice = next(c for c in hb.owner_contact.list_commitments() if c.task_id == str(turn_voice.request_id))
        assert comm_voice.required_media == ["voice"]

        # 3. Call arrangement WITHOUT pre-authorization -> blocked/downgraded to ["text"] with explicit warning.
        turn_call_blocked = ChatTurn(
            request_id=uuid4(),
            message="明天 10:00 打电话提醒我开会",
            intent=ChatIntent(
                action="agent_task",
                arrangement=Arrangement(
                    kind="once",
                    quote="明天 10:00 打电话提醒我开会",
                    local_date=date_cls(2026, 11, 26),
                    local_time="10:00",
                    media="call",
                ),
            ),
        )
        res_call_blocked = await chat.send(turn_call_blocked)
        assert "未开启来电预授权" in res_call_blocked["reply_text"]
        comm_blocked = next(
            c for c in hb.owner_contact.list_commitments() if c.task_id == str(turn_call_blocked.request_id)
        )
        assert comm_blocked.required_media == ["text"]

        # 4. A companion-only grant does not cover appointment calls.
        runtime.private_call.update_policy({"incoming_enabled": True, "allowed_types": ["companion"]})
        turn_call_wrong_type = ChatTurn(
            request_id=uuid4(),
            message="明天 10:30 打电话提醒我复盘",
            intent=ChatIntent(
                action="agent_task",
                arrangement=Arrangement(
                    kind="once",
                    quote="明天 10:30 打电话提醒我复盘",
                    local_date=date_cls(2026, 11, 26),
                    local_time="10:30",
                    media="call",
                ),
            ),
        )
        res_call_wrong_type = await chat.send(turn_call_wrong_type)
        assert "未开启来电预授权" in res_call_wrong_type["reply_text"]
        comm_wrong_type = next(
            c for c in hb.owner_contact.list_commitments() if c.task_id == str(turn_call_wrong_type.request_id)
        )
        assert comm_wrong_type.required_media == ["text"]

        # 5. Active explicit call pre-authorization allows required_media=["call"].
        runtime.private_call.update_policy({"incoming_enabled": True, "allowed_types": ["appointment"]})
        turn_call_ok = ChatTurn(
            request_id=uuid4(),
            message="明天 11:00 打电话提醒我上线",
            intent=ChatIntent(
                action="agent_task",
                arrangement=Arrangement(
                    kind="once",
                    quote="明天 11:00 打电话提醒我上线",
                    local_date=date_cls(2026, 11, 26),
                    local_time="11:00",
                    media="call",
                ),
            ),
        )
        res_call_ok = await chat.send(turn_call_ok)
        assert "来电提醒" in res_call_ok["reply_text"]
        comm_ok = next(c for c in hb.owner_contact.list_commitments() if c.task_id == str(turn_call_ok.request_id))
        assert comm_ok.required_media == ["call"]

    asyncio.run(scenario())
