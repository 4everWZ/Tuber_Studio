"""Tests for LiveOcAvatar cutout, lip-sync/blink caching, security guards, and live routes."""

from __future__ import annotations

import hashlib
import io
from types import SimpleNamespace

import pytest
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from tuber_studio.app import create_app
from tuber_studio.core.store import Store
from tuber_studio.live.oc_avatar import LiveOcAvatar


def _make_studio_portrait(size: tuple[int, int] = (320, 360), bg: tuple[int, int, int] = (197, 217, 239)) -> bytes:
    """Create a synthetic portrait with studio backdrop, skin face, dark eyes, and mouth."""
    img = Image.new("RGB", size, bg)
    draw = ImageDraw.Draw(img)
    w, h = size
    # Blue hair backdrop silhouette with an enclosed side pocket
    draw.ellipse((int(w * 0.14), int(h * 0.12), int(w * 0.86), int(h * 0.96)), fill=(42, 92, 200))
    draw.ellipse((int(w * 0.16), int(h * 0.60), int(w * 0.24), int(h * 0.72)), fill=bg)
    # Face skin
    draw.ellipse((int(w * 0.30), int(h * 0.30), int(w * 0.70), int(h * 0.68)), fill=(255, 236, 229))
    # Eyes
    draw.ellipse((int(w * 0.35), int(h * 0.44), int(w * 0.46), int(h * 0.51)), fill=(30, 80, 190))
    draw.ellipse((int(w * 0.55), int(h * 0.43), int(w * 0.67), int(h * 0.50)), fill=(30, 80, 190))
    # Closed mouth
    draw.line([(int(w * 0.47), int(h * 0.58)), (int(w * 0.57), int(h * 0.58))], fill=(140, 70, 74), width=3)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _diff_count(a: Image.Image, b: Image.Image, box: tuple[int, int, int, int]) -> int:
    ca = a.crop(box).tobytes()
    cb = b.crop(box).tobytes()
    return sum(1 for x, y in zip(ca, cb) if abs(x - y) > 8)


