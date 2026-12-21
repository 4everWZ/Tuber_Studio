"""No platform sockets. Exercise real codec, inbox, permissions and receipt recovery."""

import asyncio
import math
import struct
from unittest.mock import AsyncMock

import httpx
import pytest

from tests.support.social_channels import Wire, direct, receive, set_access
from tests.support.social_channels import social_ready as social_ready
from tests.support.social_channels import social_studio as social_studio
from tuber_studio.agent.social.models import Decision, Send
from tuber_studio.agent.social.service import SocialService
from tuber_studio.core.social import Outbound, VoiceInput
from tuber_studio.infra.media.social_voice import _wav, encode_voice, for_transcription

CAPS = [*Wire.abilities, "receive_voice_direct", "voice_direct", "receive_voice_group", "voice_group"]


def sample():
    return _wav(b"".join(struct.pack("<h", int(math.sin(n / 7) * 8000)) for n in range(24000)))


def audio(key="recording", **fields):
    return direct(key, "").model_copy(
        update={
            "voice": True,
            "context": {"token": "reply-secret", "voice_source": {"proof": "sensitive"}},
            **fields,
        }
    )


@pytest.fixture
async def voices(ready, monkeypatch):
    state, service, wire, _ = ready
    await service.logout("wire")
    original = wire.social_profile()
    monkeypatch.setattr(wire, "abilities", CAPS)
    wire.social_profile = lambda: original.model_copy(update={"capabilities": CAPS, "voice_codec": "silk"})
    wire.download_voice = AsyncMock(return_value=VoiceInput(transcript="周末什么时候有空？"))
    await service.login("wire", {})
    set_access(service, capabilities=CAPS)
    state.runtime.voices.private_speech = AsyncMock(return_value=sample())
    return state.runtime, service, wire


async def test_audio_transcript_cannot_verify_owner_or_execute_command(voices):
    runtime, s, wire = voices
    key, _ = receive(s, direct())
    code = s.challenge(key).code
    wire.download_voice.return_value = VoiceInput(transcript=code)
    _, mid = receive(s, audio(text=code))
    await s.process(mid)
    assert not s.connected("wire")["owner"]
    assert not s.message(mid)["text"] and not s.message(mid)["context"]
    assert s.message(mid)["state"] == "blocked" and code not in s.thread(key).model_dump_json()
    receive(s, direct("proof", code))
    set_access(s, owner_commands=True, capabilities=CAPS)
    wire.download_voice.return_value = VoiceInput(transcript="/设置 默认讲述配音速度（倍）=1.5")
    _, mid = receive(s, audio("cmd"))
    await s.process(mid)
    assert runtime.remotion_skill.policy().default_narration_speed == 1.25
    assert s.message(mid)["state"] == "manual" and not wire.calls


async def test_manual_inbox_asr_once_then_silk_send_and_restart(voices, monkeypatch):
    runtime, s, wire = voices
    source = encode_voice(sample(), "silk")
    wire.download_voice.return_value = VoiceInput(content=source.content)
    asr = AsyncMock()
    asr.transcribe.return_value = {"text": "听得到吗？"}
    monkeypatch.setattr("tuber_studio.agent.social.voice.OmniAsrClient.from_settings", lambda settings: asr)
    wire.events = [audio()]
    await s.callback("wire", {}, b"ok")
    await s.sync("wire")
    (pending,) = s.pending()
    s.tick()
    await s.work["reply:wire"]
    mid, key = pending["id"], pending["thread"]
    await s.process(mid)
    assert not s.pending() and wire.download_voice.await_count == 1 and not wire.calls
    assert asr.transcribe.await_args.args[0].startswith(b"RIFF") and asr.close.await_count == 1
    view = s.thread(key)
    assert view.media.can_send_voice and view.media.voice_speed == 1.25
    (message,) = view.messages
    assert message.voice and message.text == "听得到吗？" and message.duration_ms == source.duration_ms
    assert s.secrets.read(s.message(mid)["context"]) == {"token": "reply-secret"}
    assert "sensitive" not in view.model_dump_json()
    with monkeypatch.context() as patch:
        patch.setattr(s, "decide", AsyncMock(side_effect=RuntimeError("unavailable")))
        with pytest.raises(RuntimeError, match="unavailable"):
            await s.draft(key, mid)
    assert s.message(mid)["state"] == "manual"
    s = SocialService(runtime)
    wire.result = "timeout"
    request = Send(request_id="one", voice=True, reply_to=mid, text="听得到。")
    await asyncio.gather(s.send(key, request), s.send(key, request))
    assert len(wire.calls) == 1 and runtime.voices.private_speech.await_count == 1
    packet = wire.calls[0]
    assert packet.context == {"token": "reply-secret"} and packet.voice.codec == "silk"
    assert for_transcription(packet.voice.content)[1] == packet.voice.duration_ms
    out = s.thread(key).messages[-1]
    assert out.state == "uncertain" and out.voice and out.duration_ms > 0
    saved = s.secrets.read(s.message(out.id)["context"])
    assert "content" not in saved["voice"] and not Outbound.model_validate(saved).voice.content
    s = SocialService(runtime)
    await s.send(key, request)
    with pytest.raises(ValueError, match="编号"):
        await s.send(key, request.model_copy(update={"voice": False}))
    assert len(wire.calls) == 1
    wire.readback = AsyncMock(return_value={"state": "verified", "receipt": "stamp"})
    await s.recheck(out.id)
    assert s.thread(key).messages[-1].state == "verified" and len(wire.calls) == 1


