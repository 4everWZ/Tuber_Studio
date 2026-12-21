"""An original scene must be authorized, editable and audible without speech synthesis."""

import base64
import json
import shutil
import subprocess
import wave
from array import array
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from tuber_studio.agent.skills.remotion_assets import _build_dry_run_wav_bytes
from tuber_studio.agent.skills.remotion_original import original_only
from tuber_studio.agent.skills.remotion_patches import HighlightPlanArgs
from tuber_studio.agent.skills.remotion_pcm import _read_wav_pcm
from tuber_studio.agent.skills.remotion_review import file_digest
from tuber_studio.agent.skills.remotion_video import RemotionVideoSkill, VideoScriptPlan
from tuber_studio.core.store import dump


def register_clip(runtime, key="selected", *, media=None):
    space = runtime.creative_space
    token = space.reserve(1024**2, purpose="测试高光")
    path = space.root / f"{key}.mp4"
    path.write_bytes(media or b"fixture")
    asset = space.commit(token, path, category="highlight", source="program")
    events = [
        dict(kind="barrage", at_ms=250, source_at_ms=1250, text="第一句", source="internal"),
        dict(kind="barrage", at_ms=1250, source_at_ms=2250, text="出点不含"),
        dict(kind="emotion", at_ms=2345, source_at_ms=3345, emotion="cheerful"),
        dict(kind="speech", at_ms=2500, end_ms=3000, source_at_ms=3500, text="这一句才是原声"),
    ]
    runtime.store.execute(
        "INSERT INTO replay_clips VALUES(?,?,?,?,?,?,?,?,?,?)",
        (key, "program", "source", asset, "两次接话", 1000, 5000, 4000, dump(events), 1),
    )
    return asset


def refs(runtime, asset):
    return {
        row["reference"]
        for row in runtime.store.all("SELECT reference FROM creative_references WHERE asset_id=?", (asset,))
    }


def test_only_registered_cuts_can_acquire_and_release_a_job_reference(runtime):
    skill = RemotionVideoSkill(runtime, runtime.store)
    a, b = register_clip(runtime), register_clip(runtime, "other")
    for key in ("program", a, "../file.mp4"):
        with pytest.raises(ValueError):
            skill.plan_from_highlight(key)
    draft = skill.plan_from_highlight("selected")
    job_id = draft["job_id"]
    assert refs(runtime, a) == {"video:" + job_id}
    scenes = deepcopy(draft["plan"]["scenes"])
    scenes[0]["original"]["end_ms"] = 4001
    with pytest.raises(ValueError, match="超过"):
        skill.update_job_plan(job_id, {"scenes": scenes})
    assert refs(runtime, a)
    assert skill.get_job(job_id)["plan"] == draft["plan"]
    scenes[0]["original"].update(clip_id="other", end_ms=3000)
    result = skill.update_job_plan(job_id, {"scenes": scenes})
    assert result["affected_scenes"] == ["cut_1"]
    assert result["job"]["plan"]["sources"][0]["source_id"] == "highlight:other"
    assert not refs(runtime, a)
    assert refs(runtime, b) == {"video:" + job_id}
    fork = skill.fork_plan(result["job"], result["job"]["plan"])
    assert len(refs(runtime, b)) == 2
    skill.delete_job(job_id)
    assert refs(runtime, b) == {"video:" + fork["job_id"]}
    runtime.creative_space.path(b).write_bytes(b"tampered")
    with pytest.raises(ValueError, match="失效"):
        skill.verify_original_media(fork["plan"])
    skill.delete_job(fork["job_id"])
    assert not refs(runtime, b)