def test_oc_avatar_extracts_alpha_cutout_talking_blink_and_caches(tmp_path):
    runtime = tmp_path / "runtime"
    artifacts = runtime / "private-artifacts"
    artifacts.mkdir(parents=True)
    mature_bytes = _make_studio_portrait()
    q_bytes = _make_studio_portrait()
    (artifacts / "大肥鱼-动漫通话头像.png").write_bytes(mature_bytes)
    (artifacts / "大肥鱼-Q版通话头像.png").write_bytes(q_bytes)

    store = Store(runtime / "studio.sqlite3", [])
    try:
        settings = SimpleNamespace(runtime=runtime, data={})
        oc = LiveOcAvatar(settings, store)
        assert oc.get_variant() == "mature"

        proj = oc.projection("whale")
        assert proj["status"] == "available"
        assert proj["variant"] == "mature"
        assert proj["variants"] == ["mature", "q"]
        assert proj["idle_url"].startswith("/media/oc/whale/mature/idle.png")
        assert proj["talking_url"].startswith("/media/oc/whale/mature/talking.png")
        assert proj["blink_url"].startswith("/media/oc/whale/mature/blink.png")

        idle_path = oc.file("whale", "mature", "idle")
        talking_path = oc.file("whale", "mature", "talking")
        blink_path = oc.file("whale", "mature", "blink")
        digest = hashlib.sha256(mature_bytes).hexdigest()
        expected_dir = runtime / "live_oc_cache" / "whale" / digest[:16] / "mature"
        assert idle_path.parent == expected_dir
        assert idle_path.is_file() and talking_path.is_file() and blink_path.is_file()

        idle_img = Image.open(idle_path).convert("RGBA")
        talking_img = Image.open(talking_path).convert("RGBA")
        blink_img = Image.open(blink_path).convert("RGBA")

        # Studio backdrop corners & enclosed pocket must become transparent; center skin must remain opaque
        assert idle_img.getpixel((0, 0))[3] == 0
        assert idle_img.getpixel((idle_img.width - 1, 0))[3] == 0
        assert idle_img.getpixel((int(idle_img.width * 0.20), int(idle_img.height * 0.66)))[3] == 0
        assert idle_img.getpixel((idle_img.width // 2, int(idle_img.height * 0.54)))[3] == 255

        # Talking differs around mouth; blink differs around eyes
        assert _diff_count(idle_img, talking_img, (140, 200, 195, 230)) > 20
        assert _diff_count(idle_img, blink_img, (105, 150, 230, 195)) > 40

        assert oc.set_variant("q") == {"variant": "q"}
        assert oc.get_variant() == "q"
        assert oc.projection("whale")["variant"] == "q"
        with pytest.raises(ValueError):
            oc.set_variant("invalid")
    finally:
        store.close()


def test_oc_avatar_falls_back_to_resolve_reference_and_rejects_symlinks_and_traversal(tmp_path):
    runtime = tmp_path / "runtime"
    defaults = runtime / "private-artifacts" / "artwork-defaults"
    defaults.mkdir(parents=True)
    raw = _make_studio_portrait((240, 270))
    from tuber_studio.persona.characters import references

    orig_defaults = dict(references.DEFAULTS)
    try:
        references.DEFAULTS["mature"] = ("custom_mature.png", hashlib.sha256(raw).hexdigest())
        (defaults / "custom_mature.png").write_bytes(raw)
        store = Store(runtime / "studio.sqlite3", [])
        try:
            settings = SimpleNamespace(runtime=runtime, data={})
            oc = LiveOcAvatar(settings, store)
            proj = oc.projection("whale")
            assert proj["status"] == "available"
            assert proj["variants"] == ["mature"]
            assert oc.file("whale", "mature", "idle").is_file()

            with pytest.raises(ValueError):
                oc.file("../evil", "mature", "idle")
            with pytest.raises(ValueError):
                oc.file("whale", "bad", "idle")
            with pytest.raises(ValueError):
                oc.file("whale", "mature", "bad")

            # Symlink rejection on portrait file
            outside = tmp_path / "outside.png"
            outside.write_bytes(raw)
            link = runtime / "private-artifacts" / "大肥鱼-动漫通话头像.png"
            try:
                link.symlink_to(outside)
            except OSError:
                pytest.skip("Symlink creation requires elevated privileges on this Windows host")
            with pytest.raises(ValueError, match="符号链接"):
                oc.file("whale", "mature", "idle")
        finally:
            store.close()
    finally:
        references.DEFAULTS.clear()
        references.DEFAULTS.update(orig_defaults)


def test_live_oc_routes_view_media_and_variant_switch(settings):
    artifacts = settings.runtime / "private-artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "大肥鱼-动漫通话头像.png").write_bytes(_make_studio_portrait())
    (artifacts / "大肥鱼-Q版通话头像.png").write_bytes(_make_studio_portrait())

    with TestClient(create_app(settings)) as client:
        assert client.get("/media/oc/whale/mature/idle.png").status_code == 401
        assert client.post("/api/v1/live/scene/oc-variant", json={"variant": "q"}).status_code == 401

        client.post("/api/v1/system/auth/overlay", json={"token": settings.overlay_token}).raise_for_status()
        view_data = client.get("/api/v1/live/view").raise_for_status().json()
        assert view_data["oc_avatar"]["status"] == "available"
        assert view_data["oc_avatar"]["variant"] == "mature"

        png_res = client.get(view_data["oc_avatar"]["idle_url"])
        assert png_res.status_code == 200
        assert png_res.headers["content-type"] == "image/png"
        assert png_res.content.startswith(b"\x89PNG")

        talk_res = client.get("/media/oc/whale/mature/talking.png")
        blink_res = client.get("/media/oc/whale/mature/blink.png")
        assert talk_res.status_code == 200 and blink_res.status_code == 200
        assert client.get("/media/oc/whale/mature/missing.png").status_code == 404

        client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()
        with client.websocket_connect("/ws/overlay") as ws:
            hello = ws.receive_json()
            assert hello["type"] == "hello"

            switched = client.post("/api/v1/live/scene/oc-variant", json={"variant": "q"}).raise_for_status().json()
            assert switched["variant"] == "q"
            assert switched["oc_avatar"]["variant"] == "q"

            msg = ws.receive_json()
            assert msg == {"type": "scene"}

        studio_data = client.get("/api/v1/live/studio").raise_for_status().json()
        assert studio_data["oc_avatar"]["variant"] == "q"
        assert studio_data["oc_avatar"]["idle_url"].startswith("/media/oc/whale/q/idle.png")
        assert studio_data["oc_avatar"]["renderer"] == "portrait"
        assert studio_data["oc_avatar"]["variants_3d"] == []


def test_oc_avatar_3d_glb_projection_serving_and_symlink_guards(settings, tmp_path):
    oc3d_dir = settings.runtime / "private-artifacts" / "oc-3d"
    oc3d_dir.mkdir(parents=True, exist_ok=True)
    fake_mature_glb = b"glTF\x02\x00\x00\x00\x14\x00\x00\x00\x00\x00\x00\x00JSON"
    fake_q_glb = b"glTF\x02\x00\x00\x00\x14\x00\x00\x00\x00\x00\x00\x00JSON_Q"
    mature_digest = hashlib.sha256(fake_mature_glb).hexdigest()[:12]
    q_digest = hashlib.sha256(fake_q_glb).hexdigest()[:12]
    (oc3d_dir / "mature.glb").write_bytes(fake_mature_glb)
    (oc3d_dir / "q.glb").write_bytes(fake_q_glb)

    with TestClient(create_app(settings)) as client:
        assert client.get("/media/oc/whale/mature/model.glb").status_code == 401

        client.post("/api/v1/system/auth/overlay", json={"token": settings.overlay_token}).raise_for_status()
        view_data = client.get("/api/v1/live/view").raise_for_status().json()
        oc_proj = view_data["oc_avatar"]
        assert oc_proj["status"] == "available"
        assert oc_proj["renderer"] == "glb"
        assert oc_proj["variant"] == "mature"
        assert oc_proj["variants_3d"] == ["mature", "q"]
        assert oc_proj["model_3d_url"] == f"/media/oc/whale/mature/model.glb?v={mature_digest}"

        glb_res = client.get(oc_proj["model_3d_url"])
        assert glb_res.status_code == 200
        assert glb_res.headers["content-type"] == "model/gltf-binary"
        assert glb_res.content == fake_mature_glb

        assert client.get("/media/oc/other/mature/model.glb").status_code == 404
        assert client.get("/media/oc/whale/bad/model.glb").status_code == 404

        client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()
        switched = client.post("/api/v1/live/scene/oc-variant", json={"variant": "q"}).raise_for_status().json()
        assert switched["oc_avatar"]["renderer"] == "glb"
        assert switched["oc_avatar"]["model_3d_url"] == f"/media/oc/whale/q/model.glb?v={q_digest}"

        q_res = client.get("/media/oc/whale/q/model.glb")
        assert q_res.status_code == 200
        assert q_res.content == fake_q_glb

    # Symlink rejection on .glb file
    outside = tmp_path / "outside.glb"
    outside.write_bytes(fake_mature_glb)
    (oc3d_dir / "mature.glb").unlink()
    try:
        (oc3d_dir / "mature.glb").symlink_to(outside)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this Windows host")
    store = Store(settings.runtime / "studio-sym.sqlite3", [])
    try:
        oc = LiveOcAvatar(settings, store)
        with pytest.raises(ValueError, match="符号链接"):
            oc.model_file("whale", "mature")
    finally:
        store.close()


def test_overlay_ws_allows_authenticated_admin_without_overlay_cookie(settings, monkeypatch):
    monkeypatch.setenv("TUBER_ADMIN_TOKEN", settings.admin_token)
    with TestClient(create_app(settings)) as client:
        with pytest.raises(WebSocketDisconnect), client.websocket_connect("/ws/overlay"):
            pass

        client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()
        assert "tuber_overlay" not in client.cookies

        with client.websocket_connect("/ws/overlay") as ws:
            hello = ws.receive_json()
            assert hello["type"] == "hello"
