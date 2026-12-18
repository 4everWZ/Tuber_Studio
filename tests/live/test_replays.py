"""Exercise Studio's public output timeline and real dual-track clips against isolated data."""

import asyncio
import datetime as dt
import shutil
import time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from tests.support.operations_helpers import ControlledPlatform
from tests.support.replay_media import streamed
from tuber_studio.agent.agenda.models import AgendaPolicy, AgendaUpdate
from tuber_studio.app import create_app
from tuber_studio.core.models import Event
from tuber_studio.core.plugins import PluginMeta
from tuber_studio.infra.media.replay_codec import ReplayCodec
from tuber_studio.live.replay.models import ClipCreate, ReplayPolicy, ReplayUpdate
from tuber_studio.live.replay.service import ReplayService

PREFIX = "/api/v1/live/replays"
media = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="requires ffmpeg")


async def start(runtime, days=5):
    await runtime.live.control("start")
    archive = runtime.replays
    archive.configure(
        ReplayUpdate(
            revision=archive.status().revision, policy=ReplayPolicy(enabled=True, retention_days=days)
        )
    )
    ticket = archive.begin(runtime.live.session_id)
    return archive, ticket.recording_id


async def ingest(archive, key, data, seq=0, start=0):
    async def stream():
        yield data

    archive.active["started_at"] = time.time() - (start + 2000) / 1000
    return await archive.ingest(key, seq, start, 2000, stream(), len(data))


@media
async def test_repeated_question_across_segments_and_recut_when_original_expires(runtime, tmp_path):
    archive, key = await start(runtime)
    source = streamed(tmp_path / "input.webm").read_bytes()
    first = await ingest(archive, key, source)
    second = await ingest(archive, key, source, 1, 2000)
    assert first.state == second.state == "ready"
    for at, kind, text in [
        (480, "barrage", "尾巴怎么这么大"),
        (1200, "emotion", "gentle"),
        (1310, "speech", "这个问题刚才问过了"),
        (2450, "barrage", "尾巴怎么这么大啊"),
        (2640, "emotion", "angry"),
        (2770, "speech", "怎么又是这道题！"),
    ]:
        archive.note(kind, text, at_ms=at, emotion=text if kind == "emotion" else "")
    status = await archive.finish(key)
    recording = status.recordings[0]
    assert recording.expires_at == pytest.approx(time.time() + 5 * 86400, abs=2, rel=0)
    (candidate,) = recording.candidates
    assert "gentle → angry" in candidate.reason
    status = await archive.save_clip(
        ClipCreate(recording_id=key, candidate_id=candidate.id, title="再问一次", start_ms=200, end_ms=3600)
    )
    (clip,) = status.clips
    assert clip.events[0].at_ms == 280
    assert [e.emotion for e in clip.events if e.kind == "emotion"] == ["gentle", "angry"]
    assert status.recordings[0].candidates[0].state == "saved"
    for seg in (first, second):
        archive.space.expire_at(seg.asset_id, time.time() - 1)
    archive.maintain()
    assert all(s.state == "missing" for s in archive.status().recordings[0].segments)
    archive.space.reference(clip.asset_id, "clip:recut:" + clip.id)
    recovered = ReplayService(runtime)
    saved = next(a for a in recovered.status().space.assets if a.id == clip.asset_id)
    assert saved.protected and not saved.references
    assert recovered.status().clips[0].events == clip.events
    assert (await ReplayCodec().probe(recovered.media(clip.asset_id))).duration_ms == clip.duration_ms
    cut = await recovered.save_clip(ClipCreate(recording_id=clip.id, title="再剪", start_ms=80, end_ms=3200))
    assert cut.clips[0].events[0].at_ms == 200
    assert cut.clips[0].events[0].source_at_ms == 480
    assert cut.space.protected_bytes >= recovered.media(clip.asset_id).stat().st_size
    assert not cut.space.reserved_bytes