async def test_retry_after_automatic_generation_failure_preserves_source_guards(voices):
    runtime, s, wire = voices
    set_access(s, mode="draft", capabilities=CAPS)
    runtime.operations.configure({"enabled": True}, account_id=s.scope()[0], character=runtime.character)
    s.decide = AsyncMock(side_effect=RuntimeError("unavailable"))
    key, mid = receive(s, audio())
    await s.process(mid)
    assert s.message(mid)["state"] == "manual" and not s.pending() and not wire.calls
    t, a = s.conversation(key)
    assert s.source(t, a, mid)["text"]
    s.mark(mid, "blocked")
    with pytest.raises(ValueError, match="原消息"):
        s.source(t, a, mid)


async def test_scope_and_revocation_stop_media_before_observation_or_sending(voices):
    runtime, s, wire = voices
    set_access(s)
    key, mid = receive(s, audio())
    assert not s.thread(key).media.can_send_voice and not s.message(mid)["context"]
    assert s.message(mid)["state"] == "blocked" and not s.pending()
    with pytest.raises(ValueError, match="未授权"):
        await s.send(key, Send(request_id="a", text="拒绝", voice=True))
    assert not runtime.voices.private_speech.called
    set_access(s, capabilities=[c for c in CAPS if c != "unmentioned"])
    _, mid = receive(s, audio("group", scope="group", peer="room"))
    assert s.message(mid)["state"] == "blocked" and not wire.download_voice.called

    async def revoked(*args):
        set_access(s)
        return VoiceInput(transcript="撤回中")

    wire.download_voice.side_effect = revoked
    _, mid = receive(s, audio("mentioned", scope="group", peer="room", mentioned=True))
    await s.process(mid)
    assert wire.download_voice.await_count == 1
    assert not s.message(mid)["text"] and not s.message(mid)["context"]
    assert s.message(mid)["state"] == "blocked"
    set_access(s, capabilities=CAPS)
    key, mid = receive(s, direct("source"))

    async def changed(*args):
        s.mark(mid, "command")
        return sample()

    runtime.voices.private_speech.side_effect = changed
    with pytest.raises(ValueError, match="原消息已变化"):
        await s.send(key, Send(request_id="race", text="晚安", voice=True, reply_to=mid))
    assert not wire.calls

    async def disabled(*args):
        set_access(s)
        return sample()

    runtime.voices.private_speech.side_effect = disabled
    with pytest.raises(ValueError, match="授权"):
        await s.send(key, Send(request_id="revoke", text="晚安", voice=True))
    assert not wire.calls


@pytest.mark.parametrize("fail", [True, False])
async def test_automatic_follows_agenda_and_retains_failed_voice_draft(voices, monkeypatch, fail):
    runtime, s, wire = voices
    set_access(s, mode="auto", capabilities=CAPS)
    runtime.operations.configure({"enabled": True}, account_id=s.scope()[0], character=runtime.character)
    monkeypatch.setattr(runtime.operations, "permits", lambda capability: False)
    s.decide = AsyncMock(return_value=Decision(action="reply", text="周六下午可以！"))
    if fail:
        runtime.voices.private_speech.side_effect = RuntimeError("secret")
    key, mid = receive(s, audio())
    s.tick()
    await s.work["reply:wire"]
    assert not s.decide.called and s.message(mid)["state"] == "received"
    monkeypatch.setattr(runtime.operations, "permits", lambda capability: True)
    s.tick()
    await s.work["reply:wire"]
    assert wire.download_voice.await_count == 1
    assert s.decide.await_args.args[0]["voice_transcript"] is True
    reply = s.thread(key).messages[-1]
    assert reply.voice
    if fail:
        assert not wire.calls and reply.state == "draft" and "未提交" in reply.reason
        assert "secret" not in reply.reason
    else:
        assert reply.state == "verified" and len(wire.calls) == 1 and wire.calls[0].voice