def test_media_scope_and_slot_switch_cannot_fall_back_to_an_illustration(runtime):
    register_clip(runtime)
    skill = RemotionVideoSkill(runtime, runtime.store)
    plan = skill.plan_from_highlight("selected")["plan"]
    assert original_only(plan)
    with pytest.raises(ValueError, match="账号"):
        skill.verify_original_media(plan, automatic=True)
    with pytest.raises(ValueError, match="账号"):
        skill.plan_from_highlight("selected", automatic=True)
    bad_scene = plan["scenes"][0] | {"lines": [{"text": "重叠台词"}]}
    with pytest.raises(ValueError, match="不能同时"):
        VideoScriptPlan.model_validate(plan | {"scenes": [bad_scene]})
    runtime.store.execute("INSERT INTO replay_owners VALUES(?,?,?,?)", ("selected", "other", "another", 1))
    with pytest.raises(ValueError, match="账号"):
        skill.verify_original_media(plan)
    runtime.plugins.set_enabled("video_media_slot", "replay_highlight", False)
    with pytest.raises(ValueError, match="未启用"):
        skill.plan_from_highlight("selected")


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="local media tools")
async def test_cut_clock_real_picture_and_sound_then_reuse_unchanged_parts(runtime, tmp_path):
    media = tmp_path / "sample.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=160x90:r=30:d=4",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=4",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(media),
        ],
        check=True,
    )
    register_clip(runtime, media=media.read_bytes())
    calls = []

    def voice(text, _):
        calls.append(text)
        return _build_dry_run_wav_bytes(text)

    skill = RemotionVideoSkill(runtime, runtime.store, tts_fn=voice)
    args = HighlightPlanArgs(
        clip_id="selected",
        ranges=[
            {"start_ms": 250, "end_ms": 1250},
            {"start_ms": 2000, "end_ms": 3500},
        ],
    )
    draft = skill.plan_from_highlight(**args.model_dump())
    job_id = draft["job_id"]
    result = await skill.generate_remotion_project({"job_id": job_id})
    manifest = skill.get_job(job_id)["manifest"]
    assert result["total_frames"] == 75
    assert manifest["tts_mode"] == "original" and not calls
    assert manifest["narration_speed"] is None
    assert manifest["template_versions"]
    (cue,) = manifest["cues"]
    assert cue["start_frame"] == 45 and cue["duration_frames"] == 15
    assert "这一句才是原声" in Path(manifest["srt_file"]).read_text(encoding="utf8")
    assert "第一句" not in Path(manifest["vtt_file"]).read_text(encoding="utf8")
    first, second = manifest["scenes"]
    assert second["start_frame"] == 30
    (event,) = first["original"]["events"]
    assert (event["at_ms"], event["clip_at_ms"], event["source_at_ms"]) == (0, 250, 1250)
    assert "source" not in event
    assert second["original"]["events"][0]["emotion"] == "cheerful"
    assert second["original"]["events"][0]["at_ms"] == 345
    parent = Path(manifest["props_file"]).parent / "public"
    assert (parent / first["original"]["video_file"]).stat().st_size > 0
    assert json.loads(Path(manifest["props_file"]).read_text(encoding="utf-8"))["scenes"][0]["original"]
    with wave.open(manifest["audio_file"]) as wav:
        assert wav.getnframes() == 120000
        assert max(array("h", wav.readframes(wav.getnframes()))) > 500
    scenes = draft["plan"]["scenes"]
    scenes.insert(1, dict(scene_id="intro", template="TitleCard", heading="插叙", lines=[{"text": "接下来"}]))
    mixed = skill.update_job_plan(job_id, {"scenes": scenes})["job"]["plan"]
    assert not original_only(mixed)
    await skill.generate_remotion_project({"job_id": job_id})
    scenes[-1]["original"]["end_ms"] = 3200
    assert skill.update_job_plan(job_id, {"scenes": scenes})["affected_scenes"] == ["cut_2"]
    await skill.generate_remotion_project({"job_id": job_id})
    final = skill.get_job(job_id)["manifest"]
    assert calls == ["接下来"] and final["reused_lines"]
    assert final["narration_speed"] == 1.25
    assert first == final["scenes"][0]
    assert final["scenes"][2]["original"]["video_file"] != second["original"]["video_file"]
    assert final["cues"][0]["start_frame"] >= 30
    assert final["scenes"][2]["duration_frames"] == 36
    assert runtime.creative_space.status().reserved_bytes == 0
    job = skill.get_job(job_id)
    skill.verify_project_sources(job)
    # A valid clip with the same key and duration but a different source timeline is not the reviewed cut.
    original = job["manifest"]["scenes"][0]["original"]
    runtime.store.execute("UPDATE replay_clips SET start_ms=start_ms+1,end_ms=end_ms+1 WHERE id=?",
                          (original["clip_id"],))
    with pytest.raises(ValueError, match="原声高光"):
        skill.enqueue_render({"job_id": job_id})
    assert skill.get_job(job_id)["status"] == "project_ready"
    runtime.creative_space.path(first["original"]["asset_id"]).unlink()
    with pytest.raises(ValueError, match="失效"):
        await skill.generate_remotion_project({"job_id": job_id})
    assert runtime.creative_space.status().reserved_bytes == 0