@media
async def test_failed_extraction_protects_source_until_owner_discards(runtime, tmp_path, monkeypatch):
    archive, key = await start(runtime)
    segment = await ingest(archive, key, streamed(tmp_path / "source.webm").read_bytes())
    await archive.finish(key)

    async def failed(*args):
        raise RuntimeError("test")

    registry = runtime.plugins.get_registry("replay_media")
    monkeypatch.setattr(registry.enabled_plugins()[0], "extract", failed)
    with pytest.raises(ValueError, match="音画处理失败"):
        await archive.save_clip(ClipCreate(recording_id=key, title="复核", start_ms=100, end_ms=1600))
    archive.space.expire_at(segment.asset_id, time.time() - 1)
    archive.maintain()
    assert archive.media(segment.asset_id).exists()
    assert registry.list_health()[0].status == "degraded"
    (candidate,) = archive.status().recordings[0].candidates
    assert candidate.state == "failed"
    archive.discard(SimpleNamespace(recording_id=key, candidate_id=candidate.id))
    archive.maintain()
    assert not archive.status().recordings[0].segments[0].url


async def test_real_player_ack_only_public_and_recovery(runtime, monkeypatch):
    live = runtime.live
    messages = []

    async def send(msg):
        messages.append(msg)

    owner = await live.attach_overlay(SimpleNamespace(send_json=send))
    archive, key = await start(runtime)

    async def fake_llm(*args, **kwargs):
        return {
            "spoken_text": "回答一次就够了。",
            "emotion": "cheerful",
            "animation_id": "talk",
            "reply_to": ["public-1"],
        }

    monkeypatch.setattr(runtime.llm, "generate_json", fake_llm)
    await live.submit(
        Event(
            platform="bilibili",
            event_id="public-1",
            room_id=live.session_id,
            platform_user_id="viewer_99",
            display_name="听众",
            text="尾巴为什么这么大？",
        )
    )
    async with asyncio.timeout(4):
        while not any(m["type"] == "play" for m in messages):
            await asyncio.sleep(0.01)
    play = next(m for m in messages if m["type"] == "play")
    ack = {"job_id": play["job_id"], "playback_token": play["playback_token"]}
    assert not await live.acknowledge(owner, ack | {"type": "ended"})
    assert await live.acknowledge(owner, ack | {"type": "started"})
    assert [e.kind for e in archive.status().recordings[0].events] == ["barrage", "emotion"]
    assert await live.acknowledge(owner, ack | {"type": "ended"})
    archive.barrage(Event(platform="voice_bridge", text="私人内容"), "私人内容")
    archive.barrage(Event(platform="operator_handoff", text="导播"), "导播")
    await live.detach_overlay(owner)
    archive.release_hold()
    reopened = ReplayService(runtime)
    status = reopened.status()
    assert status.recordings[0].id == key and status.recordings[0].state == "interrupted"
    events = status.recordings[0].events
    assert [e.kind for e in events] == ["barrage", "emotion", "speech", "gap"]
    assert events[2].at_ms == events[1].at_ms and events[2].text == "回答一次就够了。"
    assert not status.space.reserved_bytes


async def test_bad_media_and_private_intervals_never_exposed(runtime):
    archive, key = await start(runtime)
    archive.private_intervals = [(10, 1200)]
    failed = await ingest(archive, key, b"private")
    assert failed.state == "isolated" and not failed.url
    with pytest.raises(ValueError, match="音画处理失败"):
        await ingest(archive, key, b"broken", 1, 2000)
    assert not archive.status().space.reserved_bytes
    result = await archive.finish(key)
    assert result.recordings[0].state == "interrupted" and runtime.live.state == "live"
    with pytest.raises(ValueError, match="缺失"):
        await archive.save_clip(ClipCreate(recording_id=key, start_ms=0, end_ms=2000, title="缺段"))