def test_voice_contract_rejects_ambiguous_and_unsafe_inputs():
    for extra in ({"quote": True}, {"mention": "x"}, {"meme_id": "x"}):
        with pytest.raises(ValueError):
            Send(text="嗨", voice=True, request_id="voice", **extra)
    for data in (b"file:/hidden", b"\x02#!SILK_V3\x99", b"\x02#!SILK_V3\x01\x00A" + b"\x01\x00A" * 3000):
        with pytest.raises(ValueError):
            for_transcription(data)
    for fields in ({"transcript": "  "}, {"content": b"sample", "transcript": "同时传了两个"}):
        with pytest.raises(ValueError):
            VoiceInput(**fields)


async def test_group_uses_authenticated_transcription_only_after_grant(voices, monkeypatch):
    runtime, s, wire = voices
    requests = []
    monkeypatch.setitem(runtime.settings.data["omni"], "base_url", "https://gateway.example/llm/v1")
    monkeypatch.setattr(runtime.settings, "provider_key", lambda _: "example-key")

    def handler(req):
        if req.url.path.endswith("/lifecycle"):
            return httpx.Response(200, json={"enabled": False})
        assert str(req.url) == "https://gateway.example/v1/audio/transcriptions"
        assert req.headers["authorization"] == "Bearer example-key"
        assert b"message.wav" in req.content and b"audio/wav" in req.content and b"RIFF" in req.content
        assert b"sensitive" not in req.content
        requests.append(req.url.path)
        return httpx.Response(200, json={"segments": [{"text": "几点开始？", "start": 0, "end": 1}]})

    monkeypatch.setattr(
        "tuber_studio.infra.inference.omni_asr.inference_transport", lambda _: httpx.MockTransport(handler)
    )
    wire.download_voice.return_value = VoiceInput(content=sample())
    room = dict(scope="group", peer="room", mentioned=True)
    _, stale = receive(s, audio("historical", at=1, **room))
    await s.process(stale)
    assert not wire.download_voice.called and not s.message(stale)["context"]
    key, mid = receive(s, audio("new", **room))
    await s.process(mid)
    assert requests == ["/v1/audio/transcriptions"]
    assert s.message(mid)["text"] == "几点开始？"
    await s.send(key, Send(request_id="respond", reply_to=mid, voice=True, text="周五下午。"))
    assert wire.calls[0].peer == "room" and wire.calls[0].voice

    # A malformed or unsupported source cannot be forwarded as an instruction to the model.
    wire.download_voice.return_value = VoiceInput(content=b"file:///not-a-recording")
    _, broken = receive(s, audio("broken", **room))
    await s.process(broken)
    assert s.message(broken)["state"] == "blocked" and not s.message(broken)["context"]
    assert not s.message(broken)["text"] and len(requests) == 1 and len(wire.calls) == 1


def test_reject_the_whole_recording_over_one_minute():
    with pytest.raises(ValueError, match="超长"):
        for_transcription(_wav(b"\x01\x00" * (24_000 * 61)))


async def test_window_blocks_unbound_transcription_but_allows_verified_direct_owner(voices, monkeypatch):
    runtime, s, wire = voices
    runtime.operations.configure({"enabled": True}, account_id=s.scope()[0], character=runtime.character)
    monkeypatch.setattr(runtime.operations, "permits", lambda capability: True)
    monkeypatch.setattr(runtime.operations, "autonomous_window_open", lambda **kwargs: False)
    set_access(s, mode="auto", capabilities=CAPS)
    s.decide = AsyncMock(return_value=Decision(action="reply", text="周六下午可以！"))
    key, mid = receive(s, audio())
    s.tick()
    assert "reply:wire" not in s.work and not wire.download_voice.called
    assert s.message(mid)["state"] == "received"
    receive(s, direct("proof", s.challenge(key).code))
    assert s.connected("wire")["owner"] == "visitor"
    receive(s, audio("owner-message"))
    for _ in range(4):
        s.tick()
        if "reply:wire" not in s.work:
            break
        await s.work["reply:wire"]
        if wire.calls:
            break
    assert wire.download_voice.await_count == 1
    assert len(wire.calls) == 1 and wire.calls[0].voice