def test_automatic_publishing_policy_stays_off_for_owner_cut_and_fork(runtime, monkeypatch):
    register_clip(runtime)
    monkeypatch.setattr(
        runtime, "account", SimpleNamespace(display_account_id=lambda: "current"), raising=False
    )
    character = runtime.character
    runtime.store.execute(
        "INSERT INTO replay_owners VALUES(?,?,?,?)",
        ("selected", "current", character["id"], character["version"]),
    )
    skill = RemotionVideoSkill(runtime, runtime.store)
    skill.configure_policy({"publish_mode": "auto_publish"})
    manual = skill.plan_from_highlight("selected")
    assert skill.get_job(manual["job_id"])["publish_mode"] == "preview_review"
    scheduled = skill.plan_from_highlight("selected", automatic=True)
    assigned = skill.get_job(scheduled["job_id"])
    assert assigned["publish_mode"] == "auto_publish"
    fork = skill.fork_plan(assigned, assigned["plan"])
    assert skill.get_job(fork["job_id"])["publish_mode"] == "preview_review"


async def test_scoped_brief_cannot_draw_on_unselected_sources(runtime, monkeypatch):
    def planner(*args):
        return {
            "title": "一张纸的厚度",
            "summary": "用对折做个小实验",
            "tags": ["实验"],
            "scenes": [
                {
                    "scene_id": "intro",
                    "template": "TitleCard",
                    "heading": "对折",
                    "lines": [{"text": "对折一次，厚度会翻倍。"}],
                }
            ],
            "sources": [{"source_id": "ignored", "kind": "operator_topic"}],
        }

    skill = RemotionVideoSkill(runtime, runtime.store, planner_fn=planner)
    monkeypatch.setattr(skill, "_public_candidates_and_memories", lambda **_: pytest.fail("不应重新检索"))
    selected = dict(
        id="memory:paper",
        topic="对折",
        evidence="第一次对折实验",
        public_kind="public_memory",
        source_label="公开经历",
    )
    result = await skill.plan_video_script(
        {"topic": selected["topic"], "brief_text": selected["evidence"]}, creative_brief=selected
    )
    (source,) = result["plan"]["sources"]
    assert source["source_id"] == "memory:paper"
    assert source["kind"] == "public_memory"


