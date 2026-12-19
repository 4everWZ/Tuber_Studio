"""One Studio business day across the real agenda, publication, replay and task services.

The app lifespan owns the writer lock. The external channel, planner,
TTS and video renderer are isolated doubles. Replay media uses real local codecs.
"""

import asyncio
import shutil
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest

from tests.support.fake_comment_assignment import Channel, bind_studio, order
from tests.support.replay_media import streamed
from tuber_studio.agent.agenda.models import AgendaPolicy, AgendaUpdate, AgendaWindow
from tuber_studio.agent.skills.remotion_assets import _build_dry_run_wav_bytes
from tuber_studio.app import create_app
from tuber_studio.core.store import dump
from tuber_studio.live.replay.models import ReplayPolicy, ReplayUpdate

VIDEO = "BV1000000001"
PRIVATE_GOAL = "整理私有日程，不对外发布"
ZONE = ZoneInfo("Asia/Taipei")


class BusinessDay:
    """Move wall time between stages while keeping real monotonic timeouts."""

    def __init__(self, monkeypatch):
        self.advance("09:00")
        monkeypatch.setattr(time, "time", lambda: self.offset + time.monotonic())

    def advance(self, clock, *, tomorrow=False):
        day = "2026-12-19" if tomorrow else "2026-12-18"
        moment = datetime.fromisoformat(day + "T" + clock).replace(tzinfo=ZONE)
        self.offset = moment.timestamp() - time.monotonic()
        return moment.timestamp()


@asynccontextmanager
async def studio(settings, channel, monkeypatch, *, reopen=False):
    app = create_app(settings, adapter=channel)
    state = app.state
    # Keep startup, shutdown and the single-writer lock real. Drive the agenda
    # explicitly and prevent background device, network and discovery work.
    async def offline():
        pass

    runtime = state.runtime
    monkeypatch.setattr(runtime.agenda, "start", lambda *_: None)
    monkeypatch.setattr(runtime, "schedule_connection_probe", lambda: None)
    monkeypatch.setattr(runtime.live, "start_worker", lambda: None)
    monkeypatch.setattr(runtime.heartbeat, "start", lambda **_: None)
    monkeypatch.setattr(runtime.meme_harvester, "start", lambda: None)
    monkeypatch.setattr(runtime.social, "start", lambda: None)
    monkeypatch.setattr(state.bilibili_account, "open", offline)
    async with app.router.lifespan_context(app):
        if reopen:
            # Reattach the fake credentials without editing or re-seeding the saved role.
            state.bilibili_account.credentials = {"sessdata": "test", "csrf": "test"}
            monkeypatch.setattr(state.bilibili_account, "display_account_id", lambda: channel.account)
            monkeypatch.setattr(state.bilibili_account, "account_id", channel.self_uid)
        else:
            bind_studio(state, channel, monkeypatch)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://127.0.0.1",
            headers={"Authorization": "Bearer " + settings.admin_token},
        ) as client:
            yield state, client


def plan(_messages, _schema, packet):
    (source,) = packet["public_candidates"]
    assert source["scope"] == "public" and source["bvid"] == VIDEO
    assert PRIVATE_GOAL not in dump(packet)
    return {
        "title": source["title"], "summary": source["summary"], "tags": ["实验"],
        "include_avatar": False, "bgm_enabled": False,
        "sources": [{"source_id": VIDEO, "kind": "watched_video", "bvid": VIDEO}],
        "scenes": [{"scene_id": "intro", "template": "TitleCard", "heading": "浮力实验",
                    "lines": [{"text": "加盐之后，鸡蛋浮起来了。"}]}],
    }


async def high_point(runtime, tmp_path, day):
    archive = runtime.replays
    archive.configure(ReplayUpdate(revision=archive.status().revision, policy=ReplayPolicy(enabled=True)))
    key = archive.begin(runtime.live.session_id).recording_id
    payload = streamed(tmp_path / "broadcast.webm").read_bytes()

    async def data():
        yield payload

    day.advance("19:03")
    segment = await archive.ingest(key, 0, 0, 2000, data(), len(payload))
    assert segment.state == "ready"
    archive.note("barrage", "鸡蛋怎么浮起来了？", at_ms=400)
    archive.note("emotion", "gentle", at_ms=610, emotion="gentle")
    archive.note("barrage", "鸡蛋怎么浮起来了？", at_ms=1400)
    ended = await archive.finish(key)
    assert ended.recordings[0].candidates[0].state == "pending"
    highlights = runtime.agenda.registry.get("highlights")
    assert not highlights.task
    await runtime.agenda.tick(now=day.advance("20:01"))
    assert runtime.live.state == "stopped"
    assert highlights.task and (await highlights.task).ok
    result = archive.status()
    (clip,) = result.clips
    assert result.recordings[0].candidates[0].state == "saved"
    assert clip.events[0].source_at_ms == 400
    assert result.space.protected_bytes >= archive.media(clip.asset_id).stat().st_size > 0
    archive.space.expire_at(segment.asset_id, time.time() - 1)
    archive.maintain()
    assert archive.status().recordings[0].segments[0].state == "missing"
    return clip


