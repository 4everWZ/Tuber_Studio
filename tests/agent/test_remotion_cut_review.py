"""Quality checks and version-bound publication with local fixtures and no platform writes."""

import json
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from tests.support.operations_helpers import ControlledPlatform
from tuber_studio.agent.skills.remotion_audio_qc import probe_rendered_video, validate_qc_probe
from tuber_studio.agent.skills.remotion_inputs import inspect_render_inputs
from tuber_studio.agent.skills.remotion_video import RemotionVideoSkill
from tuber_studio.app import create_app
from tuber_studio.operations.kernel.autonomous_window import AutonomousWindow


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="requires FFmpeg")
@pytest.mark.parametrize(("amplitude", "issue"), [(0, "静音"), (0.25, None), (1.25, "削波")])
async def test_decoded_frames_and_audio_peaks(tmp_path, amplitude, issue):
    output = tmp_path / "sample.mkv"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=size=32x32:rate=10:duration=1",
        "-f", "lavfi", "-i", f"aevalsrc={amplitude}*sin(440*2*PI*t):d=1:s=24000",
        "-c:v", "ffv1", "-c:a", "pcm_f32le", str(output),
    ], check=True, timeout=10)
    probe = await probe_rendered_video(output, expected_duration=1, dry_run=False)
    qc = validate_qc_probe(probe, output, 1, expected_frames=10)
    assert qc["decoded_frames"] == 10
    assert qc["passed"] == (issue is None)
    if issue:
        assert issue in " ".join(qc["issues"])
    else:
        missing = validate_qc_probe(probe, output, 1, expected_frames=11)
        assert not missing["passed"] and "帧数" in missing["issues"][0]
    json.dumps(qc, allow_nan=False)


def test_original_without_captions_requires_matching_source_and_staged_bytes(tmp_path):
    public = tmp_path / "public"
    public.mkdir()
    (public / "narration.wav").write_bytes(b"original track")
    clip = public / "cut.mp4"
    clip.write_bytes(b"verified")
    original = {"video_file": clip.name, "asset_id": "recording",
                "stamp": [clip.stat().st_size, clip.stat().st_mtime_ns]}
    scene = {"scene_id": "a", "original": original, "start_frame": 0, "duration_frames": 10}
    props = {"scenes": [scene], "cues": [], "totalFrames": 10, "fps": 10}
    manifest = {"scenes": [scene], "cues": [], "total_frames": 10, "fps": 10}
    assert not inspect_render_inputs(tmp_path, manifest, props)["issues"]
    altered = props | {"scenes": [scene | {"original": original | {"asset_id": "other"}}]}
    assert "原声" in inspect_render_inputs(tmp_path, manifest, altered)["issues"][0]
    clip.write_bytes(b"changed bytes")
    assert "版本" in inspect_render_inputs(tmp_path, manifest, props)["issues"][0]


@pytest.fixture
async def rendered(settings, tmp_path, monkeypatch):
    runtime = create_app(settings, adapter=ControlledPlatform()).state.runtime
    runtime.account.credentials = {"sessdata": "fixture-session", "csrf": "fixture-csrf", "uid": "100"}
    await runtime.account.account_id()

    async def no_upload(**kwargs):
        pytest.fail("unexpected platform write")

    async def renderer(cmd, cwd, timeout):
        Path(cmd[cmd.index("render") + 2]).write_bytes(b"same bytes on every render")
        return 0, "", ""

    monkeypatch.setattr("tuber_studio.agent.skills.remotion_publication.upload_bilibili_video_web", no_upload)
    skill = RemotionVideoSkill(
        runtime, runtime.store, renders_root=tmp_path, subprocess_runner=renderer,
        ffprobe_runner=lambda _, duration: {"has_video": True, "has_audio": True, "duration_seconds": duration},
    )
    key = skill.plan_operations_recap({
        "title": "回放样片", "period_label": "回放时段", "watched_videos": 2,
        "public_comments": 1, "public_dynamics": 0,
    })["job_id"]
    await skill.generate_remotion_project({"job_id": key, "tts_mode": "dry_run"})
    result = await skill.render_remotion_video({"job_id": key})
    assert result["ok"] and result["qc_report"]["generated"]
    return skill, key


