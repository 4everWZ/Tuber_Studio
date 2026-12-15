"""Unit & integration tests for VisualDirector, Digest illustration hook, Dynamics 1+1, and image-adapters API."""

from __future__ import annotations

import hashlib
import io
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from tuber_studio.agent.heartbeat.digest import (
    build_daily_digest_event,
    get_daily_digest,
    persist_daily_digest,
)
from tuber_studio.agent.heartbeat.state import HeartbeatStateStore
from tuber_studio.app.plugin_wiring import build_runtime_plugin_hub
from tuber_studio.app.routes.persona import register_persona_routes
from tuber_studio.core.channel_plugins import ChannelPluginRegistry, VisualChannelProfile
from tuber_studio.core.image_plugins import ImageCapabilities
from tuber_studio.core.plugins import PluginHealth, PluginHub, PluginMeta, PluginRegistry
from tuber_studio.infra.platforms.bilibili.client import BilibiliAdapter
from tuber_studio.operations.channels.attachments.images import OperationImages
from tuber_studio.operations.channels.dynamics import Dynamics
from tuber_studio.operations.channels.dynamics.comment_card import render_comment_card
from tuber_studio.persona.assets.memes import MemeCatalog
from tuber_studio.persona.assets.visual_director import VisualDirector
from tuber_studio.persona.characters.embodiment import EmbodimentService, OutfitUpdateRequest
from tuber_studio.persona.characters.references import DEFAULTS
from tuber_studio.persona.memory.observations import ObservationItem, ObservationLedger


def _png_bytes(size: tuple[int, int] = (512, 512), color: str = "deepskyblue") -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _seed_defaults(settings, monkeypatch) -> None:
    q = _png_bytes((600, 600), "royalblue")
    m = _png_bytes((720, 960), "midnightblue")
    d = settings.runtime / "private-artifacts" / "artwork-defaults"
    d.mkdir(parents=True, exist_ok=True)
    (d / "Q_original.png").write_bytes(q)
    (d / "original.png").write_bytes(m)
    monkeypatch.setitem(DEFAULTS, "q", ("Q_original.png", hashlib.sha256(q).hexdigest()))
    monkeypatch.setitem(DEFAULTS, "mature", ("original.png", hashlib.sha256(m).hexdigest()))


class _FakeImageBackend:
    meta = PluginMeta(id="fake_backend", domain="image_backend", name="Fake Backend")

    def __init__(self, caps: ImageCapabilities, *, probe_status: str = "ok") -> None:
        self._caps = caps
        self.last_probe_status = probe_status

    def capabilities(self) -> ImageCapabilities:
        return self._caps

    async def submit_job(self, req):
        raise NotImplementedError

    async def poll_job(self, job_id: str):
        raise NotImplementedError

    async def fetch_result(self, job_id: str):
        return b""

    async def cancel_job(self, job_id: str):
        return False

    def health(self) -> PluginHealth:
        return PluginHealth(plugin_id=self.meta.id, domain="image_backend", enabled=True, status="ready")


