"""Tests for Phase 4 VideoPluginHub, showcase templates, 9:16 vertical support, media slots, and audio packs."""

from __future__ import annotations

import asyncio
import io
import json
import os
import wave
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import ValidationError

from tests.support.operations_helpers import ControlledPlatform
from tuber_studio.agent.skills.remotion_audio_qc import prepare_bgm_and_sfx_kit
from tuber_studio.agent.skills.remotion_planner import normalize_cinematic_scene_defaults
from tuber_studio.agent.skills.remotion_video import (
    RemotionVideoSkill,
    VideoScriptPlan,
    assert_public_video_sources,
    generate_remotion_project,
    plan_video_script,
    render_remotion_video,
)
from tuber_studio.agent.skills.video_plugins import (
    FilesystemAudioPackPlugin,
    SocialThreadCardPlugin,
    UpdateSpotlightPlugin,
    VisualDirectorMediaSlotPlugin,
    get_video_plugin_hub,
)
from tuber_studio.app import create_app
from tuber_studio.core.image_plugins import (
    ImageBackendPlugin,
    ImageCapabilities,
    ImageGenerationRequest,
    ImageJobReceipt,
)
from tuber_studio.core.plugins import PluginHealth, PluginMeta
from tuber_studio.core.video_plugins import AspectPreset, VideoTemplateManifest, VideoTemplatePlugin