def _review_body(skill, key):
    review = skill.review_state(skill.get_job(key))
    return {
        "decision": "approved", "narrative": True, "visuals": True, "audio": True,
        "expected_content_hash": review["content_hash"], "version": review["version"],
    }


@pytest.fixture
def video_window_clock(monkeypatch):
    """Pin the domain's actual Taipei window independently of the host clock."""
    status = AutonomousWindow.status
    clock = SimpleNamespace(now=datetime(2026, 12, 22, 19, 30, tzinfo=ZoneInfo("Asia/Taipei")).timestamp())

    def controlled(self, *, now=None):
        return status(self, now=clock.now if now is None else now)

    monkeypatch.setattr(AutonomousWindow, "status", controlled)
    return clock


async def test_review_bindings_persist_and_invalidate_even_for_identical_rerender(rendered):
    skill, key = rendered
    job = skill.get_job(key)
    gate = skill.publication_gate(job)
    assert not gate["can_publish"] and not gate["can_auto_publish"]
    assert not skill.review_state(job)["deliverable"]
    body = _review_body(skill, key)
    args = {"job_id": key, "approved": True, "expected_version": body["version"],
            "expected_content_hash": body["expected_content_hash"]}
    with pytest.raises(ValueError, match="复看"):
        await skill.stage_or_publish_bilibili_video(args, require_review=True)
    with pytest.raises(ValueError, match="声音"):
        skill.review_cut(key, body | {"audio": False})
    skill.review_cut(key, body | {"decision": "returned", "audio": False, "note": "声音太小"})
    assert "退回" in skill.publication_gate(skill.get_job(key))["auto_reason"]
    with pytest.raises(ValueError, match="退回"):
        await skill.stage_or_publish_bilibili_video(args)
    assert skill.review_cut(key, body)["deliverable"]
    restarted = RemotionVideoSkill(skill.runtime, skill.store, renders_root=skill.renders_root.parent)
    restored = restarted.publication_gate(restarted.get_job(key))
    assert restored["can_publish"], restored["reason"]
    assert restarted.review_state(restarted.get_job(key))["history"][1]["note"] == "声音太小"
    skill.update_job_plan(key, {"summary": "新的简介会改变投稿内容"})
    assert skill.review_state(skill.get_job(key))["status"] == "stale"
    with pytest.raises(ValueError, match="版本"):
        await skill.stage_or_publish_bilibili_video(args, require_review=True)
    updated = _review_body(skill, key)
    skill.review_cut(key, updated)
    render = await skill.render_remotion_video({"job_id": key})
    assert render["content_hash"] == body["expected_content_hash"]
    assert render["version"] != updated["version"]
    with pytest.raises(ValueError, match="版本"):
        skill.review_cut(key, updated)
    assert not skill.review_state(skill.get_job(key))["deliverable"]


async def test_verified_manual_submission_blocks_account_swap_and_last_moment_withdrawal(rendered, monkeypatch):
    skill, key = rendered
    body = _review_body(skill, key)
    skill.review_cut(key, body)
    args = {"job_id": key, "approved": True, "expected_version": body["version"],
            "expected_content_hash": body["expected_content_hash"]}
    credentials = skill.runtime.account.credentials
    skill.runtime.account.credentials = credentials | {"uid": "200"}
    reason = skill.publication_gate(skill.get_job(key))["reason"]
    assert "绑定账号" in reason
    with pytest.raises(ValueError, match=reason):
        await skill.stage_or_publish_bilibili_video(args, require_review=True)
    skill.runtime.account.credentials = credentials
    withdrawn = False

    def assert_sources(job):
        if withdrawn:
            raise ValueError("素材已撤回")

    async def withdraw(**kwargs):
        nonlocal withdrawn
        withdrawn = True
        async with kwargs["submission_guard"]():
            pytest.fail("withdrawn material reached submit")

    monkeypatch.setattr(skill.runtime, "video_evolution", SimpleNamespace(assert_sources=assert_sources), raising=False)
    monkeypatch.setattr("tuber_studio.agent.skills.remotion_publication.upload_bilibili_video_web", withdraw)
    result = await skill.stage_or_publish_bilibili_video(args, require_review=True)
    assert result["error"] == skill.publication_gate(skill.get_job(key))["reason"] == "素材已撤回"
    assert not skill.store.all("SELECT * FROM account_writes WHERE channel='video_publish'")