async def test_visual_director_tiered_hierarchy_latency_and_constraints(settings, store, monkeypatch) -> None:
    _seed_defaults(settings, monkeypatch)
    emb = EmbodimentService(settings, store)
    catalog = MemeCatalog(settings, store)
    if not catalog.inspector.binary:
        pytest.skip("真实ffprobe未安装")

    png = (settings.root / "assets/whale/memes/twirl.png").read_bytes()
    common = {
        "emotions": ["cheerful"],
        "source": {"kind": "user_upload", "author": "test"},
        "license": {"name": "fixture"},
    }
    good_meme = await catalog.register(
        "whale",
        png,
        title="暴雨撑伞转圈",
        tags=["雨天", "伞", "开心"],
        usage_triggers=["下雨天撑伞", "雨天出门"],
        caption_text="下雨也不怕",
        usage_scope="all_channels",
        **common,
    )
    dm_only_meme = await catalog.register(
        "whale",
        png,
        title="深夜悄悄话",
        tags=["悄悄话", "晚安"],
        usage_triggers=["晚安悄悄话"],
        usage_scope="interaction_only",
        **common,
    )

    caps = ImageCapabilities(
        backend_id="flux2_klein",
        base_model="FLUX.2-klein",
        supported_sizes=["1024x1024", "896x1152", "1344x768"],
        max_adapters=2,
        adapters=[
            {
                "id": "whale_mature_lora",
                "base_model": "FLUX.2-klein",
                "default_scale": 0.9,
                "supports_reference_image": True,
                "trigger_words": ["whale_mature"],
                "compatible": True,
            }
        ],
    )
    emb.update_outfit(
        "whale",
        "default_mature_outfit",
        OutfitUpdateRequest(adapter_id="whale_mature_lora", adapter_scale=0.95, trigger_words="deep_blue"),
    )
    emb.update_state("whale", {"active_form": "mature", "active_outfit_id": "default_mature_outfit"})

    director = VisualDirector(
        channel_registry=ChannelPluginRegistry(store=store),
        embodiment=emb,
        catalog=catalog,
        store=store,
        image_backend=_FakeImageBackend(caps),
    )

    # 1. Tier 1 + Tier 2 (1+1): bilibili_dynamic with comment_card + strong gallery match.
    p_combo = director.plan(
        channel_id="bilibili_dynamic",
        character_id="whale",
        draft="今天下雨天撑伞出门啦！",
        context={"topic": "雨天出门"},
        comment_card_sha256="c" * 64,
    )
    assert [s.role for s in p_combo.slots] == ["evidence", "reaction"]
    assert p_combo.slots[0].source_kind == "comment_card"
    assert p_combo.slots[1].source_kind == "gallery"
    assert p_combo.slots[1].asset_id == good_meme["asset_id"]
    assert p_combo.gallery_fit in {"strong", "moderate"}

    # 2. Scope filtering: bilibili_dynamic forbids interaction_only meme even if draft matches it.
    p_scope = director.plan(
        channel_id="bilibili_dynamic",
        character_id="whale",
        draft="晚安悄悄话",
        context={"topic": "晚安悄悄话"},
    )
    assert all(s.asset_id != dm_only_meme["asset_id"] for s in p_scope.slots)

    # 3. Latency budget gate: owner_chat (fast_preferred + deferred_generation_allowed=True) never blocks!
    p_fast = director.plan(
        channel_id="owner_chat",
        character_id="whale",
        draft="在深海栈桥看星空",
        context={"topic": "完全不匹配图库的新场景"},
        preferred_role="reaction",
        preferred_prompt="惊讶地眨眼睛",
        gallery_fit="none",
    )
    assert p_fast.deferred is True
    assert p_fast.slots[0].role == "reaction"
    assert p_fast.slots[0].variant == "q"

    # instant_only blocks generation completely.
    ch_reg = ChannelPluginRegistry(store=store)

    class _InstantChannel:
        meta = PluginMeta(id="live_instant", domain="channel", name="Live Instant")

        def visual_profile(self) -> VisualChannelProfile:
            return VisualChannelProfile(
                channel_id="live_instant",
                platform="live",
                latency_budget="instant_only",
                deferred_generation_allowed=False,
                max_attachments=1,
            )

        def health(self) -> PluginHealth:
            return PluginHealth(plugin_id="live_instant", domain="channel", enabled=True, status="ready")

    ch_reg.register(_InstantChannel())
    instant_director = VisualDirector(
        channel_registry=ch_reg, embodiment=emb, catalog=catalog, store=store, image_backend=_FakeImageBackend(caps),
    )
    p_instant = instant_director.plan(
        channel_id="live_instant",
        character_id="whale",
        draft="无匹配",
        preferred_role="reaction",
        preferred_prompt="比心",
        gallery_fit="none",
    )
    assert p_instant.slots[0].role == "text_only"
    assert p_instant.deferred is False

    # 4. Tier 3 illustration on async_ok channel binds active form/outfit + LoRA + aspect ratio.
    p_illus = director.plan(
        channel_id="daily_digest",
        character_id="whale",
        draft="昨日逛海滨水族馆的收尾随笔",
        preferred_role="illustration",
        preferred_prompt="at the seaside aquarium",
    )
    assert len(p_illus.slots) == 1
    assert p_illus.slots[0].role == "illustration"
    assert p_illus.slots[0].variant == "mature"
    assert (p_illus.slots[0].width, p_illus.slots[0].height) == (896, 1152)  # daily_digest 3:4
    assert p_illus.slots[0].adapters[0].id == "whale_mature_lora"
    assert p_illus.slots[0].adapters[0].scale == 0.95
    assert "deep_blue" in p_illus.slots[0].prompt and "whale_mature" in p_illus.slots[0].prompt

    # 5. Rate cap enforcement via meme_usage_log.
    class _CappedDynamic:
        meta = PluginMeta(id="bilibili_dynamic", domain="channel", name="Dynamic Capped")

        def visual_profile(self) -> VisualChannelProfile:
            return VisualChannelProfile(
                channel_id="bilibili_dynamic",
                platform="bilibili",
                latency_budget="async_ok",
                max_attachments=9,
                allowed_meme_scopes=["all_channels"],
                meme_send_rate_cap=1,
                supports_comment_card=True,
                supports_evidence_plus_reaction=True,
            )

        def health(self) -> PluginHealth:
            return PluginHealth(plugin_id="bilibili_dynamic", domain="channel", enabled=True, status="ready")

    ch_reg.register(_CappedDynamic())
    catalog.record_usage(good_meme["asset_id"], account_id="900", character_id="whale", channel="bilibili_dynamic")
    capped_director = VisualDirector(
        channel_registry=ch_reg, embodiment=emb, catalog=catalog, store=store, image_backend=_FakeImageBackend(caps),
    )
    p_capped = capped_director.plan(
        channel_id="bilibili_dynamic",
        character_id="whale",
        draft="下雨天撑伞",
        account_id="900",
        comment_card_sha256="d" * 64,
    )
    assert [s.role for s in p_capped.slots] == ["evidence"]  # Reaction suppressed by rate cap!