@media
async def test_admin_api_stream_playback_and_explicit_cleanup(settings, tmp_path):
    settings.admin_token = "archive-test-token"
    app = create_app(settings, adapter=ControlledPlatform())
    rt = app.state.runtime
    transport = httpx.ASGITransport(app=app, client=("192.0.2.1", 1234))
    async with httpx.AsyncClient(transport=transport, base_url="http://studio.example.org") as api:
        assert (await api.get(PREFIX)).status_code == 401
        api.headers["Authorization"] = "Bearer " + settings.admin_token
        response = await api.get(PREFIX)
        assert response.status_code == 200, response.text
        original = response.json()
        assert original["space"]["quota_bytes"] == 50 * 1024**3
        assert original["policy"]["retention_days"] == 5
        await rt.live.control("start")
        update = {
            "revision": original["revision"],
            "policy": {"enabled": True, "quota_gib": 12, "retention_days": 7},
        }
        latest = await api.put(PREFIX + "/policy", json=update)
        assert latest.status_code == 200, latest.text
        assert latest.json()["space"]["quota_bytes"] == 12 * 1024**3
        assert (await api.put(PREFIX + "/policy", json=update)).status_code == 409
        opened = await api.post(PREFIX + "/capture", json={"session_id": rt.live.session_id})
        key = opened.json()["recording_id"]
        rt.replays.active["started_at"] -= 2
        params = dict(recording_id=key, sequence=0, start_ms=0, duration_ms=2000)
        source = streamed(tmp_path / "input.webm").read_bytes()
        uploaded = await api.post(PREFIX + "/segments", params=params, content=source)
        assert uploaded.status_code == 200, uploaded.text
        assert (await api.post(PREFIX + "/segments", params=params, content=source)).json() == uploaded.json()
        assert (await api.post(PREFIX + "/finish", json={"recording_id": key})).status_code == 200
        response = await api.post(
            PREFIX + "/clips", json={"recording_id": key, "title": "保存", "start_ms": 100, "end_ms": 1600}
        )
        item = response.json()["clips"][0]
        assert (await api.get(item["url"], headers={"Range": "bytes=0-31"})).status_code == 206
        asset = item["asset_id"]
        rev = response.json()["space"]["revision"]
        unprotected = await api.post(
            PREFIX + "/protect", json={"revision": rev, "asset_id": asset, "protected": False}
        )
        body = {"asset_ids": [asset], "revision": rev, "confirm": True}
        assert (await api.post(PREFIX + "/cleanup", json=body)).status_code == 409
        body["revision"] = unprotected.json()["space"]["revision"]
        assert (await api.post(PREFIX + "/cleanup", json=body | {"confirm": False})).is_error
        api.headers.pop("Authorization")
        assert (await api.post(PREFIX + "/cleanup", json=body)).status_code == 401
        assert (await api.get(item["url"])).status_code == 401
        api.headers["Authorization"] = "Bearer " + settings.admin_token
        cleared = await api.post(PREFIX + "/cleanup", json=body)
        assert cleared.json()["freed_bytes"] > 0
        assert (await api.get(PREFIX)).json()["clips"] == []


@media
async def test_three_disjoint_reactions_keep_original_time_and_skip_gaps(runtime, tmp_path):
    archive, key = await start(runtime)
    source = streamed(tmp_path / "scene.webm").read_bytes()
    ranges = []
    for seq, mood in enumerate(("gentle", "surprise", "angry")):
        offset = seq * 30000
        await ingest(archive, key, source, seq, offset)
        archive.note("barrage", "尾巴怎么这么大", at_ms=offset + 200)
        archive.note("emotion", mood, emotion=mood, at_ms=offset + 700)
        archive.note("speech", str(seq), at_ms=offset + 800)
        ranges.append(dict(start_ms=offset + 100, end_ms=offset + 1800))
    archive.note("emotion", "旁支", emotion="旁支", at_ms=20000)
    status = await archive.finish(key)
    (candidate,) = status.recordings[0].candidates
    assert len(candidate.ranges) == 3 and candidate.state == "gap"
    assert "gentle → surprise → angry" in candidate.reason
    params = dict(recording_id=key, candidate_id=candidate.id, title="又问尾巴", start_ms=100, end_ms=61800)
    with pytest.raises(ValueError, match="断流"):
        await archive.save_clip(ClipCreate(**params))
    with pytest.raises(ValueError, match="重叠"):
        ClipCreate(**params, ranges=[ranges[0], *ranges])
    with pytest.raises(ValueError, match="首尾"):
        ClipCreate(**params, ranges=ranges[1:])
    status = await archive.save_clip(ClipCreate(**params, ranges=ranges))
    (clip,) = status.clips
    assert abs(clip.duration_ms - 5100) < 200
    assert [r.model_dump() for r in clip.ranges] == ranges
    assert [e.at_ms for e in clip.events if e.kind == "barrage"] == [100, 1800, 3500]
    assert [e.at_ms for e in clip.events if e.kind == "emotion"] == [600, 2300, 4000]
    assert [e.text for e in clip.events if e.kind == "speech"] == ["0", "1", "2"]
    assert [e.emotion for e in clip.events if e.kind == "emotion"] == ["gentle", "surprise", "angry"]