async def test_missing_media_and_bad_subtitle_block_before_encoding(rendered):
    skill, key = rendered
    folder = Path(skill.get_job(key)["project_dir"])

    def broken_probe(*args):
        raise ValueError("解码异常")

    skill.ffprobe_runner = broken_probe
    failed = await skill.render_remotion_video({"job_id": key})
    assert failed["status"] == "qc_failed" and failed["qc_report"]["generated"]
    assert Path(failed["output_path"]).is_file()
    assert not skill.review_state(skill.get_job(key))["deliverable"]
    props_file = folder / "props.json"
    props = json.loads(props_file.read_text(encoding="utf-8"))
    props["cues"][0]["start_frame"] = -1
    props_file.write_text(json.dumps(props), encoding="utf-8")
    (folder / "public/narration.wav").unlink()
    result = await skill.render_remotion_video({"job_id": key})
    assert result["status"] == "qc_failed" and not result["qc_report"]["generated"]
    assert "字幕" in result["error"] and "narration.wav" in result["qc_report"]["missing_assets"]
    assert not skill.publication_gate(skill.get_job(key))["can_publish"]


async def test_submission_rechecks_revocation_and_uncertain_resolution(rendered, monkeypatch, video_window_clock):
    skill, key = rendered
    skill.configure_policy({"publish_mode": "auto_publish", "auto_publish_enabled": True})
    calls = []

    def manual_only(plan, *, automatic=False):
        if automatic:
            raise ValueError("旧高光没有自动授权")

    with monkeypatch.context() as scoped:
        scoped.setattr(skill, "verify_original_media", manual_only)
        assert "旧高光" in skill.publication_gate(skill.get_job(key), scheduled=True)["auto_reason"]

    async def send(**kwargs):
        if not calls:
            skill.configure_policy({"auto_publish_enabled": False})
        calls.append("upload")
        async with kwargs["submission_guard"]():
            calls.append("submit")
            raise TimeoutError("no receipt")

    async def readback(receipt, account_id):
        assert receipt["aid"] == 123 and account_id == "100"
        return {"state": "public_visible"}

    monkeypatch.setattr("tuber_studio.agent.skills.remotion_publication.upload_bilibili_video_web", send)
    monkeypatch.setattr("tuber_studio.agent.skills.remotion_publication.verify_bilibili_video_publication", readback)
    args = {"job_id": key, "publish_mode": "auto_publish"}
    assert skill.publication_gate(skill.get_job(key), scheduled=True)["can_auto_publish"]
    revoked = await skill.stage_or_publish_bilibili_video(args, scheduled_guard=lambda: None)
    assert "自动投稿" in revoked["error"] and calls == ["upload"]
    assert not skill.store.all("SELECT * FROM account_writes WHERE channel='video_publish'")

    skill.configure_policy({"auto_publish_enabled": True})
    lost = await skill.stage_or_publish_bilibili_video(args, scheduled_guard=lambda: None)
    assert lost["status"] == "publish_uncertain" and not lost["publication_id"]
    assert skill.publication_gate(skill.get_job(key))["readback_only"]
    assert (await skill.stage_or_publish_bilibili_video(args))["action"] == "blocked_uncertain"
    ops = skill.runtime.browsing.operations
    attempt = ops.get_attempt(lost["write_token"])
    ops.reconcile_attempt(lost["write_token"], account_id="100", binding=attempt["binding"], receipt={"aid": 123})
    found = await skill.refresh_video_publication(key)
    assert found["publication_id"] == "123" and found["platform_state"] == "public_visible"
    assert (await skill.stage_or_publish_bilibili_video(args))["action"] == "already_published"
    duplicate = skill.plan_operations_recap({
        "title": "相同成片另一副本", "period_label": "回放时段", "watched_videos": 2,
        "public_comments": 1, "public_dynamics": 0,
    })["job_id"]
    await skill.generate_remotion_project({"job_id": duplicate, "tts_mode": "dry_run"})
    await skill.render_remotion_video({"job_id": duplicate})
    def withdrawn(_):
        raise ValueError("原材料已撤回")

    monkeypatch.setattr(skill, "verify_project_sources", withdrawn)
    assert skill.publication_gate(skill.get_job(duplicate))["readback_only"]
    assert (await skill.refresh_video_publication(duplicate))["publication_id"] == "123"
    assert skill.get_job(duplicate)["write_token"] == lost["write_token"]
    assert calls == ["upload", "upload", "submit"]