def test_digest_illustration_hook_enqueues_and_persists_visual_job_id(settings, store, monkeypatch) -> None:
    _seed_defaults(settings, monkeypatch)
    store.set("observation_policy", {"enabled": True, "daily_digest_illustration_enabled": True})
    store.set("illustration_policy", {"use_memes": False, "generate_images": True})

    now = 1_760_000_000.0
    ledger = ObservationLedger(store)
    ledger.record(
        ObservationItem(
            id="obs_1",
            source_plugin_id="system_evolution",
            kind="system_evolution",
            scope="owner",
            fictional=False,
            title="衣橱支持多尺寸与 LoRA 绑定",
            plain_fact="今天解锁了 3:4 与 16:9 多尺寸插画生成能力。",
            self_relevance=0.95,
            novelty=0.9,
            surface_policy="digest_only",
            dedup_key="sys_evo_1",
            occurred_at=now - 3600,
            observed_at=now - 3600,
        )
    )

    op_images = OperationImages(settings, store)
    hub = PluginHub()
    img_reg = PluginRegistry("image_backend", store=store)
    img_reg.register(
        _FakeImageBackend(
            ImageCapabilities(backend_id="omni_gateway", base_model="FLUX.2-klein", supported_sizes=["1024x1024", "896x1152"])
        )
    )
    hub.register_registry("image_backend", img_reg)
    op_images.plugins = hub
    runtime = SimpleNamespace(
        settings=settings,
        store=store,
        operation_images=op_images,
        embodiment=EmbodimentService(settings, store),
        plugins=hub,
    )

    state_store = HeartbeatStateStore(store)
    ev = build_daily_digest_event(
        store,
        state_store,
        tz_name="Asia/Taipei",
        daily_digest_enabled=True,
        daily_digest_time="00:00",
        account_id="900",
        char_id="whale",
        persisted_state={"active_faults": {}},
        eval_res={"fault_events": [], "attention_events": []},
        now=now,
        force_brief=True,
        check_dedup=True,
        runtime=runtime,
    )
    assert ev is not None
    assert ev.payload["illustration_candidate"]["eligible"] is True
    assert ev.payload["visual_job_id"]
    persisted = persist_daily_digest(store, account_id="900", character_id="whale", payload=ev.payload, now=now)
    assert persisted is not None
    assert persisted["visual_job_id"] == ev.payload["visual_job_id"]
    fetched = get_daily_digest(store, account_id="900", character_id="whale", day_key=ev.payload["day_key"])
    assert fetched is not None and fetched["visual_job_id"] == ev.payload["visual_job_id"]


