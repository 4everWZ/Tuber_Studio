"""Real model-action-to-SFX replay; media fixture is original synthetic PCM, not a voice reference."""
from __future__ import annotations

import asyncio
import json
import tempfile
import wave
from pathlib import Path

import pytest

from tuber_studio.core.models import Event
from tuber_studio.live.media import approved_reaction_assets


class Overlay:
    def __init__(self):
        self.messages = []

    async def send_json(self, message):
        self.messages.append(message)


async def wait_for(predicate):
    async with asyncio.timeout(10):
        while not (value := predicate()):
            await asyncio.sleep(0.01)
        return value


@pytest.mark.parametrize("emotion,animation,revoke", [("excited", "gift", False), ("shy", "idle", False), ("idle", "idle", True)])
async def test_contextual_silent_media_reaction_is_source_bound(runtime, store, monkeypatch, emotion, animation, revoke):
    assert approved_reaction_assets(runtime.settings, runtime.character) == []
    baseline_assets = runtime.settings.assets
    char = runtime.character
    settings = runtime.settings
    allowed = True
    with tempfile.TemporaryDirectory(dir=settings.root / "assets") as folder:
        path = Path(folder) / "role-reaction.wav"
        with wave.open(str(path), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16000)
            wav.writeframes(b"\x00\x01\x00\xff" * 1000)
        relative = path.relative_to(settings.root).as_posix()
        data = path.read_bytes()

        def assets(character=None):
            original = baseline_assets(character)
            if (character or {}).get("id") == char["id"]:
                return original + [{"id": "fixture-reaction", "path": relative, "text": "测试非语言反应",
                                    "live_reaction": allowed, "reaction_description": "表达轻松愉悦的短反应"}]
            return original

        monkeypatch.setattr(settings, "assets", assets)
        seen = []

        async def model(messages, schema, **kwargs):
            text = json.dumps(messages, ensure_ascii=False)
            assert "fixture-reaction" in text and "表达轻松愉悦的短反应" in text
            assert "本轮真互动" in text
            seen.append(schema)
            return {"skip": True, "reason": "用一个自然短反应代替台词",
                    "plugin_intent": {"plugin_id": "ambient_chat", "action": "play_reaction",
                                      "params": {"asset_id": "fixture-reaction", "emotion": emotion, "animation_id": animation}}}

        original_prerecorded = runtime.voices.prerecorded

        async def prerecorded(relative, label):
            nonlocal allowed
            result = await original_prerecorded(relative, label)
            if revoke:
                allowed = False  # Revoke after actual bytes are prepared, before playback.
            return result

        monkeypatch.setattr(runtime.voices, "prerecorded", prerecorded)
        monkeypatch.setattr(runtime.llm, "generate_live_json", model, raising=False)
        await runtime.control("start")
        with pytest.raises(ValueError, match="内部直播动作"):
            await runtime.live.submit(Event(type="sfx", platform="live_reaction", metadata={"asset_id": "fixture-reaction"}))
        overlay = Overlay()
        owner = await runtime.live.attach_overlay(overlay)
        source = Event(event_id="fixture-viewer", platform="mock", room_id="room", platform_user_id="viewer", text="本轮真互动，今天挺开心")
        result = await runtime.live.submit(source)
        assert result["status"] == "queued"
        await wait_for(lambda: store.job(result["job_id"])["status"] == "skipped")
        assert len(seen) == 1
        job = await wait_for(lambda: store.one("SELECT j.id, j.status, e.payload FROM jobs j JOIN events e ON j.event_id=e.id "
                                              "WHERE json_extract(e.payload,'$.platform')='live_reaction'"))
        metadata = json.loads(job["payload"])["metadata"]
        assert metadata["reaction_source"] == {"platform": source.platform, "room_id": source.room_id, "event_id": source.event_id}
        assert metadata["_live_source_proof"]["plugin_id"] == "ambient_chat"
        assert (await runtime.live.submit(source))["status"] == "duplicate"
        assert store.one("SELECT COUNT(*) AS n FROM events WHERE json_extract(payload,'$.platform')='live_reaction'")["n"] == 1
        if revoke:
            await wait_for(lambda: store.job(job["id"])["status"] in {"cancelled", "failed"})
            assert not any(m.get("type") == "play" and m.get("job_id") == job["id"] for m in overlay.messages)
        else:
            play = await wait_for(lambda: next((m for m in overlay.messages if m.get("type") == "play" and m.get("job_id") == job["id"]), None))
            assert play["emotion"] == emotion and play["animation_id"] == animation
            assert (settings.audio / Path(play["audio_ref"]).name).read_bytes() == data
            ack = {"job_id": job["id"], "playback_token": play["playback_token"]}
            assert await runtime.live.acknowledge(owner, ack | {"type": "started"})
            assert await runtime.live.acknowledge(owner, ack | {"type": "ended"})
            assert store.job(job["id"])["status"] == "completed"
        assert runtime.live._completed_spoken_turns == 0
        assert not runtime.live._has_session_history()
        assert not runtime.live.recall_session_history("测试非语言反应")["turns"]
        if not revoke:
            before = runtime.live.session_id
            runtime.live.new_session(recover=True)
            assert runtime.live.session_id == before
            assert not runtime.live._has_session_history()
            assert not runtime.live.cognitive_brain.has_pending_observations
