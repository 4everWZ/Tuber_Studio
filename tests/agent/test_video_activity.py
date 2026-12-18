"""Scheduling uses real job transitions with local, deterministic media runners."""

import asyncio
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from tests.support.operations_helpers import ControlledPlatform
from tuber_studio.agent.agenda.models import AgendaPolicy, AgendaUpdate, AgendaWindow
from tuber_studio.agent.skills.remotion_assets import _build_dry_run_wav_bytes
from tuber_studio.agent.skills.remotion_video import RemotionVideoSkill, execute_remotion_tool
from tuber_studio.agent.skills.video_activity import VideoActivityPlugin
from tuber_studio.app import create_app
from tuber_studio.core.activity import ActivityContext
from tuber_studio.core.store import dump


def _script(_messages, _schema, packet):
    (source,) = packet["public_candidates"]
    assert source["scope"] == "public" and packet["public_memories"] == []
    assert source["summary"] == "画面切换时响起一声鼓点"
    return {
        "title": source["title"],
        "summary": "从一个细节讲起",
        "tags": ["剪辑"],
        "include_avatar": False,
        "bgm_enabled": False,
        "sources": [{"source_id": source["bvid"], "kind": "watched_video", "bvid": source["bvid"]}],
        "scenes": [
            {
                "scene_id": "first",
                "template": "TitleCard",
                "heading": "一处细节",
                "lines": [{"text": "这个转场和鼓点正好对上了。"}],
            }
        ],
    }


async def _renderer(cmd, _cwd, _timeout):
    Path(cmd[cmd.index("render") + 2]).write_bytes(b"fixture-video")
    return 0, "", ""


@pytest.fixture
def studio_app(settings):
    return create_app(settings, adapter=ControlledPlatform())


@pytest.fixture
def studio(studio_app, tmp_path, monkeypatch):
    runtime = studio_app.state.runtime
    monkeypatch.setattr(runtime.account, "display_account_id", lambda: "fixture-account")
    runtime.remotion_skill = RemotionVideoSkill(
        runtime,
        runtime.store,
        renders_root=tmp_path / "renders",
        planner_fn=_script,
        tts_fn=lambda line, *_: _build_dry_run_wav_bytes(line),
        subprocess_runner=_renderer,
        ffprobe_runner=lambda _, duration: {
            "has_video": True,
            "has_audio": True,
            "duration_seconds": duration,
            "width": 1920,
            "height": 1080,
        },
    )
    ctx = ActivityContext(
        account_id="fixture-account",
        character_id=runtime.character["id"],
        character_version=runtime.character["version"],
        now=time.time(),
        timezone="Asia/Taipei",
        allowed=True,
        fixed=True,
        occurrence="fixture-shift",
    )

    def watched(bvid, *, account=None, role=None, delta=0, state="complete", text="画面切换时响起一声鼓点"):
        material = {
            "metadata": {"bvid": bvid, "title": "镜头与节奏", "owner": "测评作者"},
            "parts": [{"segments": [{"text": text}]}],
        }
        runtime.store.execute(
            "INSERT INTO browsing_video_progress(account_id,character_id,bvid,material,decisions,read_state,updated_at) "
            "VALUES(?,?,?,?,'[]',?,?)",
            (
                account or ctx.account_id,
                role or ctx.character_id,
                bvid,
                dump(material),
                state,
                ctx.now + delta,
            ),
        )

    watched("BV1000000001", delta=-5)
    watched("BV1000000001", account="other", text="其他账号")
    watched("BV1000000001", role="other", text="其他角色")
    watched("BV1000000005", state="reading", text="未读完")
    watched("BV1000000006", delta=5, text="未来的观看记录")
    plugin = runtime.plugins.get_registry("activity").get("video")
    assert isinstance(plugin, VideoActivityPlugin)
    return plugin, ctx, runtime.remotion_skill, watched


