"""Tests for MemeSourcePlugin architecture, VLM pragmatic retagging, local_pack, github_tree, and routes."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import zipfile

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from tuber_studio.app import create_app
from tuber_studio.core.meme_plugins import MemeCandidate, MemeSourcePlugin
from tuber_studio.core.plugins import PluginMeta, PluginRegistry
from tuber_studio.infra.media.cache import MediaCache
from tuber_studio.persona.assets.harvester import (
    MemeHarvester,
    parse_public_https_url,
    retag_existing_gallery,
)
from tuber_studio.persona.assets.harvester.vlm_screener import _sample_frames_bounded, classify_meme_with_vlm
from tuber_studio.persona.assets.memes import MemeCatalog


def _make_png(width=128, height=128, color=(30, 120, 220), *, pattern: int = 0) -> bytes:
    img = Image.new("RGB", (width, height), color)
    draw = ImageDraw.Draw(img)
    draw.rectangle([16 + pattern * 6, 16, width - 16, height - 16], fill=(245, 220, 140))
    draw.ellipse([32, 32 + pattern * 4, width - 32, height - 32], fill=(60, 90, 180))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_animation_retag_samples_past_intro():
    images = [Image.new("RGB", (100, 100), (i * 5, 0, 0)) for i in range(40)]
    buffer = io.BytesIO()
    images[0].save(buffer, format="GIF", save_all=True, append_images=images[1:], duration=100)
    frames = _sample_frames_bounded(buffer.getvalue(), max_frames=3)
    assert [f["time_ms"] for f in frames] == [0, 1900, 3900]
    assert Image.open(io.BytesIO(frames[-1]["image"])).getpixel((50, 50))[0] > 180


async def test_animation_requires_vision_to_observe_motion(settings):
    class SingleFrameVision:
        def capabilities(self):
            return {"max_frames": 1}

        async def classify_meme_pragmatic(self, frames, **kwargs):
            pytest.fail("one-frame vision must not overwrite motion labels")

    result, error = await classify_meme_with_vlm(
        SingleFrameVision(), (settings.root / "assets/whale/cheerful.gif").read_bytes(), animated=True,
    )
    assert result is None and "多帧" in error


class _FakeInspector:
    async def inspect(self, content, *, mime=None):
        with Image.open(io.BytesIO(content)) as img:
            fmt = (img.format or "").upper()
            ext_map = {"PNG": ("image/png", "png"), "JPEG": ("image/jpeg", "jpg"), "GIF": ("image/gif", "gif"), "WEBP": ("image/webp", "webp")}
            if fmt not in ext_map:
                raise ValueError("unsupported")
            actual_mime, ext = ext_map[fmt]
            frames = getattr(img, "n_frames", 1)
            return {
                "mime_type": actual_mime,
                "extension": ext,
                "width": img.width,
                "height": img.height,
                "frames": frames,
                "animated": frames > 1,
            }


class _PragmaticVision:
    def __init__(self, *, fail_on_call: int | None = None):
        self.calls: list[str] = []
        self.fail_on_call = fail_on_call

    def capabilities(self):
        return {"images": True, "max_frames": 3, "max_pixels": 1024 * 1024, "max_bytes": 1024 * 1024}

    async def classify_meme_image(self, frames, *, context_hint="", character=None):
        self.calls.append(context_hint)
        if self.fail_on_call is not None and len(self.calls) == self.fail_on_call:
            raise RuntimeError("transient VLM failure")
        return {
            "matches_character": False,
            "clean_ok": True,
            "confidence": 0.93,
            "title": "VLM摸鱼图",
            "emotions": ["idle", "cheerful"],
            "tags": ["摸鱼", "可爱"],
            "description": "角色摊平摸鱼",
            "caption_text": "今天也是摸鱼的一天",
            "usage_triggers": ["想偷懒不想干活时", "周一刚开工想摆烂时", "回复催更评论时"],
            "meme_style": "text_macro",
            "usage_scope": "all_channels",
            "action_description": "由站立变为放松",
            "emotion_progression": "从忙碌到轻松",
            "interaction_direction": "自我调侃，向对方示意",
            "relationship_context": "熟悉的同事",
        }


def _setup(settings, store, *, vision=None, http_client_factory=None):
    catalog = MemeCatalog(settings, store)
    catalog.inspector = _FakeInspector()
    harvester = MemeHarvester(
        settings, store, catalog=catalog, visual_provider=vision, http_client_factory=http_client_factory
    )
    cache = MediaCache(settings, store, meme_inbox_evicted_callback=harvester.on_cache_evicted)
    harvester.cache = cache
    return catalog, harvester


def test_runtime_wires_all_builtin_meme_source_plugins(settings):
    class Platform:
        async def close(self):
            pass

    app = create_app(settings, Platform())
    reg = app.state.runtime.plugins.get_registry("meme_source")
    assert reg is not None
    ids = {meta.id for meta in reg.list_meta()}
    assert ids == {"local_pack", "github_tree", "remote_manifest", "bilibili_creator", "bilibili_comments"}
    for pid in ids:
        assert isinstance(reg.get(pid), MemeSourcePlugin)


async def test_local_pack_plugin_directory_zip_security_and_tag_modes(settings, store, tmp_path):
    vision = _PragmaticVision()
    catalog, harvester = _setup(settings, store, vision=vision)

    # 1. Directory pack with noisy source tags -> default tag_mode="vlm_overwrite" discards noisy tags
    pack_dir = tmp_path / "pack"
    (pack_dir / "nested").mkdir(parents=True)
    img1 = _make_png(color=(10, 80, 200), pattern=1)
    img2 = _make_png(color=(200, 60, 40), pattern=2)
    (pack_dir / "nested" / "meme1.png").write_bytes(img1)
    (pack_dir / "manifest.json").write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "path": "nested/meme1.png",
                        "title": "NOISY_RAW_TITLE_001",
                        "tags": ["spam_raw_tag", "noise_tag"],
                        "description": "noisy raw description",
                        "author": "社区画师A",
                        "source": "https://example.com/original/meme1.png",
                        "revision": "release-v1",
                        "usage_scope": "interaction_only",
                        "license": {"name": "CC-BY-4.0", "url": "https://creativecommons.org/licenses/by/4.0/"},
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    res = await harvester.import_local_pack(path=pack_dir, auto_approve=True)
    assert res["processed"] == 1 and res["accepted"] == 1
    assets = catalog.list("whale")
    assert len(assets) == 1
    assert assets[0]["source"]["kind"] == "local_pack"
    assert assets[0]["source"]["author"] == "社区画师A"
    assert assets[0]["source"]["url"] == "https://example.com/original/meme1.png"
    assert assets[0]["source"]["revision"] == "release-v1"
    assert assets[0]["usage_scope"] == "interaction_only"
    assert assets[0]["action_description"] == "由站立变为放松"
    assert assets[0]["license"]["name"] == "CC-BY-4.0"
    assert assets[0]["title"] == "VLM摸鱼图"
    assert "spam_raw_tag" not in assets[0]["tags"]
    assert assets[0]["caption_text"] == "今天也是摸鱼的一天"
    assert len(assets[0]["usage_triggers"]) == 3
    assert assets[0]["meme_style"] == "text_macro"
    # vlm_overwrite must NOT pass noisy source tags to VLM
    assert "spam_raw_tag" not in vision.calls[0]

    # 2. vlm_enrich passes source tags as context and merges them
    cand_enrich = MemeCandidate(
        source_plugin_id="local_pack",
        external_ref="local_pack:enrich.png",
        title="基础名",
        raw_tags=["原标签"],
        description="原图说明",
        author="画师B",
        license_name="CC0",
        tag_mode="vlm_enrich",
    )
    enrich_res = await harvester.ingest_candidate(cand_enrich, img2, auto_approve=True)
    assert enrich_res["outcome"] == "registered"
    assert "原标签" in enrich_res["asset"]["tags"]
    assert "原标签" in vision.calls[-1]

    # 3. Zip-slip rejection
    plugin = harvester.source_registry.get("local_pack")
    evil_zip = _make_zip_bytes({"../../evil.png": img1})
    with pytest.raises(ValueError, match="路径"):
        await plugin.pull({"zip_bytes": evil_zip})

    # 4. Symlink rejection in local directory
    sym_dir = tmp_path / "sym_pack"
    sym_dir.mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(img2)
    try:
        (sym_dir / "link.png").symlink_to(outside)
    except OSError:
        pytest.skip("本机无 symlink 权限")
    with pytest.raises(ValueError, match="链接"):
        await plugin.pull({"path": str(sym_dir)})


async def test_github_tree_recursive_nested_subdirs_and_tree_sha_cursor(settings, store, monkeypatch):
    img_nested = _make_png(color=(40, 180, 90), pattern=3)

    async def fake_dns(url):
        return url.host, "93.184.215.14"

    monkeypatch.setattr("tuber_studio.persona.assets.meme_harvester.public_https_address", fake_dns)
    state = {"tree_sha": "tree_sha_v1", "tree_calls": 0}

    def handler(request: httpx.Request):
        host = request.headers.get("host", "")
        path = request.url.path
        if host == "api.github.com" and path == "/repos/org/memes/git/trees/main":
            state["tree_calls"] += 1
            return httpx.Response(
                200,
                headers={"ETag": f'"{state["tree_sha"]}"'},
                json={
                    "sha": state["tree_sha"],
                    "truncated": False,
                    "tree": [
                        {"path": "packs/sub/deep/wave.png", "type": "blob", "sha": "blob_sha_1", "size": len(img_nested)},
                        {"path": "packs/README.md", "type": "blob", "sha": "readme_sha", "size": 50},
                        {"path": "other/ignored.png", "type": "blob", "sha": "other_sha", "size": 100},
                    ],
                },
            )
        if host == "raw.githubusercontent.com" and path == "/org/memes/main/packs/sub/deep/wave.png":
            return httpx.Response(200, content=img_nested)
        return httpx.Response(404)

    vision = _PragmaticVision()
    catalog, harvester = _setup(
        settings,
        store,
        vision=vision,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(ValueError):
        parse_public_https_url("http://github.com/org/memes/tree/main/packs")

    sub = harvester.add_source(
        {
            "kind": "remote_feed",
            "target_kind": "github_dir",
            "name": "NestedGitHubPack",
            "license_name": "样本许可",
            "url": "https://github.com/org/memes/tree/main/packs",
            "auto_approve": True,
        }
    )
    res1 = await harvester.sync_source(sub["source_id"])
    assert res1["status"] == "ok" and res1["accepted"] == 1
    assert len(catalog.list("whale")) == 1

    # Second sync with same tree_sha -> not_modified without re-downloading image
    res2 = await harvester.sync_source(sub["source_id"])
    assert res2["status"] == "not_modified" and res2["processed"] == 0


async def test_ingest_candidate_external_channel_and_resumable_retag_and_fault_isolation(settings, store):
    vision = _PragmaticVision(fail_on_call=2)
    catalog, harvester = _setup(settings, store, vision=vision)

    # 1. Unified Push entrypoint for future QQ/WeChat channel plugin -> external_channel_ingest
    img_qq = _make_png(color=(120, 40, 200), pattern=4)
    qq_cand = MemeCandidate(
        source_plugin_id="qq_group",
        external_ref="qq:msg_12345",
        author="群友甲",
        author_id="qq_999",
        license_name="QQ群表情拾取",
        usage_scope="interaction_only",
    )
    qq_res = await harvester.ingest_candidate(qq_cand, img_qq)
    assert qq_res["outcome"] == "inbox"
    assert qq_res["item"]["source"]["kind"] == "external_channel_ingest"
    assert qq_res["item"]["usage_scope"] == "interaction_only"

    # 2. Legacy gallery items missing usage_triggers -> resumable batch retag
    legacy_1 = await catalog.register(
        "whale",
        _make_png(color=(180, 30, 30), pattern=1),
        title="旧名1",
        emotions=["idle"],
        source={"kind": "user_upload", "author": "op"},
        license={"name": "local"},
        tags=["旧标签1"],
    )
    legacy_2 = await catalog.register(
        "whale",
        _make_png(color=(30, 180, 180), pattern=2),
        title="旧名2",
        emotions=["idle"],
        source={"kind": "user_upload", "author": "op"},
        license={"name": "local"},
        tags=["旧标签2"],
    )
    catalog.label(legacy_1["asset_id"], {"description": "人工描述", "interaction_direction": "接受邀请"})
    # First batch (fail_on_call=2 failed on 2nd VLM call total -> legacy_1 fails, legacy_2 still waiting; reset fail_on_call)
    retag_1 = await retag_existing_gallery(harvester, store=store, character_id="whale", mode="vlm_overwrite", only_missing=True, limit=1)
    assert retag_1["failed"] == 1 and retag_1["updated"] == 0 and retag_1["remaining"] == 2

    # Resume with only_missing=True -> updates both remaining items
    retag_2 = await retag_existing_gallery(harvester, store=store, character_id="whale", mode="vlm_overwrite", only_missing=True, limit=10)
    assert retag_2["updated"] == 2 and retag_2["remaining"] == 0
    assert catalog.read(legacy_1["asset_id"], "whale")["asset"]["caption_text"] == "今天也是摸鱼的一天"
    preserved = catalog.read(legacy_1["asset_id"], "whale")["asset"]
    assert preserved["description"] == "人工描述" and preserved["interaction_direction"] == "接受邀请"
    assert preserved["action_description"] == "由站立变为放松"
    assert set(preserved["manual_fields"]) == {"description", "interaction_direction"}
    assert MemeCatalog(settings, store).read(legacy_1["asset_id"], "whale")["asset"]["manual_fields"] == preserved["manual_fields"]
    assert len(catalog.read(legacy_2["asset_id"], "whale")["asset"]["usage_triggers"]) == 3

    # Subsequent run with only_missing=True skips already-retagged items
    retag_3 = await retag_existing_gallery(harvester, store=store, character_id="whale", mode="vlm_overwrite", only_missing=True, limit=10)
    assert retag_3["processed"] == 0 and retag_3["updated"] == 0

    # 3. Single-plugin fault isolation in PluginRegistry
    class BrokenSourcePlugin:
        meta = PluginMeta(id="broken_src", domain="meme_source", name="Broken", origin="builtin")
        mode = "pull"

        async def pull(self, source_cfg, *, cursor=None):
            raise RuntimeError("boom in plugin")

        def normalize_push(self, payload):
            return []

    reg = PluginRegistry("meme_source", store=store)
    reg.register(BrokenSourcePlugin())
    outcome = await reg.arun_isolated("broken_src", reg.get("broken_src").pull, {})
    assert not outcome.ok
    health = {h.plugin_id: h for h in reg.list_health()}
    assert health["broken_src"].status == "degraded"


def test_persona_meme_phase3_routes_retag_import_pack_and_promote_generated(settings):
    class Platform:
        async def close(self):
            pass

    app = create_app(settings, Platform())
    app.state.memes.inspector = _FakeInspector()
    app.state.runtime.meme_harvester._visual_provider = _PragmaticVision()

    with TestClient(app) as client:
        client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()

        # 1. Seed a generated operation_image_artifacts row & promote it
        png_gen = _make_png(color=(50, 200, 120), pattern=5)
        with app.state.store.db:
            app.state.store.db.execute(
                "INSERT INTO operation_image_jobs(job_id,scope,request_key,material,status,brief,created) "
                "VALUES('job_1','{}','rk1','{}','ready',?,1.0)",
                (json.dumps({"prompt": "海边看星星"}),),
            )
            app.state.store.db.execute(
                "INSERT INTO operation_image_artifacts(artifact_id,scope,job_id,sha256,content,model,revision,variant,reference_sha256) "
                "VALUES('art_1','{}','job_1','sha',?,'flux2','rev1','q','ref')",
                (png_gen,),
            )

        prom1 = client.post("/api/v1/persona/memes/promote-generated", json={"artifact_id": "art_1"})
        prom1.raise_for_status()
        assert prom1.json()["promoted"] is True
        assert prom1.json()["asset"]["source"]["kind"] == "generated"

        # Promoting identical PNG again triggers dHash dedup
        prom2 = client.post(
            "/api/v1/persona/memes/promote-generated",
            json={"content_base64": base64.b64encode(png_gen).decode()},
        )
        prom2.raise_for_status()
        assert prom2.json()["promoted"] is False and prom2.json()["duplicate"] is True

        # Missing artifact_id returns 404
        assert client.post("/api/v1/persona/memes/promote-generated", json={"artifact_id": "missing_art"}).status_code == 404

        # 2. Multipart .zip import-pack
        png_pack = _make_png(color=(210, 40, 150), pattern=6)
        zip_data = _make_zip_bytes({"stickers/hi.png": png_pack})
        imp = client.post(
            "/api/v1/persona/memes/import-pack",
            files={"file": ("stickers.zip", zip_data, "application/zip")},
            data={"tag_mode": "vlm_overwrite", "auto_approve": "true", "author": "PackMaker"},
        )
        imp.raise_for_status()
        assert imp.json()["processed"] == 1 and imp.json()["accepted"] == 1

        # Path traversal in pack_path rejected
        bad_imp = client.post("/api/v1/persona/memes/import-pack", json={"pack_path": "../../secret"})
        assert bad_imp.status_code == 400

        # 3. Batch retag endpoint
        retag = client.post(
            "/api/v1/persona/memes/retag-batch",
            json={"character": "whale", "mode": "vlm_overwrite", "only_missing": True, "limit": 10},
        )
        retag.raise_for_status()
        assert "processed" in retag.json() and "remaining" in retag.json()


async def test_pack_default_trust_review_recovery_and_scope(settings, store):
    vision = _PragmaticVision(fail_on_call=1)
    catalog, harvester = _setup(settings, store, vision=vision)
    image = _make_png(pattern=1)
    manifest = {"sources": {"artist": {"usage_scope": "interaction_only"}}, "entries": [{
        "path": "image.png", "title": "来源标题", "emotions": ["idle"], "tags": ["原标签"],
        "license": {"name": "样本许可"}, "credit": "artist", "usage_scope": "all_channels",
    }]}
    archive = _make_zip_bytes({"image.png": image, "manifest.json": json.dumps(manifest).encode()})
    result = await harvester.import_local_pack(zip_bytes=archive, tag_mode="vlm_enrich")
    assert result["pending_vision"] == 1 and result["added_inbox"] == 0 and result["skipped"] == 0
    assert not catalog.list("whale")
    catalog, harvester = _setup(settings, store, vision=vision)
    assert (await harvester.sync_all(only_due=True))["queue"]["auto_approved"] == 1
    item, = catalog.list("whale")
    assert "原标签" in item["tags"] and item["usage_scope"] == "interaction_only"
    assert item["access"]["tier"] == "approved" and item["access"]["max_scope"] == "interaction_only"
    assert (await harvester.import_local_pack(zip_bytes=archive))["skipped"] == 1
    assert len(vision.calls) == 2

    # Even a valid trusted label set cannot confer a missing license or override a manual approval request.
    manifest["entries"][0].pop("license")
    archive = _make_zip_bytes({"image.png": _make_png(pattern=4), "manifest.json": json.dumps(manifest).encode()})
    result = await harvester.import_local_pack(zip_bytes=archive, tag_mode="trust_manifest")
    assert result["added_inbox"] == 1 and len(vision.calls) == 2
    pending, = harvester.list_inbox()["items"]
    assert pending["license_required"] and pending["review_reason"]
    assert (await harvester.batch_inbox_action("approve", [pending["item_id"]]))["failed"]
    result = await harvester.batch_inbox_action(
        "approve", [pending["item_id"]], edits={pending["item_id"]: {"license_name": "核准后补充"}},
    )
    assert result["succeeded"] == [pending["item_id"]]
    assert catalog.list("whale")[-1]["access"]["tier"] == "reviewed"


async def test_ignore_restore_and_distinct_rejections(settings, store):
    catalog, harvester = _setup(settings, store, vision=_PragmaticVision())
    image = _make_png(pattern=3)
    result = await harvester.import_local_pack(files=[("image.png", image)], auto_approve=False, license_name="真实许可")
    assert result["added_inbox"] == 1
    item, = harvester.list_inbox()["items"]
    key, sha = item["item_id"], item["sha256"]
    with pytest.raises(ValueError, match="许可"):
        await harvester.approve_inbox_item(key, license_name="替换原声明")
    assert (await harvester.batch_inbox_action("ignore", [key]))["succeeded"] == [key]
    assert not catalog.is_rejected(sha) and harvester.list_inbox()["total"] == 0
    assert harvester.list_inbox(status="all")["items"][0]["status"] == "ignored"
    assert harvester.restore_inbox_item(key)["status"] == "pending"
    assert harvester.reject_inbox_item(key)["rejected"] and catalog.is_rejected(sha)
    catalog.record_rejected(sha, owner="independent")
    catalog, harvester = _setup(settings, store, vision=_PragmaticVision())
    harvester.restore_inbox_item(key)
    assert catalog.is_rejected(sha)
    catalog.undo_rejection(sha, owner="independent")
    assert not catalog.is_rejected(sha)
    assert harvester.preview_inbox_item(key)["content"] == image


async def test_private_retry_dedup_and_retag_are_scoped(settings, store):
    vision = _PragmaticVision(fail_on_call=1)
    catalog, harvester = _setup(settings, store, vision=vision)
    image = _make_png(pattern=2)
    scope = dict(channel="sample", account_id="one", character_id="whale", session_key="thread")
    cand = MemeCandidate(source_plugin_id="custom", external_ref="message", private=scope, license_name="原会话专用")
    assert (await harvester.ingest_candidate(cand, image))["outcome"] == "pending_vision"
    assert (await harvester.drain_queue())["added_inbox"] == 1
    pending, = harvester.list_inbox()["items"]
    with pytest.raises(ValueError, match="扩大"):
        await harvester.approve_inbox_item(pending["item_id"], usage_scope="all_channels")
    item = (await harvester.approve_inbox_item(pending["item_id"]))["asset"]
    assert item["access"]["private"] and not catalog.list("whale")
    assert [i["asset_id"] for i in catalog.list("whale", audience=scope | {"private": True})] == [item["asset_id"]]
    duplicate = await harvester.import_local_pack(files=[("public.png", image)], license_name="其他许可")
    assert duplicate["skipped"] == 1 and not catalog.list("whale")
    promotion = await harvester.promote_generated_artifact_to_gallery(content=image)
    assert promotion["duplicate"] and not promotion["asset"]
    assert (await retag_existing_gallery(harvester, only_missing=False))["processed"] == 0
    assert len(vision.calls) == 2


async def test_source_revocation_before_commit_and_plugin_isolation(settings, store):
    class Broken:
        meta = PluginMeta(id="custom_bad", domain="meme_source", name="错误源", capabilities=["subscription:github_dir"])

        async def pull(self, cfg, *, cursor=None):
            return {"items": [{"source_plugin_id": "impersonation", "external_ref": "item"}]}

    class Working:
        meta = PluginMeta(id="custom_good", domain="meme_source", name="测试源", capabilities=["subscription:manifest"])

        async def pull(self, cfg, *, cursor=None):
            return {"items": [{
                "source_plugin_id": self.meta.id, "external_ref": "image", "license_name": "样本许可",
                "extra": {"content_bytes": _make_png(pattern=3)},
            }]}

    vision = _PragmaticVision()
    catalog, harvester = _setup(settings, store, vision=vision)
    registry = PluginRegistry("meme_source", store=store)
    registry.register(Broken())
    registry.register(Working())
    harvester = MemeHarvester(settings, store, catalog=catalog, visual_provider=vision, source_registry=registry)
    harvester.add_source({
        "kind": "remote_feed", "name": "异常", "url": "https://github.com/org/repo/tree/main/images",
        "target_kind": "github_dir",
    })
    sub = harvester.add_source({
        "kind": "remote_feed", "name": "测试", "url": "https://example.org/images.json", "auto_approve": True,
    })
    key = sub["source_id"]
    result = await harvester.sync_all(only_due=True)
    assert [r["status"] for r in result["sources"]] == ["error", "ok"]
    assert {h.plugin_id: h.status for h in registry.list_health()}["custom_bad"] == "degraded"
    assert catalog.list("whale")[0]["access"]["source_id"] == key
    harvester.update_source(key, {"enabled": False})
    assert not catalog.list("whale") and not harvester.source_authorized(key)
    harvester.update_source(key, {"enabled": True})
    assert not catalog.list("whale") and harvester.source_authorized(key)

    # Wait for the final catalog lock to prove an in-flight import cannot use a superseded grant.
    gate = asyncio.Event()

    class Delayed(Working):
        async def pull(self, cfg, *, cursor=None):
            data = await super().pull(cfg, cursor=cursor)
            data["items"][0]["extra"]["content_bytes"] = _make_png(pattern=6)
            return data

    class Inspector(_FakeInspector):
        calls = 0

        async def inspect(self, content, *, mime=None):
            self.calls += 1
            if self.calls == 2:
                gate.set()
            return await super().inspect(content, mime=mime)

    registry.register(Delayed(), replace=True)
    catalog.inspector = Inspector()
    async with catalog.lock:
        sync = asyncio.create_task(harvester.sync_source(key))
        await asyncio.wait_for(gate.wait(), timeout=2)
        harvester.update_source(key, {"auto_approve": False})
        harvester.update_source(key, {"auto_approve": True})
    assert (await sync)["status"] == "error"
    assert not catalog.list("whale") and len(catalog.list("whale", include_disabled=True)) == 1


async def test_legacy_fallback_requires_new_grant_and_retag_retries_only_failures(settings, store):
    vision = _PragmaticVision()
    catalog, harvester = _setup(settings, store, vision=vision)
    await harvester.import_local_pack(files=[("a.png", _make_png(pattern=1))], auto_approve=False, license_name="样本许可")
    store.execute("UPDATE meme_inbox SET ai_tagged=0,confidence=0,evidence='{}',review_reason=''")
    catalog, harvester = _setup(settings, store, vision=vision)
    assert harvester.list_inbox()["pending_count"] == 0
    assert harvester.list_inbox()["pending_vision_count"] == 1
    assert (await harvester.drain_queue())["added_inbox"] == 1
    assert not catalog.list("whale")
    pending, = harvester.list_inbox()["items"]
    item = (await harvester.approve_inbox_item(pending["item_id"], title="号主命名"))["asset"]
    vision.fail_on_call = len(vision.calls) + 1
    result = await retag_existing_gallery(harvester, only_missing=False)
    assert result["failed"] == 1 and harvester.list_inbox()["retries"][0]["queue_id"] == item["asset_id"]
    assert harvester.list_inbox()["retries"][0]["title"] == "号主命名"
    assert (await harvester.sync_all(only_due=True))["queue"]["retagged"] == 1
    assert not harvester.list_inbox()["retries"]
    updated = catalog.list("whale")[0]
    assert updated["title"] == "号主命名" and updated["retagged_at"]


async def test_mismatched_manifest_digest_and_content_safety(settings, store):
    catalog, harvester = _setup(settings, store, vision=_PragmaticVision())
    img = _make_png(pattern=3)
    manifest = json.dumps([{"path": "file.png", "sha256": "0" * 64}]).encode()
    result = await harvester.import_local_pack(files=[("file.png", img), ("manifest.json", manifest)])
    assert result["skipped"] == 1 and "SHA256" in result["results"][0]["reason"]
    invalid = json.dumps([{"path": "file.png", "usage_scope": "unknown"}]).encode()
    with pytest.raises(ValueError, match="用途范围"):
        await harvester.import_local_pack(files=[("file.png", img), ("manifest.json", invalid)])

    class Unsafe(_PragmaticVision):
        async def classify_meme_image(self, *args, **kwargs):
            return {"confidence": .91, "clean_ok": False}

    harvester._visual_provider = Unsafe()
    result = await harvester.import_local_pack(files=[("file.png", img)], license_name="样本许可")
    assert result["results"][0]["outcome"] == "discarded"
    assert not catalog.list("whale") and not harvester.list_inbox()["items"]
    assert (await harvester.screen_stage1(img))["reason"] == "discard_cache"


async def test_queue_does_not_reuse_retracted_subscription_or_disabled_plugin(settings, store):
    vision = _PragmaticVision(fail_on_call=1)
    catalog, harvester = _setup(settings, store, vision=vision)
    sub = harvester.add_source({
        "kind": "remote_feed", "name": "测试", "url": "https://example.org/images.json", "auto_approve": True,
    })
    key = sub["source_id"]
    cand = MemeCandidate(
        source_plugin_id="remote_manifest", external_ref="manifest:entry", license_name="原始授权",
        usage_scope="interaction_only",
    )
    result = await harvester.ingest_candidate(
        cand, _make_png(pattern=3), auto_approve=True, origin="subscription", subscription_id=key,
    )
    assert result["outcome"] == "pending_vision"
    harvester.source_registry.set_enabled("remote_manifest", False)
    assert (await harvester.drain_queue())["deferred"] == 1 and len(vision.calls) == 1
    harvester.source_registry.set_enabled("remote_manifest", True)
    harvester.update_source(key, {"enabled": False})
    assert (await harvester.drain_queue())["deferred"] == 1 and len(vision.calls) == 1
    harvester.update_source(key, {"enabled": True})
    assert (await harvester.drain_queue())["added_inbox"] == 1
    assert not catalog.list("whale")
    item, = harvester.list_inbox()["items"]
    assert item["usage_scope"] == "interaction_only" and item["review_reason"]
    harvester.delete_source(key)
    with pytest.raises(ValueError, match="订阅"):
        await harvester.approve_inbox_item(item["item_id"])


async def test_approval_and_pack_verify_owner_after_wait(settings, store):
    allowed = True

    def verify_owner():
        if not allowed:
            raise PermissionError("授权失效")

    class RevokedVision(_PragmaticVision):
        async def classify_meme_image(self, *args, **kwargs):
            nonlocal allowed
            allowed = False
            raise RuntimeError("识别超时")

    catalog, harvester = _setup(settings, store, vision=RevokedVision())
    files = [("sample.png", _make_png(pattern=2))]
    with pytest.raises(PermissionError, match="授权失效"):
        await harvester.import_local_pack(files=files, license_name="现有许可", verify_owner=verify_owner)
    assert not harvester.list_inbox()["retries"]
    allowed = True
    harvester._visual_provider = _PragmaticVision()
    await harvester.import_local_pack(files=files, license_name="现有许可", auto_approve=False, verify_owner=verify_owner)
    pending, = harvester.list_inbox()["items"]

    class RevokedInspector(_FakeInspector):
        async def inspect(self, *args, **kwargs):
            nonlocal allowed
            allowed = False
            return await super().inspect(*args, **kwargs)

    catalog.inspector = RevokedInspector()
    with pytest.raises(PermissionError, match="授权失效"):
        await harvester.batch_inbox_action("approve", [pending["item_id"]], verify_owner=verify_owner)
    assert harvester.list_inbox()["pending_count"] == 1 and not catalog.list("whale")