def test_persona_image_adapters_route_mounted_and_offline(settings, store) -> None:
    app = FastAPI()
    rt = SimpleNamespace(settings=settings, store=store, character=store.character("whale"), plugins=None)
    comments = SimpleNamespace(account=SimpleNamespace(display_account_id=lambda: "900"))
    memes = MemeCatalog(settings, store)
    register_persona_routes(app, settings, rt, store, comments, memes, lambda: "admin")
    client = TestClient(app)

    # 1. Without plugin hub -> graceful empty list
    res_empty = client.get("/api/v1/persona/embodiment/image-adapters")
    assert res_empty.status_code == 200
    body_empty = res_empty.json()
    assert body_empty["gateway_available"] is False
    assert body_empty["adapters"] == []

    # 2. With image_backend plugin reporting mounted adapters
    hub = PluginHub()
    img_reg = PluginRegistry("image_backend", store=store)
    img_reg.register(
        _FakeImageBackend(
            ImageCapabilities(
                backend_id="flux2_klein",
                base_model="FLUX.2-klein",
                supported_sizes=["1024x1024", "896x1152"],
                max_adapters=2,
                adapters=[
                    {
                        "id": "whale_q_maid",
                        "base_model": "FLUX.2-klein",
                        "default_scale": 0.85,
                        "supports_reference_image": True,
                        "trigger_words": ["whale_chibi"],
                        "recommended_sizes": ["1024x1024"],
                        "compatible": True,
                    }
                ],
            )
        )
    )
    hub.register_registry("image_backend", img_reg)
    rt.plugins = hub
    res_ok = client.get("/api/v1/persona/embodiment/image-adapters")
    assert res_ok.status_code == 200
    body_ok = res_ok.json()
    assert body_ok["gateway_available"] is True
    assert body_ok["adapters"][0]["id"] == "whale_q_maid"