def _make_png_bytes(width: int = 64, height: int = 36, color: tuple[int, int, int] = (56, 189, 248)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _make_wav_bytes(duration_seconds: float = 0.4, *, sample_rate: int = 16000) -> bytes:
    import math
    import struct

    nframes = max(160, int(round(duration_seconds * sample_rate)))
    pcm = b"".join(struct.pack("<h", int(1800 * math.sin(2.0 * math.pi * 440.0 * i / sample_rate))) for i in range(nframes))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


class _CustomSpotlightPlugin:
    meta = PluginMeta(
        id="custom_spotlight",
        domain="video_template",
        name="Custom Spotlight",
        description="Runtime-registered custom template plugin.",
        capabilities=["16:9", "9:16"],
    )
    manifest = VideoTemplateManifest(
        id="custom_spotlight",
        name="Custom Spotlight",
        description="Runtime-registered custom template plugin.",
        composition_id="CustomSpotlight",
    )
    default_theme = "cinema"
    default_camera = "push_in"
    default_avatar_layout = "compact"
    rotation_pool = False

    def build_props(self, context: dict[str, Any], *, preset: AspectPreset) -> dict[str, Any]:
        return {"citation_label": f"PluginPreset:{preset.id}"}

    def extract_public_texts(self, visual_props: dict[str, Any]) -> list[str]:
        extra = visual_props.get("extra_props") or {}
        return [str(v) for v in extra.values() if v] if isinstance(extra, dict) else []

    def health(self) -> PluginHealth:
        return PluginHealth(plugin_id=self.meta.id, domain="video_template", enabled=True, status="ready")


def test_runtime_custom_template_plugin_end_to_end_and_privacy_isolation(settings, tmp_path):
    async def scenario():
        app = create_app(settings, adapter=ControlledPlatform())
        runtime = app.state.runtime
        char_id = runtime.character["id"]
        runtime.unified_memory.add_memory("主人私有银行卡密码与家庭住址", scope="owner", character_id=char_id)

        hub = get_video_plugin_hub()
        assert isinstance(_CustomSpotlightPlugin(), VideoTemplatePlugin)
        hub.register_template(_CustomSpotlightPlugin(), replace=True)
        try:
            assert "CustomSpotlight" in hub.template_ids()

            raw_plan = {
                "title": "自定义插件模板测试",
                "summary": "验证运行期注册的视频模板插件。",
                "tags": ["插件", "Remotion"],
                "scenes": [
                    {
                        "scene_id": "s_custom",
                        "template": "CustomSpotlight",
                        "heading": "自定义模板开场",
                        "visual_props": {
                            "subtitle": "来自运行期插件的渲染参数",
                            "extra_props": {"badge": "公开插件徽章"},
                        },
                        "lines": [{"text": "这个模板是在运行期动态注册进来的。"}],
                    }
                ],
                "sources": [{"source_id": "topic:custom", "kind": "operator_topic", "scope": "public", "title": "公开插件"}],
            }

            normalized = normalize_cinematic_scene_defaults(raw_plan)
            assert normalized["scenes"][0]["template"] == "CustomSpotlight"
            assert normalized["scenes"][0]["theme"] == "cinema"
            assert normalized["scenes"][0]["avatar_layout"] == "compact"
            assert normalized["scenes"][0]["visual_props"]["citation_label"] == "PluginPreset:landscape_1080p"

            validated = VideoScriptPlan.model_validate(normalized)
            assert validated.scenes[0].template == "CustomSpotlight"

            # Privacy isolation rejects owner memory leaked inside custom plugin extra_props
            leaked_plan = dict(normalized)
            leaked_plan["scenes"] = [
                {
                    **normalized["scenes"][0],
                    "visual_props": {
                        **normalized["scenes"][0]["visual_props"],
                        "extra_props": {"badge": "主人私有银行卡密码与家庭住址"},
                    },
                }
            ]
            with pytest.raises(ValueError, match="owner"):
                assert_public_video_sources(
                    leaked_plan,
                    store=runtime.store,
                    unified_memory=runtime.unified_memory,
                    character_id=char_id,
                )

            skill = RemotionVideoSkill(runtime, runtime.store, renders_root=tmp_path)
            gen = await generate_remotion_project(skill, {"plan": normalized, "tts_mode": "dry_run"})
            assert gen["ok"] is True
            props = json.loads(Path(gen["props_path"]).read_text(encoding="utf-8"))
            assert props["scenes"][0]["template"] == "CustomSpotlight"
        finally:
            hub.templates.unregister("custom_spotlight")

    asyncio.run(scenario())


def test_showcase_templates_normalization_and_privacy_isolation(settings):
    app = create_app(settings, adapter=ControlledPlatform())
    runtime = app.state.runtime
    char_id = runtime.character["id"]
    runtime.unified_memory.add_memory("主人私密家庭住址与紧急联络暗号", scope="owner", character_id=char_id)
    with runtime.store.db:
        runtime.store.db.execute(
            "INSERT INTO dm_inbox(platform,message_id,platform_user_id,content,character_id,received_at) VALUES(?,?,?,?,?,?)",
            ("bilibili", "dm_sc_1", "u_88", "私信密谈周日下午两点线下见面", char_id, 1000.0),
        )

    thread_plugin = SocialThreadCardPlugin()
    norm_thread = thread_plugin.normalize_visual_props(
        {
            "thread_items": [
                {"author": "路人甲", "handle": "@luren", "timestamp": "2026-12-15", "content": "这个架构真清爽！", "role": "comment", "likes": 12},
                {"author": "Aqua", "content": "必须的，插件化写起来才顺手！", "role": "invalid_role"},
            ]
        }
    )
    assert len(norm_thread["thread_items"]) == 2
    assert norm_thread["thread_items"][1]["role"] == "comment"
    assert "这个架构真清爽！" in thread_plugin.extract_public_texts(norm_thread)

    spotlight_plugin = UpdateSpotlightPlugin()
    norm_update = spotlight_plugin.normalize_visual_props(
        {
            "before_after": [{"label": "模板分发", "before": "10路硬编码switch", "after": "manifest+registry插件注册", "delta": "-80%耦合"}],
            "spotlight_points": ["支持 9:16 竖屏", "运行期热插拔"],
        }
    )
    assert norm_update["before_after"][0]["delta"] == "-80%耦合"
    assert "支持 9:16 竖屏" in spotlight_plugin.extract_public_texts(norm_update)

    base_src = [{"source_id": "topic:safe", "kind": "operator_topic", "scope": "public", "title": "公开话题"}]
    leak_cases = (
        ("SocialThreadCard", {"thread_items": [{"author": "u1", "content": "主人私密家庭住址与紧急联络暗号"}]}, "owner"),
        ("UpdateSpotlight", {"before_after": [{"before": "旧版", "after": "私信密谈周日下午两点线下见面"}]}, "私信"),
        ("UpdateSpotlight", {"spotlight_points": ["sk-secretkey1234567890abcd"]}, "凭据"),
    )
    for tpl, vp, err_match in leak_cases:
        plan = {
            "title": "测试",
            "summary": "公开摘要",
            "tags": ["Aqua"],
            "scenes": [{"scene_id": "s1", "template": tpl, "heading": "公开标题", "visual_props": vp, "lines": [{"text": "正常台词"}]}],
            "sources": base_src,
        }
        with pytest.raises(ValueError, match=err_match):
            assert_public_video_sources(
                plan, store=runtime.store, unified_memory=runtime.unified_memory, character_id=char_id
            )


def test_vertical_9_16_plan_generate_and_dry_run_render(settings, tmp_path):
    async def scenario():
        app = create_app(settings, adapter=ControlledPlatform())
        runtime = app.state.runtime
        skill = RemotionVideoSkill(runtime, runtime.store, renders_root=tmp_path)

        with pytest.raises(ValidationError):
            VideoScriptPlan.model_validate(
                {
                    "title": "非法比例",
                    "summary": "测试",
                    "tags": ["测试"],
                    "width": 1080,
                    "height": 1080,
                    "scenes": [{"scene_id": "s1", "template": "TitleCard", "heading": "标题", "lines": [{"text": "你好"}]}],
                    "sources": [{"source_id": "t1", "kind": "operator_topic", "scope": "public", "title": "公开"}],
                }
            )

        planned = await plan_video_script(
            skill,
            {"topic": "竖屏短视频测试", "aspect_ratio": "9:16", "max_scenes": 2},
        )
        assert planned["ok"] is True
        assert planned["plan"]["aspect_ratio"] == "9:16"
        assert (planned["plan"]["width"], planned["plan"]["height"]) == (1080, 1920)

        gen = await generate_remotion_project(skill, {"job_id": planned["job_id"], "tts_mode": "dry_run"})
        assert gen["ok"] is True
        props = json.loads(Path(gen["props_path"]).read_text(encoding="utf-8"))
        assert (props["width"], props["height"], props["aspect_ratio"]) == (1080, 1920, "9:16")

        rendered = await render_remotion_video(skill, {"job_id": planned["job_id"], "dry_run": True})
        assert rendered["ok"] is True
        assert (rendered["qc_report"]["width"], rendered["qc_report"]["height"]) == (1080, 1920)

        preview = await render_remotion_video(
            skill, {"job_id": planned["job_id"], "preset": "preview_720p", "dry_run": True}
        )
        assert preview["ok"] is True
        assert (preview["qc_report"]["width"], preview["qc_report"]["height"]) == (720, 1280)

    asyncio.run(scenario())


class _MockImageBackend:
    meta = PluginMeta(id="mock_image_backend", domain="image_backend", name="Mock Image Backend")

    def __init__(self) -> None:
        self.requests: list[ImageGenerationRequest] = []

    def capabilities(self) -> ImageCapabilities:
        return ImageCapabilities(
            backend_id="mock_image_backend",
            base_model="FLUX.2-klein",
            supported_sizes=["1344x768", "768x1344", "1024x1024"],
        )

    async def submit_job(self, req: ImageGenerationRequest) -> ImageJobReceipt:
        self.requests.append(req)
        return ImageJobReceipt(job_id="img_job_1", backend_id=self.meta.id, status="succeeded")

    async def poll_job(self, job_id: str) -> ImageJobReceipt:
        return ImageJobReceipt(job_id=job_id, backend_id=self.meta.id, status="succeeded")

    async def fetch_result(self, _job_id: str) -> bytes:
        return _make_png_bytes(64, 36)

    async def cancel_job(self, _job_id: str) -> bool:
        return True

    def health(self) -> PluginHealth:
        return PluginHealth(plugin_id=self.meta.id, domain="image_backend", enabled=True, status="ready")


def test_visual_director_media_slot_skip_and_attachment(settings, tmp_path):
    async def scenario():
        app = create_app(settings, adapter=ControlledPlatform())
        runtime = app.state.runtime
        slot_plugin = VisualDirectorMediaSlotPlugin()

        base_plan = {
            "width": 1080,
            "height": 1920,
            "aspect_ratio": "9:16",
            "scenes": [
                {
                    "scene_id": "s_thread",
                    "template": "SocialThreadCard",
                    "heading": "评论区直击",
                    "visual_props": {"subtitle": "大家都在讨论竖屏适配"},
                    "lines": [{"text": "这条评论说得太准了。"}],
                }
            ],
        }

        # 1. Skips cleanly when image generation is disabled
        skipped_disabled = await slot_plugin.resolve_media(
            {
                "job_id": "job_skip",
                "project_dir": tmp_path / "skip_proj",
                "plan": base_plan,
                "runtime": runtime,
                "store": runtime.store,
                "character_id": runtime.character["id"],
            }
        )
        assert skipped_disabled["skipped"] is True
        assert skipped_disabled["reason"] == "generate_images_disabled"

        # 2. Skips cleanly when generate_images=True but image backend is unconfigured/unavailable
        skipped_no_backend = await slot_plugin.resolve_media(
            {
                "job_id": "job_nobackend",
                "project_dir": tmp_path / "nobackend_proj",
                "plan": base_plan,
                "runtime": runtime,
                "store": runtime.store,
                "character_id": runtime.character["id"],
                "generate_images": True,
            }
        )
        assert skipped_no_backend["skipped"] is True
        assert skipped_no_backend["reason"] == "image_backend_unavailable"

        # 3. Generates & attaches PNG for 9:16 (768x1344) when backend is healthy
        mock_backend = _MockImageBackend()
        assert isinstance(mock_backend, ImageBackendPlugin)
        proj_dir = tmp_path / "gen_proj"
        attached = await slot_plugin.resolve_media(
            {
                "job_id": "job_gen",
                "project_dir": proj_dir,
                "plan": base_plan,
                "runtime": runtime,
                "store": runtime.store,
                "character_id": runtime.character["id"],
                "generate_images": True,
                "image_backend": mock_backend,
                "supported_templates": ["SocialThreadCard"],
            }
        )
        assert attached["skipped"] is False
        assert len(attached["attachments"]) == 1
        rel_path = attached["attachments"][0]["rel_path"]
        assert rel_path.startswith("uploads/")
        assert (proj_dir / "public" / rel_path).is_file()
        assert mock_backend.requests[0].size == "768x1344"

    asyncio.run(scenario())


def test_filesystem_audio_pack_load_symlink_guard_and_fallback(tmp_path):
    assets_root = tmp_path / "assets_root"
    pack_dir = assets_root / "assets" / "bgm" / "default"
    pack_dir.mkdir(parents=True)
    wav_bytes = _make_wav_bytes(0.6, sample_rate=24000)
    (pack_dir / "custom_bgm.wav").write_bytes(wav_bytes)
    (pack_dir / "custom_pop.wav").write_bytes(wav_bytes)
    (pack_dir / "pack.json").write_text(
        json.dumps({"name": "Default Custom Pack", "bgm": "custom_bgm.wav", "sfx": {"pop": "custom_pop.wav"}}),
        encoding="utf-8",
    )

    plugin = FilesystemAudioPackPlugin(assets_root=assets_root)
    resolved = plugin.resolve_pack("default")
    assert resolved is not None
    assert resolved["bgm_path"] == (pack_dir / "custom_bgm.wav").resolve()
    assert resolved["sfx_paths"]["pop"] == (pack_dir / "custom_pop.wav").resolve()
    assert len(plugin.list_tracks()) == 1

    # Fallback when pack missing
    bgm_rel, sfx_map = prepare_bgm_and_sfx_kit(tmp_path / "empty_assets", tmp_path / "out_fallback", duration_seconds=4.0)
    assert bgm_rel == "audio/bgm.wav"
    assert (tmp_path / "out_fallback" / "bgm.wav").is_file()
    assert set(sfx_map) == {"transition", "whoosh", "pop", "chime", "chapter_hit"}

    # Custom pack load copies pack BGM & SFX
    out_custom = tmp_path / "out_custom"
    bgm_rel2, sfx_map2 = prepare_bgm_and_sfx_kit(assets_root, out_custom, duration_seconds=4.0, pack_id="default")
    assert bgm_rel2 == "audio/bgm.wav"
    assert (out_custom / "bgm.wav").read_bytes() == wav_bytes
    assert (out_custom / "pop.wav").read_bytes() == wav_bytes
    assert set(sfx_map2) == {"transition", "whoosh", "pop", "chime", "chapter_hit"}

    # Symlink rejection when supported by OS
    outside_wav = tmp_path / "outside.wav"
    outside_wav.write_bytes(wav_bytes)
    sym_dir = assets_root / "assets" / "bgm" / "symlinked"
    sym_dir.mkdir(parents=True)
    (sym_dir / "pack.json").write_text(json.dumps({"bgm": "link.wav"}), encoding="utf-8")
    try:
        os.symlink(outside_wav, sym_dir / "link.wav")
    except (OSError, NotImplementedError):
        pytest.skip("OS does not permit creating symlinks without elevated privileges")
    assert plugin.resolve_pack("symlinked") is None


def test_observation_public_source_isolation_and_runtime_plugin_wiring(settings, tmp_path):
    app = create_app(settings, adapter=ControlledPlatform())
    headers = {"Authorization": "Bearer " + settings.admin_token}
    runtime = app.state.runtime
    char_id = runtime.character["id"]

    # Runtime plugin hub exposes all video domains and templates
    with TestClient(app, headers=headers) as client:
        login_res = client.post("/api/v1/system/auth/login", json={"token": settings.admin_token})
        assert login_res.status_code == 200
        plugins_resp = client.get("/api/v1/system/plugins").raise_for_status().json()
        by_domain: dict[str, set[str]] = {}
        for item in plugins_resp["plugins"]:
            by_domain.setdefault(item["domain"], set()).add(item["id"])
        assert {"title_card", "social_thread_card", "update_spotlight"} <= by_domain["video_template"]
        assert "visual_director_slot" in by_domain["video_media_slot"]
        assert "filesystem_audio_pack" in by_domain["video_audio_pack"]

        # Drop public & owner observations and test promote-video with source_kind="observation"
        pub_drop = client.post(
            "/api/v1/agent/observations/drop",
            json={
                "title": "开源视频插件体系发布",
                "plain_fact": "Tuber Studio 完成视频模板插件化并支持 9:16 竖屏。",
                "scope": "public",
                "surface_policy": "digest_only",
            },
        ).raise_for_status().json()
        pub_obs_id = pub_drop["item"]["id"]

        owner_drop = client.post(
            "/api/v1/agent/observations/drop",
            json={
                "title": "主人私有待办",
                "plain_fact": "私人日程安排不对外。",
                "scope": "owner",
                "surface_policy": "silent_store",
            },
        ).raise_for_status().json()
        owner_obs_id = owner_drop["item"]["id"]

        # Owner observation must be rejected by promote-video
        assert (
            client.post(
                "/api/v1/agent/digest/2026-12-15/promote-video",
                json={"observation_id": owner_obs_id, "source_kind": "observation"},
            ).status_code
            == 403
        )

        promoted = client.post(
            "/api/v1/agent/digest/2026-12-15/promote-video",
            json={"observation_id": pub_obs_id, "source_kind": "observation"},
        ).raise_for_status().json()
        assert promoted["source_ref"]["kind"] == "observation"
        assert promoted["source_ref"]["scope"] == "public"

        # PublicSourceRef(kind="observation") passes when public, rejects owner:/dm: & scope!="public"
        valid_plan = {
            "title": "观察源测试",
            "summary": "基于公开观察生成脚本。",
            "tags": ["观察"],
            "scenes": [{"scene_id": "s1", "template": "SocialThreadCard", "heading": "公开观察", "lines": [{"text": "这是一条公开观察记录。"}]}],
            "sources": [promoted["source_ref"]],
        }
        validated = assert_public_video_sources(
            valid_plan, store=runtime.store, unified_memory=runtime.unified_memory, character_id=char_id
        )
        assert validated.sources[0].kind == "observation"
        # Renaming a reference does not turn a private observation into a public one.
        with pytest.raises(ValueError, match="观察来源"):
            assert_public_video_sources(
                valid_plan | {"sources": [{"source_id": f"obs:{owner_obs_id}", "kind": "operator_topic"}]},
                store=runtime.store, character_id=char_id,
            )
        from tuber_studio.persona.memory.observations import ObservationLedger

        ObservationLedger(runtime.store).archive(pub_obs_id)
        with pytest.raises(ValueError, match="观察来源"):
            assert_public_video_sources(valid_plan, store=runtime.store, character_id=char_id)

        with pytest.raises(ValidationError):
            assert_public_video_sources(
                {**valid_plan, "sources": [{"source_id": "obs:1", "kind": "observation", "scope": "owner", "title": "bad"}]}
            )
        with pytest.raises(ValueError, match="私"):
            assert_public_video_sources(
                {**valid_plan, "sources": [{"source_id": "dm:obs_leak", "kind": "observation", "scope": "public", "title": "bad"}]}
            )