async def assert_limited_weixin(client):
    root = "/api/v1/operations/social"
    state = (await client.get(root)).raise_for_status().json()
    key = "weixin_ilink"
    profile, = [row["profile"] for row in state["channels"] if row["profile"]["id"] == key]
    assert "direct" in profile["capabilities"] and "group" not in profile["capabilities"]
    requested = {"channels": {key: {"capabilities": ["group"], "mode": "auto"}}}
    denied = await client.put(root + "/policy", json={"revision": state["revision"], "policy": requested})
    assert denied.status_code == 409
    opened = await client.post(root + f"/channels/{key}/open", json={"scope": "group", "peer": "test-room"})
    assert opened.status_code == 409
    reread = (await client.get(root)).raise_for_status().json()
    assert reread["policy"] == state["policy"] and reread["conversations"] == state["conversations"]


@pytest.mark.parametrize("live", [
    pytest.param(True, marks=pytest.mark.skipif(
        not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="local replay codecs required"
    ), id="live-and-confirmed"),
    pytest.param(False, id="no-live-and-limited-channel"),
])
async def test_studio_day_and_next_morning(settings, tmp_path, monkeypatch, live):
    day = BusinessDay(monkeypatch)
    settings.data["features"]["live_enabled"] = live
    channel = Channel()
    channel.transport = "http_api" if live else "browser"
    command = order()
    calls = []
    entered = asyncio.Event()

    async def render(cmd, *_args):
        path = Path(cmd[cmd.index("render") + 2])
        calls.append(path)
        if live and len(calls) == 1:
            path.write_bytes(b"incomplete")
            entered.set()
            await asyncio.Event().wait()
        path.write_bytes(b"offline-video")
        return 0, "", ""

    async def anonymous_readback(_target, _receipt):
        return {"status": "public_visible"}

    monkeypatch.setattr(channel, "verify_publication", anonymous_readback)

    async def forbidden_upload(*args, **kwargs):
        pytest.fail("no upload grant")

    async with studio(settings, channel, monkeypatch) as (state, client):
        runtime = state.runtime
        agenda = runtime.agenda
        character = runtime.character["id"]
        assert not state.browsing.operations.policy()["enabled"]
        receipt = (await state.operator_chat.send(command))["tool_receipt"]
        assert receipt["status"] == ("published" if live else "pending_review")
        assert len(channel.sent) == int(live)
        if live:
            assert receipt["accepted"] and receipt["mention_verified"]
            await state.browsing.publication.verify_intent_visibility(receipt["intent_id"])
            receipt = (await state.operator_chat.send(command))["tool_receipt"]
            assert receipt["visibility"] == "public_visible"
        else:
            await assert_limited_weixin(client)
            channel.transport = "http_api"
            with pytest.raises(ValueError):
                await state.browsing.publication.publish(receipt["intent_id"], automatic=True)
        runtime.relationships.record_verified_session(character, "bilibili", "33", account_id=channel.account)
        relation = runtime.relationships.profile(channel.account, character, "bilibili", "33")
        assert relation["verified_sessions"] == 1
        pending = runtime.tasks.create(str(uuid4()), PRIVATE_GOAL, due=time.time() + 2 * 86400)
        assert pending["status"] == "scheduled"

        day.advance("14:00")
        # Recorded viewing evidence, not a model assertion about watching.
        material = {"metadata": {"bvid": VIDEO, "title": "盐水实验", "owner": "实验室"},
                    "parts": [{"segments": [{"text": "加盐后鸡蛋浮起来了"}]}]}
        scope = {"account_id": channel.account, "character_id": character}
        state.browsing.repo.save_content_progress(scope, material, [])
        state.browsing.repo.mark_watch_result(scope, VIDEO, coverage="watched")
        assert state.browsing.repo.content_progress(scope, VIDEO)["fully_read"]
        skill = runtime.remotion_skill
        skill.planner_fn = plan
        skill.tts_fn = lambda line, *_: _build_dry_run_wav_bytes(line)
        skill.subprocess_runner = render
        skill.biliup_runner = forbidden_upload
        skill.ffprobe_runner = lambda _, duration: {
            "has_video": True, "has_audio": True, "duration_seconds": duration,
            "width": 1920, "height": 1080,
        }
        skill.configure_policy({"auto_publish_enabled": False})
        worker = agenda.registry.get("video")
        status = agenda.status()
        policy = AgendaPolicy(
            enabled=True, modes={"video": "auto", "live": "fixed", "highlights": "fixed"},
            windows=[
                AgendaWindow(id="evening", activity="live", start_time="19:00", end_time="20:00"),
                AgendaWindow(id="recap", activity="highlights", start_time="20:00", end_time="20:10"),
            ],
        )
        selection = await agenda.apply(AgendaUpdate(revision=status.revision, policy=policy), now=time.time())
        assert selection.current == "video", selection
        assert (await worker._task).ok
        (planned,) = skill.list_jobs()
        job_id = planned["id"]
        assert planned["status"] == "script_planned"
        await agenda.tick(now=day.advance("15:00"))
        assert (await worker._task).ok
        project = skill.get_job(job_id)
        assert project["status"] == "project_ready" and project["project_hash"]
        await agenda.tick(now=day.advance("16:00"))
        if live:
            await asyncio.wait_for(entered.wait(), timeout=3)
            assert runtime.creative_space.status().reserved_bytes > 0
        else:
            assert (await worker._task).ok

        await agenda.tick(now=day.advance("19:00"))
        clip = None
        if live:
            assert runtime.live.state == "live"
            assert not skill.active_job_ids
            paused = skill.get_job(job_id)
            assert paused["status"] == "project_ready" and not paused["output_path"]
            assert not calls[0].exists()
            assert not runtime.creative_space.status().reserved_bytes
            clip = await high_point(runtime, tmp_path, day)
        else:
            assert runtime.live.state == "stopped"
            assert not runtime.replays.status().recordings
        await agenda.tick(now=day.advance("20:15"))
        assert runtime.live.state == "stopped"
        assert (await worker._task).ok
        assert len(calls) == 1 + int(live)
        endpoint = "/api/v1/operations/videos/" + job_id
        finished = (await client.get(endpoint)).raise_for_status().json()["job"]
        assert finished["status"] == "ready_for_review" and finished["qc_report"]["passed"]
        assert not finished.get("receipt")
        assert skill.get_job(job_id)["project_hash"] == project["project_hash"]
        assert not runtime.creative_space.status().reserved_bytes

    day.advance("08:30", tomorrow=True)
    async with studio(settings, channel, monkeypatch, reopen=True) as (state, client):
        runtime = state.runtime
        assert runtime.character["id"] == character
        assert runtime.agenda.policy() == policy
        if not live:
            await assert_limited_weixin(client)
        assert state.browsing.repo.content_progress(scope, VIDEO)["fully_read"]
        assert runtime.live.state == "stopped"
        assert (await state.operator_chat.send(command))["tool_receipt"] == receipt
        assert len(channel.sent) == int(live)
        assert not state.browsing.operations.policy()["enabled"]
        assert runtime.relationships.profile(channel.account, character, "bilibili", "33") == relation
        assert runtime.relationships.profile("other", character, "bilibili", "33")["verified_sessions"] == 0
        assert runtime.tasks.executable(pending["id"])["status"] == "scheduled"
        assert runtime.tasks.current(pending["id"])["goal"] == PRIVATE_GOAL
        restored = (await client.get(endpoint)).raise_for_status().json()["job"]
        assert restored["status"] == "ready_for_review" and not restored.get("receipt")
        assert runtime.remotion_skill.get_job(job_id)["project_hash"] == project["project_hash"]
        assert len(runtime.remotion_skill.list_jobs()) == 1
        archive = runtime.replays.status()
        assert not archive.space.reserved_bytes
        if clip:
            (saved,) = archive.clips
            assert saved.id == clip.id and saved.events == clip.events
            assert runtime.replays.media(clip.asset_id).exists()
            assert any(a.id == clip.asset_id and a.protected for a in archive.space.assets)
        else:
            assert not archive.clips