async def _stage(plugin, ctx):
    previous = plugin._task
    await plugin.advance(ctx)
    assert plugin._task is not None and plugin._task is not previous
    result = await plugin._task
    assert result.ok, result.error


def test_scheduled_render_resumes_from_saved_project_only_and_stops_at_review(studio):
    plugin, ctx, skill, watched = studio

    async def scenario():
        skill.configure_policy({"publish_mode": "auto_publish", "auto_publish_enabled": True})
        await plugin.advance(ctx.model_copy(update={"allowed": False}))
        assert not plugin._task and not skill.list_jobs()
        assert plugin.inspect(ctx).phase == "planning"
        await _stage(plugin, ctx)
        assert plugin.inspect(ctx).phase == "preparing"
        await _stage(plugin, ctx)
        offer = plugin.inspect(ctx)
        job_id = offer.checkpoint
        assert offer.phase == "rendering" and offer.minimum_seconds > 1
        await plugin.advance(ctx.model_copy(update={"deadline": ctx.now + 1}))
        assert not plugin.inspect(ctx).active and not skill.active_job_ids
        entered = asyncio.Event()

        async def stall(cmd, *_):
            Path(cmd[cmd.index("render") + 2]).write_bytes(b"incomplete")
            entered.set()
            await asyncio.Event().wait()

        skill.subprocess_runner = stall
        await plugin.advance(ctx)
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert plugin.inspect(ctx).active and job_id in skill.active_job_ids
        await plugin.pause(ctx, "resource")
        assert not skill.active_job_ids and not skill.render_executions
        paused = skill.get_job(job_id)
        assert paused["status"] == "project_ready" and not paused["qc_report"]
        assert paused["manifest"] and not paused["output_path"]
        assert not list(Path(paused["project_dir"]).glob("*.partial.mp4"))
        with pytest.raises(FileNotFoundError):
            skill.resolve_job_media(job_id, "video")
        restarted = VideoActivityPlugin(plugin.runtime)
        assert restarted.inspect(ctx).checkpoint == job_id
        assert not restarted.inspect(ctx.model_copy(update={"account_id": "other"})).available
        assert not restarted.inspect(
            ctx.model_copy(update={"character_version": ctx.character_version + 1})
        ).available
        skill.subprocess_runner = _renderer
        await _stage(restarted, ctx)
        done = skill.get_job(job_id)
        assert done["status"] == "ready_for_review" and done["qc_report"]["passed"]
        assert not done["receipt"] and done["project_hash"] == paused["project_hash"]
        assert not restarted.inspect(ctx).demand
        watched("BV1000000002")
        assert not restarted.inspect(ctx).demand
        assert restarted.inspect(ctx.model_copy(update={"occurrence": "next"})).demand

    asyncio.run(scenario())


def test_manual_render_observes_live_guard_and_never_auto_resumes(studio):
    plugin, ctx, skill, _ = studio

    async def scenario():
        await _stage(plugin, ctx)
        await _stage(plugin, ctx)
        job_id = plugin.inspect(ctx).checkpoint
        args = {"job_id": job_id}
        plugin.runtime.agenda.block_reason = lambda name, seconds: (
            "直播将开始" if name == "video" and seconds else ""
        )
        blocked = await execute_remotion_tool(skill, "render_remotion_video", args)
        assert not blocked["ok"] and "直播" in blocked["error"]
        assert skill.get_job(job_id)["status"] == "project_ready"
        plugin.runtime.agenda.block_reason = lambda *_: ""
        entered = asyncio.Event()

        async def stall(*_):
            entered.set()
            await asyncio.Event().wait()

        skill.subprocess_runner = stall
        task = asyncio.create_task(skill.render_remotion_video(args))
        await asyncio.wait_for(entered.wait(), timeout=2)
        offer = plugin.inspect(ctx)
        assert offer.manual and offer.active and offer.phase == "manual_rendering"
        await plugin.pause(ctx, "yield")
        assert not task.done()
        await plugin.pause(ctx, "resource")
        assert (await task)["paused"]
        assert not plugin.inspect(ctx).demand and not skill.active_job_ids
        assert skill.get_job(job_id)["status"] == "project_ready"
        skill.subprocess_runner = _renderer
        assert (await skill.render_remotion_video(args))["ok"]

    asyncio.run(scenario())