async def test_autonomous_video_gate_and_scheduled_reservation_share_daily_window(rendered, monkeypatch, video_window_clock):
    skill, key = rendered
    skill.configure_policy({"publish_mode": "auto_publish", "auto_publish_enabled": True})
    role = skill._current_character()
    ops = skill.runtime.browsing.operations
    ops.configure({"enabled": True}, account_id="100", character=role)
    review = _review_body(skill, key)
    skill.review_cut(key, review)
    args = {"job_id": key, "publish_mode": "auto_publish"}
    at_cutoff = video_window_clock.now + 90 * 60
    calls = []

    # A scheduled grant cannot override either the current daily window or the
    # same gate in ordinary autonomous publication. Explicit owner approval is separate.
    video_window_clock.now = at_cutoff
    for scheduled in (True, False):
        gate = skill.publication_gate(skill.get_job(key), scheduled=scheduled)
        assert not gate["can_auto_publish"] and "每日自主运营窗口" in gate["auto_reason"]
        assert gate["can_publish"], gate["reason"]
    assert (await skill.stage_or_publish_bilibili_video(args, scheduled_guard=lambda: None))["action"] == "gated_to_review"
    assert not skill.store.all("SELECT * FROM account_writes WHERE channel='video_publish'")

    # Even when preparation began before cutoff, the last admission check cannot
    # start a new platform submission at cutoff. The original cut stays reviewable.
    video_window_clock.now = at_cutoff - 60

    async def cross_cutoff(**kwargs):
        calls.append("upload")
        video_window_clock.now = at_cutoff
        async with kwargs["submission_guard"]():
            pytest.fail("automatic write reached platform after cutoff")

    monkeypatch.setattr("tuber_studio.agent.skills.remotion_publication.upload_bilibili_video_web", cross_cutoff)
    assert skill.publication_gate(skill.get_job(key), scheduled=True)["can_auto_publish"]
    stopped = await skill.stage_or_publish_bilibili_video(args, scheduled_guard=lambda: None)
    assert stopped["action"] == "prepare_failed" and "每日自主运营窗口" in stopped["error"]
    assert calls == ["upload"] and not skill.store.all("SELECT * FROM account_writes WHERE channel='video_publish'")

    async def approved(**kwargs):
        async with kwargs["submission_guard"]():
            calls.append("manual")
            return {"aid": 123, "platform": "bilibili"}

    monkeypatch.setattr("tuber_studio.agent.skills.remotion_publication.upload_bilibili_video_web", approved)
    result = await skill.stage_or_publish_bilibili_video({"job_id": key, "approved": True,
        "expected_version": review["version"], "expected_content_hash": review["expected_content_hash"]}, require_review=True)
    assert result["status"] == "published" and calls == ["upload", "manual"]
    attempt, = skill.store.all("SELECT * FROM account_writes WHERE channel='video_publish'")
    assert not attempt["automatic"] and attempt["status"] == "published"