async def test_fork_reuses_qc_bound_voice_without_links_or_another_synthesis(runtime):
    calls = []

    def voice(text, _):
        calls.append(text)
        return _build_dry_run_wav_bytes(text)

    skill = RemotionVideoSkill(runtime, runtime.store, tts_fn=voice)
    plan = {
        "title": "听力对照",
        "summary": "只改句间停顿",
        "tags": ["讲述"],
        "include_avatar": False,
        "bgm_enabled": False,
        "sources": [{"source_id": "reading", "kind": "operator_topic"}],
        "scenes": [
            {
                "scene_id": "s",
                "template": "TitleCard",
                "heading": "同一句",
                "lines": [{"text": "第一句"}, {"text": "下一句"}],
            }
        ],
    }
    result = await skill.generate_remotion_project({"plan": plan})
    key = result["job_id"]
    before = skill.get_job(key)
    media = Path(before["project_dir"]) / "public"
    versions = {
        cue["audio_file"]: file_digest(media / cue["audio_file"]) for cue in before["manifest"]["cues"]
    }
    skill._update_job(key, qc_json=dump({"passed": True, "asset_versions": versions}))
    variant = before["plan"] | {"line_pause_seconds": 1}
    fork = skill.fork_plan(before, variant)
    skill.configure_policy({"default_narration_speed": 1.5})
    prepared = await skill.generate_remotion_project({"job_id": fork["job_id"]})
    after = skill.get_job(fork["job_id"])
    assert after["manifest"]["voice_key"] == before["manifest"]["voice_key"]
    assert after["manifest"]["narration_speed"] == before["manifest"]["narration_speed"] == 1.25
    assert after["manifest"]["reused_lines"] == ["s1_l1", "s1_l2"]
    assert calls == ["第一句", "下一句"]
    assert prepared["total_frames"] > result["total_frames"]
    for rel, digest in versions.items():
        local = Path(after["project_dir"]) / "public" / rel
        assert file_digest(local) == digest
        assert not local.samefile(media / rel)
    (media / rel).write_bytes(b"different")
    with pytest.raises(ValueError, match="已变更"):
        skill.fork_plan(before, variant)
    assert runtime.creative_space.status().reserved_bytes == 0
    assert len(skill.list_jobs()) == 2


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="local media tools")
async def test_video_tempo_preserves_raw_omni_cache_and_tone(runtime):
    calls = []
    raw = _build_dry_run_wav_bytes("一段用于测试语速和音高的台词")

    def speech(request):
        if request.url.path.endswith("/lifecycle"):
            return httpx.Response(404, request=request)
        assert request.url.path.endswith("/audio/speech")
        text = json.loads(request.content)["input"]
        calls.append(text)
        return httpx.Response(200, content=raw, headers={"X-Omni-Transcript": base64.b64encode(text.encode()).decode()})

    base_url = runtime.voices.client.base_url
    await runtime.voices.client.aclose()
    runtime.voices.client = httpx.AsyncClient(base_url=base_url, transport=httpx.MockTransport(speech))
    plan = {
        "title": "配音语速验证", "summary": "测试同一音色及台词", "tags": ["讲述"],
        "include_avatar": False, "bgm_enabled": False,
        "sources": [{"source_id": "reading", "kind": "operator_topic"}],
        "scenes": [{"scene_id": "s1", "template": "TitleCard", "heading": "讲述",
                    "lines": [{"line_id": "first", "text": "这段台词用于验证讲述速度"}]}],
    }
    skill = runtime.remotion_skill
    result = await skill.generate_remotion_project({"plan": plan})
    job_id = result["job_id"]
    job = skill.get_job(job_id)
    track = Path(job["project_dir"]) / "public" / "audio" / "first.wav"
    normal_duration = _read_wav_pcm(raw)[2]
    default_speed = job["manifest"]["narration_speed"]
    default_spec, default_pcm, default_duration = _read_wav_pcm(track.read_bytes())
    assert default_speed == 1.25
    assert default_duration == pytest.approx(normal_duration / 1.25, abs=0.06)

    await skill.generate_remotion_project({"job_id": job_id})
    assert skill.get_job(job_id)["manifest"]["reused_lines"] == ["first"]
    await skill.generate_remotion_project({"job_id": job_id, "narration_speed": 0.75})
    slower = skill.get_job(job_id)["manifest"]
    assert slower["voice_key"] != job["manifest"]["voice_key"] and not slower["reused_lines"]
    assert _read_wav_pcm(track.read_bytes())[2] == pytest.approx(normal_duration / 0.75, abs=0.08)
    assert calls == ["这段台词用于验证讲述速度"]
    # The synthetic provider returns a 440 Hz tone. A change in sample rate instead
    # of tempo would raise its pitch to 550 Hz at 1.25x speed.
    samples = array("h", default_pcm)
    crossings = sum(a <= 0 < b for a, b in zip(samples, samples[1:]))
    assert crossings / default_duration == pytest.approx(440, abs=5)
    assert default_spec == (1, 2, 16000)