def test_stage_failure_and_manual_edit_release_the_slot(studio):
    plugin, ctx, skill, watched = studio

    async def scenario():
        await _stage(plugin, ctx)
        job_id = plugin.inspect(ctx).checkpoint
        skill.update_job_plan(job_id, {"title": "号主接手"})
        assert not plugin.inspect(ctx).demand
        watched("BV1000000002")
        auto = ctx.model_copy(update={"occurrence": "", "fixed": False})
        await _stage(plugin, auto)
        entered = asyncio.Event()

        async def stall(*_):
            entered.set()
            await asyncio.Event().wait()

        skill.tts_fn = stall
        await plugin.advance(auto)
        await asyncio.wait_for(entered.wait(), timeout=2)
        current_id = plugin.inspect(auto).checkpoint
        with pytest.raises(ValueError, match="正在准备"):
            skill.update_job_plan(current_id, {"title": "不能并行编辑"})
        await plugin.pause(auto, "disabled")
        assert skill.get_job(current_id)["status"] == "script_planned"
        assert not skill.active_job_ids and plugin.inspect(auto).phase == "preparing"
        skill.tts_fn = lambda *_: b"invalid"
        await plugin.advance(auto)
        assert not (await plugin._task).ok
        failed = plugin.inspect(auto)
        assert not failed.active and not failed.demand and failed.phase == "failed"
        assert not skill.active_job_ids
        assert skill.get_job(job_id)["title"] == "号主接手"
        assert not plugin.inspect(auto.model_copy(update={"now": auto.now - 20})).demand

    asyncio.run(scenario())


async def test_http_and_scheduler_see_same_reservation_and_paused_job(studio_app, studio, settings):
    plugin, ctx, skill, _ = studio
    await _stage(plugin, ctx)
    await _stage(plugin, ctx)
    job_id = plugin.inspect(ctx).checkpoint
    url = "/api/v1/operations/videos/" + job_id
    entered = asyncio.Event()

    async def stall(*_):
        entered.set()
        await asyncio.Event().wait()

    skill.subprocess_runner = stall
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(studio_app),
        base_url="http://studio.example",
        headers={"Authorization": "Bearer " + settings.admin_token},
    ) as client:
        plugin.runtime.agenda.block_reason = lambda *_: "固定直播即将开始"
        for background in (False, True):
            blocked = await client.post(url + "/render", json={"background": background})
            assert blocked.status_code == 409 and "直播" in blocked.json()["message"]
        assert not skill.render_executions
        plugin.runtime.agenda.block_reason = lambda *_: ""
        await plugin.advance(ctx)
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert (await client.get(url)).json()["job"]["render_active"]
        assert (await client.post(url + "/render", json={})).status_code == 409
        assert (await client.delete(url)).status_code == 409
        await plugin.pause(ctx, "resource")
        entered.clear()
        manual = await client.post(url + "/render", json={"background": True})
        assert manual.json()["job"]["render_active"] and plugin.inspect(ctx).manual
        await asyncio.wait_for(entered.wait(), timeout=2)
        await plugin.pause(ctx, "resource")
        latest = (await client.get(url)).json()["job"]
        assert not latest["render_active"] and latest["status"] == "project_ready"
        assert "video" not in latest["media"] and "audio" in latest["media"]
        assert not plugin.inspect(ctx).demand and not studio_app.state.active_video_renders


