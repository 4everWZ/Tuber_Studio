"""Tests for Phase 5 Remotion upgrades: 27B Responses vision QC, anti-collapse guard, keyframe reuse, and render optimization."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import struct
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import httpx
from PIL import Image

from tests.support.operations_helpers import ControlledPlatform
from tuber_studio.agent.skills.remotion_audio_qc import run_vlm_visual_review
from tuber_studio.agent.skills.remotion_planner import normalize_cinematic_scene_defaults
from tuber_studio.agent.skills.remotion_recap import OperationsRecapBrief, recap_plan_fields
from tuber_studio.agent.skills.remotion_video import (
    DEFAULT_VIDEO_PRODUCTION_POLICY,
    RemotionVideoSkill,
    RenderRemotionVideoArgs,
    plan_video_script,
)
from tuber_studio.app import create_app
from tuber_studio.infra.inference.api_providers import APIProvider, create_llm


def _make_png_bytes(color: tuple[int, int, int] = (14, 165, 233), size: tuple[int, int] = (48, 32)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _make_wav_bytes(duration_seconds: float = 0.45, sample_rate: int = 16000) -> bytes:
    nframes = max(160, int(round(duration_seconds * sample_rate)))
    pcm = b"".join(
        struct.pack("<h", int(3200 * math.sin(2.0 * math.pi * 440.0 * i / sample_rate)))
        for i in range(nframes)
    )
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setparams((1, 2, sample_rate, 0, "NONE", "not compressed"))
        wf.writeframes(pcm)
    return buf.getvalue()


def _seed_watched_material(
    runtime, *, bvid: str, creator: str, title: str, png_bytes: bytes, include_cover: bool = True
) -> None:
    browsing_dir = runtime.settings.runtime / "browsing"
    browsing_dir.mkdir(parents=True, exist_ok=True)
    mat_id = f"{bvid.lower()}_mat".encode().hex()[:32]
    frames = []
    if include_cover:
        frames.append(
            {
                "id": "cover_frame",
                "kind": "cover",
                "mime_type": "image/png",
                "image_base64": base64.b64encode(_make_png_bytes((200, 50, 50))).decode("ascii"),
            }
        )
    frames.append(
        {
            "id": "frame_01",
            "kind": "stream",
            "actual_time": 12.5,
            "width": 48,
            "height": 32,
            "mime_type": "image/png",
            "image_base64": base64.b64encode(png_bytes).decode("ascii"),
        }
    )
    payload = {
        "metadata": {
            "bvid": bvid,
            "title": title,
            "owner": {"name": creator},
        },
        "parts": [],
        "visual_frames": frames,
    }
    rel_path = f"browsing/{mat_id}.json"
    (runtime.settings.runtime / rel_path).write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    now = time.time()
    with runtime.store.db:
        runtime.store.execute(
            "INSERT OR REPLACE INTO browsing_materials(id,bvid,path,bytes,expires_at,created_at) VALUES(?,?,?,?,?,?)",
            (mat_id, bvid, rel_path, 1024, now + 3600.0, now),
        )


async def test_visual_review_respects_the_configured_image_transport(settings, tmp_path, monkeypatch):
    sheet = tmp_path / "contact_sheet.png"
    sheet.write_bytes(_make_png_bytes())
    seen = []

    def handler(request):
        path = request.url.path
        seen.append(path)
        if path == "/llm/v1/models":
            return httpx.Response(200, json={"data": [{
                "id": settings.data["omni"]["responses_model"], "max_model_len": 8192,
                "reasoning_efforts": ["high"],
            }]})
        if path == "/llm/v1/responses/prompt_tokens":
            return httpx.Response(200, json={"count": 120})
        assert path == "/llm/v1/responses"
        assert json.loads(request.content)["reasoning"]["effort"] == "high"
        return httpx.Response(200, json={
            "id": "response", "status": "completed", "usage": {"input_tokens": 120, "output_tokens": 32},
            "output": [{"type": "message", "status": "completed", "content": [
                {"type": "output_text", "text": json.dumps({"overall_score": 91, "scenes": []})},
            ]}],
        })

    monkeypatch.setattr("tuber_studio.infra.inference.http_api.inference_transport",
                        lambda _: httpx.MockTransport(handler))
    settings.data["omni"]["base_url"] = "https://gateway.example/v1"
    provider = create_llm(settings)
    try:
        result = await run_vlm_visual_review(SimpleNamespace(vision_llm=provider), sheet, [], {"scenes": []})
        assert result["reviewed"] and result["overall_score"] == 91
        assert provider.last_usage["prompt_tokens"] == 120
        assert seen == ["/llm/v1/models", "/llm/v1/responses/prompt_tokens", "/llm/v1/responses"]
    finally:
        await provider.close()


def test_vlm_visual_review_routes_through_responses_input_image_never_chat_completions(settings, tmp_path):
    async def scenario():
        runtime = create_app(settings, adapter=ControlledPlatform()).state.runtime
        sheet_path = tmp_path / "contact_sheet.png"
        sheet_path.write_bytes(_make_png_bytes())
        seen_requests: list[tuple[str, dict]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen_requests.append((request.url.path, body))
            assert request.url.path.endswith("/responses"), (
                f"must not hit chat/completions: {request.url.path}"
            )
            return httpx.Response(
                200,
                json={
                    "id": "resp_vlm_1",
                    "status": "completed",
                    "usage": {"input_tokens": 120, "output_tokens": 64},
                    "output": [
                        {
                            "type": "message",
                            "status": "completed",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": json.dumps(
                                        {
                                            "overall_score": 91,
                                            "monotony_risk": "low",
                                            "layout_issues": [],
                                            "suggestions": ["版式节奏清晰"],
                                            "scenes": [
                                                {"scene_index": 1, "verdict": "pass", "note": "首屏对比明确"}
                                            ],
                                        }
                                    ),
                                }
                            ],
                        }
                    ],
                },
            )

        # Even an APIProvider with background=False must route through Responses input_image, not chat/completions.
        api = APIProvider(
            {
                "base_url": "http://127.0.0.1:8000/llm/v1",
                "model": "ukisai/Swift-1.5-Qwen3.8-27b-INT4",
                "context_tokens": 32768,
                "native_context_tokens": 32768,
            },
            "test-key",
            background=False,
        )
        api.client = httpx.AsyncClient(
            base_url="http://127.0.0.1:8000/llm/v1", transport=httpx.MockTransport(handler)
        )
        runtime.vision_llm = api
        try:
            result = await run_vlm_visual_review(
                runtime,
                sheet_path,
                [{"scene_index": 1, "template": "TitleCard", "heading": "测试"}],
                {"scenes": [{"template": "TitleCard", "theme": "cinema"}]},
            )
        finally:
            await api.client.aclose()

        assert result["ok"] is True
        assert result["reviewed"] is True
        assert result["overall_score"] == 91
        assert len(seen_requests) == 1
        req_path, req_body = seen_requests[0]
        assert req_path == "/llm/v1/responses"
        assert req_body["thinking_token_budget"] >= 256
        user_items = [m for m in req_body["input"] if m["role"] == "user"][0]["content"]
        assert any(
            part.get("type") == "input_image"
            and part.get("image_url", "").startswith("data:image/png;base64,")
            for part in user_items
        )
        assert any(part.get("type") == "input_text" for part in user_items)

    asyncio.run(scenario())


def test_anti_collapse_guard_prevents_titlecard_flood_and_adjacent_dups():
    # 1. Exact workstation failure shape: 5 TitleCard + 1 KineticStatement
    collapsed = {
        "video_mode": "commentary",
        "scenes": [
            {
                "scene_id": f"s{i}",
                "template": "TitleCard" if i < 6 else "KineticStatement",
                "heading": f"镜 {i}",
                "lines": [{"text": f"台词 {i}"}],
            }
            for i in range(1, 7)
        ],
    }
    fixed = normalize_cinematic_scene_defaults(collapsed)
    tpls = [sc["template"] for sc in fixed["scenes"]]
    assert tpls[0] == "TitleCard"
    assert tpls.count("TitleCard") == 1
    assert all(a != b for a, b in zip(tpls, tpls[1:])), f"adjacent dup in {tpls}"
    assert len(set(tpls)) >= 4

    # 2. Alternating 2-template oscillation across 6 scenes must expand to >=4 distinct templates
    oscillating = {
        "video_mode": "commentary",
        "scenes": [
            {"scene_id": f"s{i}", "template": t, "heading": f"镜 {i}", "lines": [{"text": f"台词 {i}"}]}
            for i, t in enumerate(
                (
                    "TitleCard",
                    "QuoteSpotlight",
                    "MemeCutaway",
                    "QuoteSpotlight",
                    "MemeCutaway",
                    "QuoteSpotlight",
                ),
                start=1,
            )
        ],
    }
    expanded = normalize_cinematic_scene_defaults(oscillating)
    exp_tpls = [sc["template"] for sc in expanded["scenes"]]
    assert exp_tpls.count("TitleCard") == 1 and exp_tpls[0] == "TitleCard"
    assert all(a != b for a, b in zip(exp_tpls, exp_tpls[1:]))
    assert len(set(exp_tpls)) >= 4

    # 3. Non-editorial recap_plan_fields with 4 highlights + reflection (>= 7 scenes) avoids adjacent QuoteSpotlights and reaches >=4 distinct templates
    sources = [
        {
            "source_id": f"public-reply:{i}",
            "kind": "public_comment",
            "title": f"来源 {i}",
            "url": f"https://example.com/{i}",
        }
        for i in range(1, 5)
    ]
    highlights = [
        {"title": f"看点 {i}", "text": f"摘录 {i}", "source_id": f"public-reply:{i}"} for i in range(1, 5)
    ]
    brief = OperationsRecapBrief.model_validate(
        {
            "title": "多高亮复盘",
            "period_label": "11月21日至11月27日",
            "watched_videos": 6,
            "public_comments": 4,
            "public_dynamics": 1,
            "sources": sources,
            "highlights": highlights,
            "reflection": "继续打磨节奏。",
        }
    )
    recap_tpls = [sc.template for sc in recap_plan_fields(brief)["scenes"]]
    assert recap_tpls[0] == "TitleCard" and recap_tpls.count("TitleCard") == 1
    assert all(a != b for a, b in zip(recap_tpls, recap_tpls[1:])), f"adjacent dup in {recap_tpls}"
    assert len(set(recap_tpls)) >= 4


def test_safe_watched_video_keyframe_reuse_and_privacy_isolation(settings, tmp_path):
    async def scenario():
        runtime = create_app(settings, adapter=ControlledPlatform()).state.runtime
        char_id = str(runtime.character["id"])
        skill = RemotionVideoSkill(runtime, runtime.store, renders_root=tmp_path / "renders")

        public_bv = "BV1ab411c7mD"
        leaked_bv = "BV1cd411c7mE"
        good_png = _make_png_bytes((34, 197, 94))
        secret_png = _make_png_bytes((220, 38, 38))

        runtime.unified_memory.add_memory("主人私有银行卡密钥不可外泄", scope="owner", character_id=char_id)
        _seed_watched_material(
            runtime, bvid=public_bv, creator="公开科普君", title="代码流拆解教程", png_bytes=good_png
        )
        _seed_watched_material(
            runtime,
            bvid=leaked_bv,
            creator="主人私有银行卡密钥不可外泄",
            title="不应泄漏",
            png_bytes=secret_png,
        )

        res = await plan_video_script(
            skill,
            {
                "topic": "看片学习心得",
                "video_mode": "watched_roundup",
                "candidate_bvids": [public_bv, leaked_bv],
                "max_scenes": 4,
            },
        )
        assert res["ok"] is True
        scenes = res["plan"]["scenes"]
        bound = [sc for sc in scenes if sc["visual_props"].get("uploaded_image_file")]
        assert bound, "expected verified watched keyframe to populate UIShowcase/QuoteSpotlight"
        for sc in bound:
            assert sc["template"] in {"UIShowcase", "QuoteSpotlight"}
            assert "公开科普君" in sc["visual_props"]["citation_label"]
            assert public_bv in sc["visual_props"]["citation_label"]
            staged = (
                Path(skill.get_job(res["job_id"])["project_dir"])
                / "public"
                / sc["visual_props"]["uploaded_image_file"]
            )
            assert staged.is_file()
            assert staged.read_bytes() == good_png  # cover frame and private entry were skipped

        assert "主人私有银行卡密钥" not in json.dumps(res["plan"], ensure_ascii=False)

        # Also verify plan_operations_recap reuses watched-video stills for UIShowcase/QuoteSpotlight while skipping pending_review
        recap_bv = "BV1ef411c7mF"
        recap_png = _make_png_bytes((16, 185, 129))
        _seed_watched_material(
            runtime, bvid=recap_bv, creator="复盘UP主", title="周记原片", png_bytes=recap_png
        )
        recap_brief = {
            "title": "周记测试",
            "period_label": "11月21日至11月27日",
            "watched_videos": 2,
            "public_comments": 1,
            "public_dynamics": 0,
            "editorial_items": [
                {
                    "source_id": f"video:{recap_bv}",
                    "kind": "watched_video",
                    "status": "watched",
                    "title": "周记原片",
                    "creator": "复盘UP主",
                    "bvid": recap_bv,
                    "url": f"https://www.bilibili.com/video/{recap_bv}",
                    "excerpt": "原片片段字幕说明。",
                    "excerpt_kind": "subtitle",
                    "excerpt_url": f"https://www.bilibili.com/video/{recap_bv}?p=1&t=5",
                },
                {
                    "source_id": "public-reply:9001",
                    "kind": "public_reply",
                    "status": "public_visible",
                    "title": "评论区关于画面留白的讨论",
                    "excerpt": "先把主界面让出来，信息反而好读。",
                    "target_excerpt": "每次截图太满就看不清重点。",
                    "url": f"https://www.bilibili.com/video/{recap_bv}/#reply9001",
                    "target_url": f"https://www.bilibili.com/video/{recap_bv}/#reply9000",
                    "target_author": "路人甲",
                },
                {
                    "source_id": "draft:1",
                    "kind": "pending_dynamic",
                    "status": "pending_review",
                    "title": "待审核草稿",
                    "excerpt": "内部草稿不可泄露。",
                },
            ],
            "editorial": {
                "title": "周记静帧复用",
                "opening": (
                    "这周看了一部很有意思的视频，也顺便整理了几个画面重点，大家一起来看看效果如何。"
                    "如果画面里本来就有干净清晰的界面示范，直接把公开确认过的原片静帧引用进来，节奏和说服力都会明显更好，"
                    "观众也能一下子明白我们到底在对比哪一块细节。"
                ),
                "passages": [
                    {
                        "source_id": f"video:{recap_bv}",
                        "section": "deep_dive",
                        "chapter_title": "看片拆解",
                        "template_hint": "UIShowcase",
                        "key_points": ["焦点一", "焦点二"],
                        "narration": (
                            "先看原片里的第一处界面细节，这里把关键状态放在最显眼的位置，观众一眼就能跟上节奏，"
                            "我自己做片子也会参考这种清晰排版，把无关装饰尽量让位给真正承载信息的区域，让视线顺着重点走。"
                            "这样哪怕画面信息密度比较高，也不会让人觉得眼花缭乱。"
                        ),
                    },
                    {
                        "source_id": "public-reply:9001",
                        "section": "deep_dive",
                        "chapter_title": "评论区接话",
                        "template_hint": "QuoteSpotlight",
                        "key_points": ["主界面留白", "重点好读"],
                        "narration": (
                            "评论区也有朋友聊到截图太满反而看不清重点的问题，我顺手回了一句，先把主界面让出来其实信息最好读。"
                            "很多时候不是材料不够多，而是每块内容都在抢注意力，留出呼吸空间反而更耐看，节奏也自然稳下来了。"
                        ),
                    },
                    {
                        "source_id": "draft:1",
                        "section": "side_cut",
                        "chapter_title": "顺带待审",
                        "template_hint": "QuoteSpotlight",
                        "key_points": ["待审核"],
                        "narration": (
                            "另外还有一条还在审核夹里打磨的草稿思路，等后续确认清楚再正式搬上台面跟大家慢慢聊，"
                            "现阶段先只放一个选题方向占位，未核实的细节不会提前抖出去。"
                        ),
                    },
                ],
                "closing": (
                    "今天就聊到这儿，欢迎在评论区留言告诉我你最想看哪一段的后续拆解，咱们下期继续接着聊，记得三连支持一下呀。"
                ),
            },
        }
        recap_res = skill.plan_operations_recap(recap_brief, job_key="recap-kf-reuse")
        recap_scenes = recap_res["plan"]["scenes"]
        ui_scene = next(sc for sc in recap_scenes if sc["template"] == "UIShowcase")
        assert ui_scene["visual_props"]["uploaded_image_file"]
        assert "复盘UP主" in ui_scene["visual_props"]["citation_label"]
        assert recap_bv in ui_scene["visual_props"]["citation_label"]
        pending_scene = next(sc for sc in recap_scenes if sc["heading"] == "待审核草稿")
        assert not pending_scene["visual_props"].get("uploaded_image_file")

    asyncio.run(scenario())


def test_render_speed_optimization_concurrency_jpeg_and_720p_preview(settings, tmp_path):
    async def scenario():
        runtime = create_app(settings, adapter=ControlledPlatform()).state.runtime
        recorded_cmds: list[list[str]] = []

        async def fake_runner(cmd, _cwd, _timeout):
            recorded_cmds.append(list(cmd))
            Path(cmd[cmd.index("render") + 2]).write_bytes(b"\x00\x00\x00\x18ftypmp42")
            return 0, "", ""

        skill = RemotionVideoSkill(
            runtime,
            runtime.store,
            renders_root=tmp_path / "renders",
            tts_fn=lambda *_: _make_wav_bytes(),
            subprocess_runner=fake_runner,
            ffprobe_runner=lambda path, duration: {
                "has_video": True,
                "has_audio": True,
                "duration_seconds": duration,
                "width": 1280 if "preview_720p" in str(path) else 1920,
                "height": 720 if "preview_720p" in str(path) else 1080,
            },
        )
        assert (
            RenderRemotionVideoArgs(job_id="j1").concurrency
            == DEFAULT_VIDEO_PRODUCTION_POLICY["max_render_concurrency"]
            == 4
        )

        planned = await plan_video_script(skill, {"topic": "渲染参数与预览预设测试", "max_scenes": 3})
        job_id = planned["job_id"]
        gen = await skill.generate_remotion_project({"job_id": job_id, "tts_mode": "dry_run"})
        proj_dir = Path(gen["project_dir"])

        # 1. Fast 720p preview render uses 1280x720 temporary props without overwriting 1080p props.json
        preview_res = await skill.render_remotion_video({"job_id": job_id, "preset": "preview_720p"})
        assert preview_res["ok"] is True
        assert preview_res["qc_report"]["preset"] == "preview_720p"
        assert (preview_res["qc_report"]["width"], preview_res["qc_report"]["height"]) == (1280, 720)
        assert json.loads((proj_dir / "props.json").read_text(encoding="utf-8"))["width"] == 1920
        assert json.loads((proj_dir / "props.preview_720p.json").read_text(encoding="utf-8"))["width"] == 1280
        assert "--concurrency=4" in recorded_cmds[-1]
        assert "--image-format=jpeg" in recorded_cmds[-1]
        assert "--jpeg-quality=88" in recorded_cmds[-1]

        # 2. Default final 1080p render remains intact with concurrency=4 and JPEG quality=88
        final_res = await skill.render_remotion_video({"job_id": job_id})
        assert final_res["ok"] is True
        assert final_res["qc_report"]["preset"] == "final"
        assert (final_res["qc_report"]["width"], final_res["qc_report"]["height"]) == (1920, 1080)
        assert "--concurrency=4" in recorded_cmds[-1]
        assert "--image-format=jpeg" in recorded_cmds[-1]
        assert "--jpeg-quality=88" in recorded_cmds[-1]

        # 3. Transparent composition omits JPEG flags
        await skill.render_remotion_video({"job_id": job_id, "transparent": True})
        assert "--image-format=jpeg" not in recorded_cmds[-1]
        assert "--jpeg-quality=88" not in recorded_cmds[-1]

    asyncio.run(scenario())