@media
async def test_shared_agenda_extracts_only_after_live_stops(runtime, tmp_path):
    agenda = runtime.agenda
    await agenda.close()
    archive, key = await start(runtime)
    await ingest(archive, key, streamed(tmp_path / "show.webm").read_bytes(), 0, 12)
    for t in (110, 1300):
        archive.note("barrage", "尾巴怎么这么大", at_ms=t)
    status = await archive.finish(key)
    assert status.recordings[0].candidates[0].state == "pending"
    now = dt.datetime(2026, 12, 18, 12, tzinfo=ZoneInfo("Asia/Taipei")).timestamp()
    policy = AgendaPolicy(enabled=True, modes={"highlights": "auto"})
    await agenda.apply(AgendaUpdate(revision=agenda.status(now=now).revision, policy=policy), now=now)
    worker = agenda.registry.get("highlights")
    assert not worker.task
    await runtime.live.control("stop")
    await agenda.tick(now=now + 5)
    assert worker.task
    await worker.task
    assert archive.status().recordings[0].candidates[0].state == "saved"
    assert archive.status().space.protected_bytes > 0


@media
async def test_stop_trims_inflight_tail_and_refuses_media_from_next_session(runtime, tmp_path):
    archive, key = await start(runtime)
    data = streamed(tmp_path / "last.webm").read_bytes()

    async def stream():
        yield data

    archive.active["started_at"] -= 1.3
    await runtime.live.control("stop")
    segment = await archive.ingest(key, 0, 0, 2000, stream(), len(data))
    assert 1200 <= segment.end_ms < 1600
    assert (
        abs((await ReplayCodec().probe(archive.media(segment.asset_id))).duration_ms - segment.end_ms) < 100
    )
    with pytest.raises(ValueError, match="下播"):
        await archive.ingest(key, 1, 2000, 2000, stream(), len(data))
    await runtime.live.control("start")
    with pytest.raises(ValueError, match="场次已切换"):
        await archive.ingest(key, 1, 2000, 2000, stream(), len(data))
    await archive.finish(key)


@media
async def test_cancelled_private_speech_does_not_hide_next_public_segment(runtime, tmp_path):
    archive, key = await start(runtime)
    archive.private_since = 0
    await runtime.live.cancel_current()
    assert archive.private_since is None and archive.private_intervals
    assert (await ingest(archive, key, b"private")).state == "isolated"
    assert (
        await ingest(archive, key, streamed(tmp_path / "out.webm").read_bytes(), 1, 2000)
    ).state == "ready"
    result = await archive.finish(key)
    assert [bool(s.url) for s in result.recordings[0].segments] == [False, True]


async def test_bad_selector_does_not_mutate_live_facts_or_block_other_candidates(runtime):
    archive, key = await start(runtime)
    registry = runtime.plugins.get_registry("highlight_selector")

    class Invalid:
        meta = PluginMeta(domain="highlight_selector", id="bad_ranges", name="bad")

        def propose(self, events, end):
            events[0]["text"] = "覆盖"
            return [
                dict(
                    title="坏候选",
                    reason="",
                    start_ms=0,
                    end_ms=3000,
                    ranges=[dict(start_ms=0, end_ms=3000)] * 2,
                )
            ]

    class Good:
        meta = PluginMeta(domain="highlight_selector", id="after_bad", name="ok")

        def propose(self, events, end):
            return [dict(title=events[0]["text"], reason="来源", start_ms=0, end_ms=3000)]

    registry.register(Invalid())
    registry.register(Good())
    archive.note("barrage", "现场原文", at_ms=50)
    status = await archive.finish(key)
    assert [c.title for c in status.recordings[0].candidates] == ["现场原文"]
    assert status.recordings[0].candidates[0].state == "gap"
    health = {item.plugin_id: item.status for item in registry.list_health()}
    assert health["bad_ranges"] == "degraded" and health["after_bad"] != "degraded"
    assert runtime.live.state == "live" and not status.space.reserved_bytes


def test_speech_subtitle_ends_on_selected_clock_without_crossing_a_cut():
    import json

    from tuber_studio.live.replay.archive import cut_events

    parts = [({"id": "a"}, 100, 1600), ({"id": "b"}, 1600, 3000), ({"id": "d"}, 5400, 7100)]
    timeline = json.loads(
        cut_events(
            parts,
            [
                {"kind": "speech", "at_ms": 1250, "end_ms": 1841},
                {"kind": "speech", "at_ms": 2466, "end_ms": 3650},
                {"kind": "speech", "at_ms": 5884, "end_ms": 6910},
            ],
        )
    )
    assert [(e["at_ms"], e["end_ms"]) for e in timeline] == [(1150, 1741), (2366, 2900), (3384, 4410)]