async def test_cancel_prestart_clears_reservation_and_retries_only_when_requested(studio):
    plugin, ctx, skill, _ = studio
    await _stage(plugin, ctx)
    await _stage(plugin, ctx)
    job_id = plugin.inspect(ctx).checkpoint
    space = skill.runtime.creative_space
    hold = space.reserve(space.status().available_bytes, purpose="recording")
    with pytest.raises(ValueError, match="创作空间不足"):
        skill.enqueue_render({"job_id": job_id})
    assert skill.get_job(job_id)["status"] == "project_ready"
    assert not skill.active_job_ids and not skill.render_executions
    space.release(hold)
    execution = skill.enqueue_render({"job_id": job_id})
    assert space.status().reserved_bytes > 0
    execution.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await execution.task
    assert skill.get_job(job_id)["status"] == "render_failed"
    assert not plugin.inspect(ctx).demand and not skill.active_job_ids
    assert not skill.render_executions and not space.status().reserved_bytes
    assert (await skill.render_remotion_video({"job_id": job_id}))["status"] == "ready_for_review"
    assert not space.status().reserved_bytes


async def test_fixed_show_and_autonomous_resume_share_the_real_agenda(studio):
    plugin, ctx, skill, _ = studio
    agenda = plugin.runtime.agenda
    original = agenda.status(now=ctx.now)
    zone = ZoneInfo(original.timezone)
    start = datetime.fromtimestamp(ctx.now, zone).strftime("%H:%M")
    end = datetime.fromtimestamp(ctx.now + 900, zone).strftime("%H:%M")
    policy = AgendaPolicy(
        enabled=True,
        modes={item.id: "fixed" if item.id == "video" else "off" for item in original.activities},
        windows=[AgendaWindow(id="production", activity="video", start_time=start, end_time=end)],
    )
    await agenda.apply(AgendaUpdate(revision=original.revision, policy=policy), now=ctx.now)
    assert (await plugin._task).ok
    job_id = plugin.inspect(ctx).checkpoint
    assert job_id and skill.get_job(job_id)["status"] == "script_planned"
    first = agenda.status(now=ctx.now)
    assert first.current == "video"
    policy.modes["video"] = "off"
    released = await agenda.apply(AgendaUpdate(revision=first.revision, policy=policy), now=ctx.now)
    assert released.current != "video" and skill.get_job(job_id)["status"] == "script_planned"
    policy.windows = []
    policy.modes["video"] = "auto"
    policy.sleep_start = datetime.fromtimestamp(ctx.now + 3600, zone).strftime("%H:%M")
    policy.wake_time = datetime.fromtimestamp(ctx.now - 3600, zone).strftime("%H:%M")
    await agenda.apply(AgendaUpdate(revision=released.revision, policy=policy), now=ctx.now)
    assert (await plugin._task).ok
    assert skill.get_job(job_id)["status"] == "project_ready"
    await agenda.tick(now=ctx.now)
    assert (await plugin._task).ok
    assert skill.get_job(job_id)["status"] == "ready_for_review"
    await agenda.tick(now=ctx.now)
    assert agenda.status(now=ctx.now).current != "video"
    assert len(skill.list_jobs()) == 1


async def test_interruption_reaps_owned_renderer_and_child(studio, tmp_path, monkeypatch):
    _, _, skill, _ = studio
    started = asyncio.Event()
    original = asyncio.create_subprocess_exec
    children = []

    async def spawn(*args, **kwargs):
        proc = await original(*args, **kwargs)
        if args[0] == sys.executable:
            children.append(proc)
            assert (await proc.stdout.readline()).strip() == b"ready"
            started.set()
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    # The child inherits the output pipes. Killing only the parent would leave
    # communicate() waiting for EOF until the child's fallback timer expires.
    script = (
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(12)'])\n"
        "print('ready', flush=True)\n"
        "time.sleep(12)\n"
    )
    task = asyncio.create_task(skill._run_exec([sys.executable, "-c", script], cwd=tmp_path, timeout=15))
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)
    assert children[0].returncode is not None