async def test_gallery_authorization_and_rendered_frames_are_bound_to_the_cut(rendered, monkeypatch):
    from io import BytesIO

    from PIL import Image

    skill, key = rendered
    catalog = skill.runtime.pets.catalog
    data = BytesIO()
    Image.new("RGB", (24, 24), "plum").save(data, format="GIF")
    asset = await catalog.register(
        skill.runtime.character["id"], data.getvalue(), title="公开测试表情", emotions=["cheerful"],
        source={"kind": "user_upload", "author": "operator"}, license={"name": "CC0 1.0"},
    )
    scenes = skill.get_job(key)["plan"]["scenes"]
    scenes[0]["visual_props"]["meme_asset_id"] = asset["asset_id"]
    skill.update_job_plan(key, {"scenes": scenes})
    await skill.generate_remotion_project({"job_id": key, "tts_mode": "dry_run"})
    job = skill.get_job(key)
    folder = Path(job["project_dir"])
    props = json.loads((folder / "props.json").read_text(encoding="utf-8"))
    item = props["memeAssets"][asset["asset_id"]]
    frame = folder / "public" / item["frames"][0]
    saved = frame.read_bytes()
    frame.write_bytes(bytes(len(saved)))
    assert "版本" in (await skill.render_remotion_video({"job_id": key}))["error"]
    frame.write_bytes(saved)
    assert (await skill.render_remotion_video({"job_id": key}))["ok"]
    body = _review_body(skill, key)
    assert skill.review_cut(key, body)["deliverable"]

    async def revoke(**kwargs):
        catalog.set_usage_scope(asset["asset_id"], "interaction_only")
        async with kwargs["submission_guard"]():
            pytest.fail("withdrawn asset reached submit")

    monkeypatch.setattr("tuber_studio.agent.skills.remotion_publication.upload_bilibili_video_web", revoke)
    result = await skill.stage_or_publish_bilibili_video(
        {"job_id": key, "approved": True, "expected_version": body["version"],
         "expected_content_hash": body["expected_content_hash"]}, require_review=True,
    )
    assert result["action"] == "prepare_failed"
    job = skill.get_job(key)
    review = skill.review_state(job)
    assert review["status"] == "approved" and not review["deliverable"]
    assert "表情" in review["source_error"]
    assert not skill.runtime.video_evolution.factors(job)
    (folder / "contact_sheet.png").write_bytes(saved)
    with pytest.raises(ValueError, match="表情"):
        await skill.review_job_visuals(key)
    for scheduled in (True, False):
        gate = skill.publication_gate(job, scheduled=scheduled)
        assert gate["auto_reason"] == gate["reason"] == review["source_error"]
    with pytest.raises(ValueError, match="表情"):
        skill.review_cut(key, body)
    assert not skill.store.all("SELECT * FROM account_writes WHERE channel='video_publish'")


async def test_new_character_version_requires_a_new_review_even_with_identical_bytes(rendered):
    skill, key = rendered
    body = _review_body(skill, key)
    skill.review_cut(key, body)
    updated = skill.store.save_character(skill.runtime.character)
    old = skill.get_job(key)
    assert not skill.review_state(old)["can_review"]
    assert "角色" in skill.publication_gate(old)["reason"]
    with pytest.raises(ValueError, match="角色"):
        await skill.stage_or_publish_bilibili_video({"job_id": key, "approved": True})
    result = await skill.generate_remotion_project({"plan": old["plan"], "tts_mode": "dry_run"})
    new_key = result["job_id"]
    await skill.render_remotion_video({"job_id": new_key})
    current = skill.get_job(new_key)
    assert current["character_version"] == updated["version"]
    assert current["content_hash"] == old["content_hash"]
    assert not skill.publication_gate(current)["can_publish"]
    with pytest.raises(ValueError, match="版本"):
        skill.review_cut(new_key, body)
    skill.review_cut(new_key, _review_body(skill, new_key))
    assert skill.publication_gate(skill.get_job(new_key))["can_publish"]