async def test_dynamics_evidence_plus_gallery_1_plus_1_ordered_publication(settings, store) -> None:
    catalog = MemeCatalog(settings, store)
    if not catalog.inspector.binary:
        pytest.skip("真实ffprobe未安装")
    sticker = (settings.root / "assets/whale/memes/twirl.png").read_bytes()
    meme = await catalog.register(
        "whale",
        sticker,
        title="转圈开心",
        emotions=["cheerful"],
        source={"kind": "user_upload", "author": "test"},
        license={"name": "fixture"},
    )

    uploaded_sizes: list[tuple[int, int]] = []
    published_bodies: list[dict] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/x/web-interface/nav":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "mid": 900,
                        "wbi_img": {
                            "img_url": "https://i0.hdslb.com/bfs/wbi/" + "a" * 32 + ".png",
                            "sub_url": "https://i0.hdslb.com/bfs/wbi/" + "b" * 32 + ".png",
                        },
                    },
                },
            )
        if request.url.path == "/x/dynamic/feed/draw/upload_bfs":
            idx = len(uploaded_sizes) + 1
            if idx == 1:
                uploaded_sizes.append((640, 320))
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {"image_url": "https://i0.hdslb.com/bfs/new_dyn/card.png", "image_width": 640, "image_height": 320, "img_size": 10},
                    },
                )
            uploaded_sizes.append((256, 256))
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {"image_url": "https://i0.hdslb.com/bfs/new_dyn/meme.png", "image_width": 256, "image_height": 256, "img_size": 5},
                },
            )
        if request.url.path == "/x/dynamic/feed/create/dyn":
            published_bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"code": 0, "data": {"dyn_id_str": "777888999"}})
        return httpx.Response(404)

    adapter = BilibiliAdapter({"sessdata": "sess", "csrf": "csrf"})
    await adapter.client.aclose()
    adapter.client = httpx.AsyncClient(base_url="https://api.bilibili.com", transport=httpx.MockTransport(respond))
    account = SimpleNamespace(
        adapter=adapter,
        credentials={"SESSDATA": "sess", "bili_jct": "csrf"},
        credentials_configured=True,
        credential_lock=import_asyncio_lock(),
        display_account_id=lambda: "900",
        account_id=lambda_coro("900"),
    )
    from tuber_studio.operations.channels.comments import Comments

    op_images = OperationImages(settings, store)
    op_images.catalog = catalog
    comments = Comments(settings, store, SimpleNamespace(settings=settings, store=store, operation_images=op_images), account=account)
    rt = SimpleNamespace(
        settings=settings,
        store=store,
        operation_images=op_images,
        offline_generation=lambda *_: _AsyncNullCtx(),
    )
    rt.plugins = build_runtime_plugin_hub(rt)
    dyn = Dynamics(settings, store, rt, comments, account=account, memes=catalog)

    store.db.execute(
        "INSERT INTO comments(id, platform, video_id, comment_id, thread_id, platform_user_id, display_name, content, imported_at) "
        "VALUES(1, 'bilibili', 'BV1d8pU6xEZX', '101', '101', '12345', '热心观众', '画得真棒！', 1)"
    )
    store.db.execute(
        "INSERT INTO drafts(id, comment_id, character_id, character_version, model, text, status, receipt, created_at, updated_at) "
        "VALUES(1, 1, 'whale', 1, 'm', '谢谢你的夸奖！', 'published', ?, 1, 1)",
        (json.dumps({"rpid": "555666", "account_id": "900"}),),
    )
    source = next(item for item in dyn._sources() if item["id"] == "reply:1")
    card_candidate = dyn._comment_card([source], {"name": "Aqua"})
    assert card_candidate is not None
    card_sha = hashlib.sha256(render_comment_card(card_candidate)).hexdigest()

    # Seed approved dynamic post with shared job returning 1+1 CommentCardWithGalleryImage
    from tuber_studio.core.models import content_hash
    from tuber_studio.operations.channels.attachments import image_scope
    from tuber_studio.operations.channels.attachments.images import CommentCardWithGalleryImage

    dec_id = store.db.execute(
        "INSERT INTO dynamic_decisions(character_id,character_version,model,manual,created_at,action,reason,"
        "content,source_ids,sources,next_evaluation_at,status) VALUES('whale',1,'m',1,1,'post','r','好耶！',?,?,1,'post')",
        (json.dumps(["reply:1"]), json.dumps([source])),
    ).lastrowid
    post_id = store.db.execute(
        "INSERT INTO dynamic_posts(decision_id,character_id,character_version,model,content,reason,source_ids,sources,"
        "status,created_at,updated_at,content_hash,manual,account_id,comment_card_snapshot,presentation) "
        "VALUES(?, 'whale', 1, 'm', '好耶！', 'r', ?, ?, 'approved', 1, 1, 'h1', 1, '900', ?, ?)",
        (
            dec_id,
            json.dumps(["reply:1"]),
            json.dumps([source]),
            json.dumps(card_candidate),
            json.dumps({"image_choice": "shared", "link_source_ids": ["reply:1"]}),
        ),
    ).lastrowid
    post_row = dyn._post(post_id)
    job = op_images.decide(
        image_scope("dynamics", post_row),
        request_key="combo-1",
        context=[],
        draft="好耶！",
        character_version=1,
        comment_card=content_hash(card_candidate),
    )
    combo_brief = CommentCardWithGalleryImage(
        comment_card_sha256=content_hash(card_candidate),
        asset_id=meme["asset_id"],
        sha256=meme["sha256"],
    )
    store.execute(
        "UPDATE operation_image_jobs SET status='comment_card',brief=? WHERE job_id=?",
        (combo_brief.model_dump_json(), job["job_id"]),
    )
    store.execute(
        "UPDATE dynamic_posts SET image_ref=? WHERE id=?",
        (json.dumps({"job_id": job["job_id"]}), post_id),
    )

    loaded = dyn._post(post_id)
    assert loaded["comment_card"] is not None
    assert loaded["illustration"] == {"asset_id": meme["asset_id"], "sha256": meme["sha256"]}
    outgoing = dyn._outgoing(loaded, store.character("whale"))
    assert outgoing["comment_card_sha256"] == card_sha
    assert outgoing["meme_id"] == meme["asset_id"]
    assert outgoing["asset_sha256"] == meme["sha256"]

    published = await dyn.publish(post_id)
    assert published["status"] == "published"
    assert len(published_bodies) == 1
    req_dyn = published_bodies[0]["dyn_req"]
    assert req_dyn["scene"] == 2
    assert [p["img_src"] for p in req_dyn["pics"]] == [
        "https://i0.hdslb.com/bfs/new_dyn/card.png",
        "https://i0.hdslb.com/bfs/new_dyn/meme.png",
    ]
    assert len(published["image_uploads"]) == 2
    await adapter.close()


def import_asyncio_lock():
    import asyncio
    return asyncio.Lock()


def lambda_coro(val: str):
    async def _fn():
        return val
    return _fn


class _AsyncNullCtx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False
