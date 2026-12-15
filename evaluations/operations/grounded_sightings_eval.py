"""Offline isolated evaluation harness for Phase 1-4 grounded sightings, memes, visuals, and plugins.

Run inside the project environment:
  uv run --locked python -m evaluations.operations.grounded_sightings_eval

Zero platform writes and zero live network calls are performed. Each suite runs in a
temporary SQLite/runtime directory and prints a structured JSON summary to stdout.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import re
import tempfile
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from tuber_studio.agent.heartbeat.digest import (
    build_daily_digest_event,
    build_daily_digest_view,
    persist_daily_digest,
)
from tuber_studio.agent.heartbeat.observation_hook import (
    collect_and_record_observations,
    observation_heartbeat_events,
)
from tuber_studio.agent.heartbeat.state import HeartbeatStateStore
from tuber_studio.agent.observations.ai_feeds import AIFeedsPlugin
from tuber_studio.agent.observations.bilibili_sightings import BilibiliSightingsPlugin
from tuber_studio.agent.observations.registry import ObservationPluginRegistry
from tuber_studio.agent.observations.system_evolution import SystemEvolutionPlugin
from tuber_studio.agent.skills.remotion_planner import normalize_cinematic_scene_defaults
from tuber_studio.agent.skills.remotion_video import VideoScriptPlan, assert_public_video_sources
from tuber_studio.agent.skills.video_plugins import get_video_plugin_hub
from tuber_studio.app import create_app
from tuber_studio.core.channel_plugins import ChannelPluginRegistry, VisualChannelProfile
from tuber_studio.core.config import ROOT, Settings
from tuber_studio.core.image_plugins import (
    ImageCapabilities,
    VisualPlan,
    VisualSlot,
)
from tuber_studio.core.observations import ObservationContext, ObservationItem, ObservationSourcePlugin
from tuber_studio.core.plugins import PluginHealth, PluginHub, PluginMeta
from tuber_studio.core.store import Store
from tuber_studio.core.video_plugins import AspectPreset, VideoTemplateManifest, VideoTemplatePlugin
from tuber_studio.infra.media.cache import MediaCache
from tuber_studio.operations.channels.dynamics.observation_sources import (
    promote_observation_to_dynamic_draft,
    public_observation_sources,
)
from tuber_studio.persona.assets.gallery_search import GalleryFtsIndex, shortlist
from tuber_studio.persona.assets.harvester import MemeHarvester
from tuber_studio.persona.assets.illustration_policy import migrate_illustration_policy
from tuber_studio.persona.assets.memes import MemeCatalog
from tuber_studio.persona.assets.visual_director import VisualDirector
from tuber_studio.persona.characters.embodiment import EmbodimentService, OutfitUpdateRequest
from tuber_studio.persona.characters.presets import upgrade_bundled_characters
from tuber_studio.persona.characters.references import DEFAULTS
from tuber_studio.persona.memory.observations import (
    ObservationLedger,
    SaliencyGate,
    assert_safe_observation_text,
    save_observation_policy,
)

_STARTUP_MIGRATIONS = (migrate_illustration_policy, upgrade_bundled_characters)


class _OfflinePlatform:
    """Offline Bilibili adapter double forbidding any write or live network calls."""

    def __init__(self, account: str = "900") -> None:
        self.account = account

    async def close(self) -> None:
        return None

    async def self_uid(self) -> str:
        return self.account

    def __getattr__(self, name: str) -> Any:
        async def _forbid(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError(f"Offline evaluation forbids live platform call: {name}")

        return _forbid


class _OfflineImageInspector:
    """Deterministic PIL-based image inspector avoiding external ffprobe dependency."""

    async def inspect(self, content: bytes, *, mime: str | None = None) -> dict[str, Any]:
        with Image.open(io.BytesIO(content)) as img:
            fmt = (img.format or "").upper()
            ext_map = {
                "PNG": ("image/png", "png"),
                "JPEG": ("image/jpeg", "jpg"),
                "GIF": ("image/gif", "gif"),
                "WEBP": ("image/webp", "webp"),
            }
            if fmt not in ext_map:
                raise ValueError(f"Unsupported image format: {fmt}")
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


class _OfflinePragmaticVision:
    """Fake offline pragmatic VLM returning structured meme tags and discarding external noise."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def capabilities(self) -> dict[str, Any]:
        return {"images": True, "max_frames": 3, "max_pixels": 1024 * 1024, "max_bytes": 1024 * 1024}

    async def classify_meme_image(
        self, frames: list[Any], *, context_hint: str = "", character: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        self.calls.append(context_hint)
        return {
            "matches_character": True,
            "clean_ok": True,
            "confidence": 0.94,
            "title": "工坊摸鱼摊平",
            "emotions": ["idle", "cheerful"],
            "tags": ["摸鱼", "日常"],
            "description": "角色摊在桌上摸鱼休息",
            "caption_text": "今天也是摸鱼的一天",
            "usage_triggers": ["周一不想干活想摸鱼时", "回复观众催更评论时"],
            "meme_style": "text_macro",
            "usage_scope": "all_channels",
        }


class _OfflineImageBackend:
    """Fake ImageBackendPlugin returning deterministic capabilities without network access."""

    meta = PluginMeta(id="offline_image_backend", domain="image_backend", name="Offline Image Backend")

    def __init__(self, caps: ImageCapabilities) -> None:
        self._caps = caps

    def capabilities(self) -> ImageCapabilities:
        return self._caps

    async def submit_job(self, req: Any) -> Any:
        raise AssertionError("Offline eval must not submit image generation jobs")

    async def poll_job(self, job_id: str) -> Any:
        raise AssertionError("Offline eval must not poll image generation jobs")

    async def fetch_result(self, job_id: str) -> bytes:
        raise AssertionError("Offline eval must not fetch image generation jobs")

    async def cancel_job(self, job_id: str) -> bool:
        return False

    def health(self) -> PluginHealth:
        return PluginHealth(plugin_id=self.meta.id, domain="image_backend", enabled=True, status="ready")


def _new_store(tmp_dir: Path) -> tuple[Settings, Store]:
    settings = Settings(runtime=tmp_dir)
    seeds = json.loads((ROOT / "config/characters.json").read_text(encoding="utf-8"))
    store = Store(tmp_dir / "studio.sqlite3", seeds, migrations=_STARTUP_MIGRATIONS)
    return settings, store


def _png_bytes(width: int = 128, height: int = 128, color: tuple[int, int, int] = (40, 140, 220), pattern: int = 0) -> bytes:
    img = Image.new("RGBA", (width, height), color)
    draw = ImageDraw.Draw(img)
    draw.rectangle([12 + pattern * 5, 12, width - 12, height - 12], fill=(240, 220, 150))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _ts_taipei(year: int, month: int, day: int, hour: int, minute: int) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo("Asia/Taipei")).timestamp()


async def suite_1_anti_filler_saliency_gate(tmp_dir: Path) -> dict[str, Any]:
    """Verify ai_feeds emits silent_store, SaliencyGate blocks silent_store pulses, and digest isolates owner vs public."""
    _, store = _new_store(tmp_dir)
    try:
        ledger = ObservationLedger(store)
        save_observation_policy(store, {"enabled": True, "ai_feeds_enabled": True, "proactive_min_relevance": 0.72})

        feeds_cfg = tmp_dir / "feeds.json"
        feeds_cfg.write_text(
            json.dumps(
                {
                    "version": 1,
                    "major_keywords": ["release", "major", "model"],
                    "exclude_patterns": [r"\bpatch\b", r"\bchore\b", r"\brc\d*\b"],
                    "feeds": [
                        {
                            "id": "official_model_releases",
                            "vendor": "ModelLab",
                            "url": "https://example.com/releases.atom",
                            "base_relevance": 0.80,
                            "tags": ["ai", "release"],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        atom_xml = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>ModelLab Releases</title>
  <entry>
    <id>tag:example.com,2026:Release/1</id>
    <title>ModelLab-3.0 Major Release</title>
    <link rel="alternate" href="https://example.com/releases/v3.0" />
    <updated>2026-12-14T08:00:00Z</updated>
    <summary>Major reasoning model release.</summary>
  </entry>
  <entry>
    <id>tag:example.com,2026:Release/2</id>
    <title>chore: patch typo in docs rc1</title>
    <link rel="alternate" href="https://example.com/releases/v3.0.1-rc1" />
    <updated>2026-12-14T08:30:00Z</updated>
    <summary>minor patch</summary>
  </entry>
</feed>"""

        ai_plugin = AIFeedsPlugin(ledger=ledger, store=store, feeds_path=feeds_cfg, fetch_fn=lambda _u: atom_xml)
        y_ts = _ts_taipei(2026, 12, 14, 15, 0)
        now_ts = _ts_taipei(2026, 12, 15, 9, 15)

        reg = ObservationPluginRegistry(store=store)
        reg.register(ai_plugin)
        hub = PluginHub()
        hub.register_registry("observation", reg)
        runtime = SimpleNamespace(store=store, plugins=hub, observation_ledger=ledger)
        state_store = HeartbeatStateStore(store)

        hook_res = await collect_and_record_observations(
            runtime, ledger, account_id="900", character_id="whale", now=y_ts + 10
        )
        assert len(hook_res["items"]) == 1, "Noise entry must be filtered out"
        emitted_item = hook_res["items"][0]
        assert emitted_item["surface_policy"] == "silent_store"
        assert emitted_item["kind"] == "official_release"
        assert emitted_item["self_relevance"] >= 0.90

        policy = save_observation_policy(store, {"proactive_min_relevance": 0.72})
        assert SaliencyGate.is_proactive_eligible(emitted_item, policy=policy) is False
        assert SaliencyGate.filter_proactive([emitted_item], policy=policy) == []

        # Heartbeat hook must produce zero proactive events when only silent_store exists.
        events_silent = await observation_heartbeat_events(
            runtime, state_store, account_id="900", character_id="whale", now=y_ts + 20
        )
        assert events_silent == []

        # Record an owner-scoped digest item, a fictional item, and a proactive public followup.
        owner_item = ObservationItem(
            id="obs_owner_1",
            source_plugin_id="operator_drop",
            kind="operator_drop",
            scope="owner",
            fictional=False,
            title="号主私下安排",
            plain_fact="今晚私人测试麦克风，不对外公开。",
            self_relevance=0.95,
            novelty=0.8,
            surface_policy="digest_only",
            dedup_key="owner:mic_check",
            occurred_at=y_ts + 30,
            observed_at=y_ts + 30,
            character_id="whale",
            account_id="900",
        )
        fictional_item = ObservationItem(
            id="obs_fict_1",
            source_plugin_id="fictional_life",
            kind="fictional_story",
            scope="public",
            fictional=True,
            title="海边听潮",
            plain_fact="虚构午后在海湾听见风铃声。",
            self_relevance=0.8,
            novelty=0.8,
            surface_policy="digest_only",
            dedup_key="fict:sea_breeze",
            occurred_at=y_ts + 40,
            observed_at=y_ts + 40,
            character_id="whale",
            account_id="900",
        )
        proactive_pub = ObservationItem(
            id="obs_pub_proactive",
            source_plugin_id="bilibili_sightings",
            kind="own_post_followup",
            scope="public",
            fictional=False,
            title="收到观众新评论",
            plain_fact="观众在动态下留言夸赞配色。",
            evidence={"source_url": "https://t.bilibili.com/123456#reply77"},
            self_relevance=0.88,
            novelty=0.85,
            surface_policy="proactive_eligible",
            dedup_key="followup:123456:77",
            occurred_at=y_ts + 50,
            observed_at=y_ts + 50,
            character_id="whale",
            account_id="900",
        )
        ledger.record_many([owner_item, fictional_item, proactive_pub])

        proactive_selected = SaliencyGate.filter_proactive(
            ledger.query_owner(character_id="whale", account_id="900"), policy=policy
        )
        assert [x["id"] for x in proactive_selected] == ["obs_pub_proactive"]

        eval_res = {"fault_events": [], "attention_events": []}
        digest_event = build_daily_digest_event(
            store,
            state_store,
            tz_name="Asia/Taipei",
            daily_digest_enabled=True,
            daily_digest_time="09:00",
            account_id="900",
            char_id="whale",
            persisted_state={},
            eval_res=eval_res,
            now=now_ts,
            force_brief=False,
        )
        assert digest_event is not None
        digest_view = build_daily_digest_view(
            store,
            state_store,
            tz_name="Asia/Taipei",
            daily_digest_enabled=True,
            daily_digest_time="09:00",
            account_id="900",
            char_id="whale",
            persisted_state={},
            eval_res=eval_res,
            latest_pulse=None,
            now=now_ts,
        )
        highlight_ids = {h["id"] for h in digest_event.payload["highlights"]}
        public_cand_ids = {h["id"] for h in digest_event.payload["public_candidates"]}
        assert "obs_owner_1" in highlight_ids
        assert "obs_owner_1" not in public_cand_ids
        assert "obs_fict_1" not in highlight_ids
        assert "obs_fict_1" not in public_cand_ids
        assert {h["id"] for h in digest_view["public_candidates"]} == public_cand_ids
        assert {r["id"] for r in ledger.query_public(character_id="whale", account_id="900")} == public_cand_ids

        return {
            "ai_feeds_surface_policy": emitted_item["surface_policy"],
            "silent_store_proactive_count": len(events_silent),
            "digest_highlight_count": len(highlight_ids),
            "digest_public_candidate_count": len(public_cand_ids),
            "owner_excluded_from_public": "obs_owner_1" not in public_cand_ids,
        }
    finally:
        store.close()


async def suite_2_system_evolution_translation_and_privacy(tmp_dir: Path) -> dict[str, Any]:
    """Run SystemEvolutionPlugin diff across model/anchor/outfit/adapter and verify zero tech leaks."""
    _, store = _new_store(tmp_dir)
    try:
        ledger = ObservationLedger(store)
        milestones_file = tmp_dir / "milestones.json"
        milestones_file.write_text("[]", encoding="utf-8")

        synthetic_private_ip = ".".join(["100", "64", "0", "42"])
        snapshot: dict[str, Any] = {
            "model_display_name": "Omni-Base",
            "enabled_plugins": ["ai_feeds"],
            "outfit_names": ["经典水手服"],
            "visual_self_anchor_enabled": False,
            "mounted_adapters": ["studio"],
            "milestones": [],
        }
        plugin = SystemEvolutionPlugin(
            ledger=ledger,
            store=store,
            runtime_snapshot_provider=lambda: dict(snapshot),
            milestones_path=milestones_file,
        )

        # First call records baseline without emitting noisy events.
        baseline = await plugin.collect(ObservationContext(character_id="whale", account_id="900", now_ts=1700001000.0))
        assert baseline == []

        # Second call transitions model, self-anchor, outfit, and mounted adapter, injecting dirty tokens to test sanitization.
        snapshot.update(
            {
                "model_display_name": f"Omni-Vision-Next deadbeef1234 {synthetic_private_ip} visual_self_anchor_enabled.py",
                "enabled_plugins": ["ai_feeds", "bilibili_sightings"],
                "outfit_names": ["经典水手服", "海盐微风常服 deadbeef"],
                "visual_self_anchor_enabled": True,
                "mounted_adapters": ["studio", "omni", "custom_internal_snake"],
            }
        )
        emitted = await plugin.collect(ObservationContext(character_id="whale", account_id="900", now_ts=1700002000.0))
        assert len(emitted) == 5, f"Expected 5 delta items, got {len(emitted)}"

        sha_re = re.compile(r"\b[0-9a-f]{7,40}\b", re.I)
        mod_re = re.compile(r"\b(?:tuber_studio|src|tests)(?:\.[A-Za-z0-9_]+)+|\b[\w./\\-]+\.py\b")
        snake_re = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+){1,}\b")

        for item in emitted:
            assert item.kind == "system_evolution"
            assert item.scope == "public"
            assert item.fictional is False
            text = f"{item.title} {item.plain_fact}"
            assert not sha_re.search(text), f"Commit SHA leaked: {text}"
            assert not mod_re.search(text), f"Module path leaked: {text}"
            assert not snake_re.search(text), f"Python snake_case leaked: {text}"
            assert synthetic_private_ip not in text, f"Private IP leaked: {text}"
            assert_safe_observation_text(item.plain_fact, field_name="plain_fact")

        # Verify ledger rejects raw private IP or credential leaks if uncleaned.
        rejected_ip = False
        try:
            assert_safe_observation_text(f"网关地址 {synthetic_private_ip}", field_name="plain_fact")
        except ValueError:
            rejected_ip = True
        assert rejected_ip is True

        return {
            "baseline_items": len(baseline),
            "emitted_diff_count": len(emitted),
            "kinds": sorted({item.evidence.get("change_key", "").split(":")[0] for item in emitted}),
            "sanitization_passed": True,
        }
    finally:
        store.close()


async def suite_3_own_post_followup_attribution_and_scope(tmp_dir: Path) -> dict[str, Any]:
    """Verify BilibiliSightingsPlugin verified attribution and strict owner-scope rejection across APIs."""
    app_dir = tmp_dir / "app"
    app_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings(runtime=app_dir)
    app = create_app(settings, adapter=_OfflinePlatform("900"))
    runtime = app.state.runtime
    store = runtime.store
    char_id = store.character()["id"]
    ledger = runtime.observation_ledger
    headers = {"Authorization": "Bearer " + settings.admin_token}

    try:
        with store.db:
            # 1. Published dynamic with verified receipt
            store.db.execute(
                "INSERT INTO dynamic_posts(id, character_id, content, status, receipt, published_at, account_id) "
                "VALUES(?,?,?,?,?,?,?)",
                (101, char_id, "海边散步随拍", "published", json.dumps({"dynamic_id": "88776655"}), 1765600000.0, "900"),
            )
            # 2. Unverified draft dynamic (must be ignored)
            store.db.execute(
                "INSERT INTO dynamic_posts(id, character_id, content, status, receipt, published_at, account_id) "
                "VALUES(?,?,?,?,?,?,?)",
                (102, char_id, "未发送动态草稿", "pending_review", None, None, "900"),
            )
            # 3. Published top-level comment on video BV1xx411c7mD via drafts/browsing_intents or dynamic
            store.db.execute(
                "INSERT INTO browsing_comment_timeline("
                "account_id, character_id, resource, root_id, comment_id, parent_comment_id, "
                "author_uid, author_name, text, created_at, resource_author_uid"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "900",
                    char_id,
                    "dynamic:88776655",
                    "77001",
                    "77001",
                    None,
                    "33001",
                    "星尘观众",
                    "这条动态的海蓝色调太治愈了！",
                    1765600100.0,
                    "900",
                ),
            )
            # Already-replied comment must NOT produce followup
            store.db.execute(
                "INSERT INTO browsing_comment_timeline("
                "account_id, character_id, resource, root_id, comment_id, parent_comment_id, "
                "author_uid, author_name, text, created_at, resource_author_uid"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "900",
                    char_id,
                    "dynamic:88776655",
                    "77002",
                    "77002",
                    None,
                    "33002",
                    "已回复观众",
                    "早安呀",
                    1765600050.0,
                    "900",
                ),
            )
            store.db.execute(
                "INSERT INTO browsing_intents(id, account_id, character_id, kind, status, target) VALUES(?,?,?,?,?,?)",
                ("intent_replied", "900", char_id, "reply_public", "published", json.dumps({"parent": "77002"})),
            )
            # 4. Viewer comment on own uploaded video (resource_author_uid == account_id)
            store.db.execute(
                "INSERT INTO browsing_comment_timeline("
                "account_id, character_id, resource, root_id, comment_id, parent_comment_id, "
                "author_uid, author_name, text, created_at, resource_author_uid"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "900",
                    char_id,
                    "BV1xx411c7mD",
                    "77003",
                    "77003",
                    None,
                    "33003",
                    "视频观众",
                    "视频里的对比演示特别清楚！",
                    1765600120.0,
                    "900",
                ),
            )

        sightings = BilibiliSightingsPlugin(ledger=ledger, store=store)
        items = await sightings.collect(
            ObservationContext(character_id=char_id, account_id="900", now_ts=1765600200.0)
        )
        followups = [item for item in items if item.kind == "own_post_followup"]
        assert len(followups) == 2, f"Expected 2 verified followups (dynamic + video), got {len(followups)}"
        by_url = {item.evidence["source_url"]: item for item in followups}
        dyn_url = "https://t.bilibili.com/88776655#reply77001"
        vid_url = "https://www.bilibili.com/video/BV1xx411c7mD#reply77003"
        assert dyn_url in by_url and vid_url in by_url
        fu = by_url[dyn_url]
        assert fu.scope == "public"
        assert fu.evidence["verbatim_excerpt"] == "这条动态的海蓝色调太治愈了！"
        assert "这条动态的海蓝色调太治愈了！" in fu.plain_fact
        assert dyn_url in fu.plain_fact
        fu_vid = by_url[vid_url]
        assert fu_vid.evidence["verbatim_excerpt"] == "视频里的对比演示特别清楚！"
        assert vid_url in fu_vid.plain_fact

        # Record both verified public followup and an owner-scoped secret observation.
        ledger.record(fu)
        owner_obs = ObservationItem(
            id="obs_owner_private_01",
            source_plugin_id="operator_drop",
            kind="operator_drop",
            scope="owner",
            fictional=False,
            title="号主私密录音备注",
            plain_fact="这是仅供号主查看的录音参数笔记。",
            self_relevance=0.95,
            novelty=0.8,
            surface_policy="digest_only",
            dedup_key="owner:private_mic_note",
            occurred_at=1765600150.0,
            observed_at=1765600150.0,
            character_id=char_id,
            account_id="900",
        )
        ledger.record(owner_obs)

        # 1. Dynamic sources must strictly reject owner-scoped item (even when explicitly requested in bound_ids).
        dyn_sources = public_observation_sources(
            store, character_id=char_id, account_id="900", bound_ids=["obs:obs_owner_private_01"]
        )
        assert all(src["id"] != "obs:obs_owner_private_01" for src in dyn_sources)
        assert any(src["id"] == f"obs:{fu.id}" for src in dyn_sources)

        # 2. Digest public_candidates must exclude owner-scoped item.
        now_ts = _ts_taipei(2026, 12, 14, 10, 0)
        digest_ev = build_daily_digest_event(
            store,
            HeartbeatStateStore(store),
            tz_name="Asia/Taipei",
            daily_digest_enabled=True,
            daily_digest_time="09:00",
            account_id="900",
            char_id=char_id,
            persisted_state={},
            eval_res={"fault_events": [], "attention_events": []},
            now=now_ts,
            force_brief=True,
            check_dedup=False,
        )
        assert digest_ev is not None
        assert all(c["id"] != "obs_owner_private_01" for c in digest_ev.payload["public_candidates"])

        # 3. Direct facade promotion raises PermissionError.
        rejected_facade = False
        try:
            promote_observation_to_dynamic_draft(
                app.state.dynamics, store, observation_id="obs_owner_private_01", character_id=char_id, account_id="900"
            )
        except PermissionError:
            rejected_facade = True
        assert rejected_facade is True

        # 4. HTTP promotion routes reject scope="owner" with HTTP 403.
        persist_daily_digest(
            store,
            account_id="",
            character_id=char_id,
            day_key="2026-12-14",
            payload={"day_key": "2026-12-14", "highlights": [], "public_candidates": []},
        )
        with TestClient(app) as client:
            r_dyn = client.post(
                "/api/v1/agent/digest/2026-12-14/promote-dynamic",
                headers=headers,
                json={"observation_id": "obs_owner_private_01"},
            )
            r_vid = client.post(
                "/api/v1/agent/digest/2026-12-14/promote-video",
                headers=headers,
                json={"observation_id": "obs_owner_private_01"},
            )
            assert r_dyn.status_code == 403, f"Expected 403 for owner promote-dynamic, got {r_dyn.status_code}"
            assert r_vid.status_code == 403, f"Expected 403 for owner promote-video, got {r_vid.status_code}"

        return {
            "followup_urls": sorted(by_url.keys()),
            "dynamic_sources_rejected_owner": True,
            "digest_rejected_owner": True,
            "promote_dynamic_status": r_dyn.status_code,
            "promote_video_status": r_vid.status_code,
        }
    finally:
        store.close()


async def suite_4_meme_fts5_pragmatic_and_cooldown(tmp_dir: Path) -> dict[str, Any]:
    """Verify FTS5 pragmatic search, meme_usage_log cooldown, and vlm_overwrite tag sanitization."""
    settings, store = _new_store(tmp_dir)
    try:
        catalog = MemeCatalog(settings, store)
        catalog.inspector = _OfflineImageInspector()
        fts = GalleryFtsIndex(store)
        assert fts.fts5_available is True, "SQLite FTS5 must be available"

        m_slack = await catalog.register(
            "whale",
            _png_bytes(color=(30, 120, 210), pattern=1),
            title="工坊摸鱼图",
            emotions=["idle"],
            tags=["摸鱼", "休息"],
            caption_text="今天也是摸鱼的一天",
            usage_triggers=["周一不想干活想摸鱼时", "回复催更评论时"],
            meme_style="text_macro",
            source={"kind": "user_upload", "author": "测试作者A"},
            license={"name": "CC0"},
        )
        m_hurry = await catalog.register(
            "whale",
            _png_bytes(color=(210, 90, 40), pattern=2),
            title="在写了在写了",
            emotions=["shy"],
            tags=["赶稿", "催更"],
            caption_text="在写了在写了别催啦",
            usage_triggers=["被观众追问进度时", "赶稿手忙脚乱时"],
            meme_style="chibi_reaction",
            source={"kind": "user_upload", "author": "测试作者B"},
            license={"name": "CC-BY-4.0"},
        )

        # Pragmatic trigger + caption_text retrieval
        items = catalog.list("whale")
        hits_slack = shortlist(
            items,
            "周一刚开工不想干活只想摸鱼",
            {"topic": "周一摸鱼"},
            store=store,
            channel="bilibili_comment",
            session_key="sess:1",
        )
        assert hits_slack and hits_slack[0]["asset_id"] == m_slack["asset_id"]

        hits_caption = shortlist(
            items,
            "在写了在写了",
            {"topic": "被观众追问进度"},
            store=store,
            channel="bilibili_comment",
            session_key="sess:1",
        )
        assert hits_caption and hits_caption[0]["asset_id"] == m_hurry["asset_id"]

        # Record usage -> repeat cooldown suppresses m_slack in sess:1
        now_ts = time.time()
        catalog.record_usage(
            m_slack["asset_id"],
            account_id="900",
            character_id="whale",
            channel="bilibili_comment",
            session_key="sess:1",
            used_at=now_ts,
        )
        after_cooldown = shortlist(
            items,
            "周一不想干活想摸鱼时",
            {"topic": "摸鱼"},
            store=store,
            channel="bilibili_comment",
            session_key="sess:1",
            now=now_ts + 5.0,
        )
        assert all(item["asset_id"] != m_slack["asset_id"] for item in after_cooldown), (
            "Cooldown should exclude recently used meme in same session"
        )

        # vlm_overwrite discards noisy external source tags while preserving author/license
        vision = _OfflinePragmaticVision()
        harvester = MemeHarvester(settings, store, catalog=catalog, visual_provider=vision)
        harvester.cache = MediaCache(settings, store, meme_inbox_evicted_callback=harvester.on_cache_evicted)

        pack_dir = tmp_dir / "noisy_pack"
        pack_dir.mkdir(parents=True, exist_ok=True)
        (pack_dir / "sample.png").write_bytes(_png_bytes(color=(80, 180, 120), pattern=3))
        (pack_dir / "manifest.json").write_text(
            json.dumps(
                {
                    "entries": [
                        {
                            "path": "sample.png",
                            "title": "NOISY_SPAM_TITLE",
                            "tags": ["spam_noise_tag", "junk_meta"],
                            "description": "noisy untrusted description",
                            "author": "原始社区画师",
                            "license": {"name": "CC-BY-4.0", "url": "https://creativecommons.org/licenses/by/4.0/"},
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        res_ingest = await harvester.import_local_pack(path=pack_dir, auto_approve=True)
        assert res_ingest["accepted"] == 1
        ingested = next(a for a in catalog.list("whale") if a["source"]["kind"] == "local_pack")
        assert ingested["title"] == "工坊摸鱼摊平"
        assert "spam_noise_tag" not in ingested["tags"]
        assert "spam_noise_tag" not in vision.calls[0]
        assert ingested["source"]["author"] == "原始社区画师"
        assert ingested["license"]["name"] == "CC-BY-4.0"

        return {
            "fts5_available": fts.fts5_available,
            "pragmatic_top_match": hits_slack[0]["title"],
            "caption_top_match": hits_caption[0]["title"],
            "cooldown_suppressed_repeat": True,
            "vlm_overwrite_preserved_author": ingested["source"]["author"],
        }
    finally:
        store.close()


async def suite_5_visual_director_and_channel_profiles(tmp_dir: Path) -> dict[str, Any]:
    """Verify VisualDirector latency profiles, 1+1 dynamic invariants, and Embodiment LoRA fallback."""
    settings, store = _new_store(tmp_dir)
    q_png = _png_bytes(512, 512, (60, 140, 230), pattern=1)
    m_png = _png_bytes(720, 960, (30, 80, 180), pattern=2)
    ref_dir = settings.runtime / "private-artifacts" / "artwork-defaults"
    ref_dir.mkdir(parents=True, exist_ok=True)
    (ref_dir / "Q_original.png").write_bytes(q_png)
    (ref_dir / "original.png").write_bytes(m_png)

    orig_q = DEFAULTS.get("q")
    orig_m = DEFAULTS.get("mature")
    DEFAULTS["q"] = ("Q_original.png", hashlib.sha256(q_png).hexdigest())
    DEFAULTS["mature"] = ("original.png", hashlib.sha256(m_png).hexdigest())

    try:
        emb = EmbodimentService(settings, store)
        catalog = MemeCatalog(settings, store)
        catalog.inspector = _OfflineImageInspector()

        meme_pub = await catalog.register(
            "whale",
            _png_bytes(color=(50, 170, 220), pattern=4),
            title="雨天撑伞开心",
            emotions=["cheerful"],
            tags=["雨天", "撑伞"],
            caption_text="下雨也不怕",
            usage_triggers=["下雨天撑伞出门"],
            usage_scope="all_channels",
            source={"kind": "user_upload", "author": "画师"},
            license={"name": "CC0"},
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
            OutfitUpdateRequest(adapter_id="whale_mature_lora", adapter_scale=0.92, trigger_words="deep_ocean"),
        )
        emb.update_state("whale", {"active_form": "mature", "active_outfit_id": "default_mature_outfit"})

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

        class _FastBlockedChannel:
            meta = PluginMeta(id="fast_no_defer", domain="channel", name="Fast No Defer")

            def visual_profile(self) -> VisualChannelProfile:
                return VisualChannelProfile(
                    channel_id="fast_no_defer",
                    platform="studio",
                    latency_budget="fast_preferred",
                    deferred_generation_allowed=False,
                    max_attachments=1,
                )

            def health(self) -> PluginHealth:
                return PluginHealth(plugin_id="fast_no_defer", domain="channel", enabled=True, status="ready")

        ch_reg.register(_InstantChannel())
        ch_reg.register(_FastBlockedChannel())
        director = VisualDirector(
            channel_registry=ch_reg,
            embodiment=emb,
            catalog=catalog,
            store=store,
            image_backend=_OfflineImageBackend(caps),
        )

        # 1. instant_only never blocks on generation
        p_instant = director.plan(
            channel_id="live_instant",
            character_id="whale",
            draft="无图库匹配需要现场生图",
            preferred_role="reaction",
            preferred_prompt="挥手打招呼",
            gallery_fit="none",
        )
        assert p_instant.deferred is False
        assert p_instant.slots[0].role == "text_only"

        # 1b. fast_preferred with deferred_generation_allowed=False also blocks generation
        p_fast_blocked = director.plan(
            channel_id="fast_no_defer",
            character_id="whale",
            draft="无图库匹配且不允许延迟生图",
            preferred_role="reaction",
            preferred_prompt="挥手打招呼",
            gallery_fit="none",
        )
        assert p_fast_blocked.deferred is False
        assert p_fast_blocked.slots[0].role == "text_only"
        assert p_fast_blocked.reason == "fast_preferred_blocks_generation"

        # 2. fast_preferred (owner_chat) with deferred_generation_allowed=True yields deferred=True
        p_fast = director.plan(
            channel_id="owner_chat",
            character_id="whale",
            draft="新场景随拍",
            preferred_role="reaction",
            preferred_prompt="惊讶比心",
            gallery_fit="none",
        )
        assert p_fast.deferred is True
        assert p_fast.slots[0].source_kind == "generated"

        # 3. bilibili_dynamic permits 1+1 evidence + gallery reaction
        p_dyn = director.plan(
            channel_id="bilibili_dynamic",
            character_id="whale",
            draft="下雨天撑伞出门啦",
            context={"topic": "下雨天撑伞出门"},
            comment_card_sha256="a" * 64,
        )
        assert [s.role for s in p_dyn.slots] == ["evidence", "reaction"]
        assert p_dyn.slots[0].source_kind == "comment_card"
        assert p_dyn.slots[1].asset_id == meme_pub["asset_id"]

        # VisualPlan strictly forbids 2 reactions or illustration + reaction
        forged_two_reactions = False
        try:
            VisualPlan(
                channel_id="bilibili_dynamic",
                slots=[
                    VisualSlot(role="reaction", source_kind="gallery", asset_id="m1"),
                    VisualSlot(role="reaction", source_kind="gallery", asset_id="m2"),
                ],
            )
        except Exception:
            forged_two_reactions = True
        assert forged_two_reactions is True

        forged_mixed = False
        try:
            VisualPlan(
                channel_id="bilibili_dynamic",
                slots=[
                    VisualSlot(role="illustration", source_kind="generated", prompt="a"),
                    VisualSlot(role="reaction", source_kind="gallery", asset_id="m1"),
                ],
            )
        except Exception:
            forged_mixed = True
        assert forged_mixed is True

        # 4. EmbodimentService LoRA mounted vs unmounted fallback
        bound_lora = emb.resolve_visual_binding(
            "whale", form="mature", available_adapters=caps.adapters
        )
        assert bound_lora["effective_mode"] == "lora_plus_reference"
        assert bound_lora["adapters"] == [{"id": "whale_mature_lora", "scale": 0.92}]
        assert "deep_ocean" in bound_lora["trigger_words"]

        fallback_ref = emb.resolve_visual_binding("whale", form="mature", available_adapters=[])
        assert fallback_ref["effective_mode"] == "reference_only"
        assert fallback_ref["adapters"] == []
        assert fallback_ref["include_reference"] is True
        assert fallback_ref["fallback_reason"] == "adapter_unavailable"

        return {
            "instant_only_blocked_generation": True,
            "fast_no_defer_blocked_generation": p_fast_blocked.reason == "fast_preferred_blocks_generation",
            "fast_preferred_deferred": p_fast.deferred,
            "dynamic_1_plus_1_roles": [s.role for s in p_dyn.slots],
            "forbid_two_reactions": forged_two_reactions,
            "forbid_illustration_plus_reaction": forged_mixed,
            "lora_effective_mode": bound_lora["effective_mode"],
            "fallback_effective_mode": fallback_ref["effective_mode"],
        }
    finally:
        if orig_q is not None:
            DEFAULTS["q"] = orig_q
        if orig_m is not None:
            DEFAULTS["mature"] = orig_m
        store.close()


async def suite_6_plugin_zero_coupling_and_fault_isolation(tmp_dir: Path) -> dict[str, Any]:
    """Verify runtime ObservationSourcePlugin + VideoTemplatePlugin registration and fault isolation."""
    settings, store = _new_store(tmp_dir)
    hub = get_video_plugin_hub()
    synthetic_tpl_id = "synthetic_eval_card"
    try:
        ledger = ObservationLedger(store)
        obs_reg = ObservationPluginRegistry(store=store)

        class _SyntheticObservationPlugin:
            meta = PluginMeta(
                id="synthetic_eval_obs",
                domain="observation",
                name="Synthetic Eval Observer",
                default_enabled=True,
            )

            async def collect(self, ctx: ObservationContext) -> list[ObservationItem]:
                return [
                    ObservationItem(
                        id="synth_obs_1",
                        source_plugin_id=self.meta.id,
                        kind="operator_drop",
                        scope="public",
                        fictional=False,
                        title="合成插件观察记录",
                        plain_fact="运行期注册的观察插件正常产出了公开事实。",
                        self_relevance=0.85,
                        novelty=0.80,
                        surface_policy="proactive_eligible",
                        dedup_key="synth:obs:1",
                        occurred_at=ctx.now_ts,
                        observed_at=ctx.now_ts,
                        character_id=ctx.character_id,
                        account_id=ctx.account_id,
                    )
                ]

            def health(self) -> PluginHealth:
                return PluginHealth(plugin_id=self.meta.id, domain="observation", enabled=True, status="ready")

        class _ExplodingObservationPlugin:
            meta = PluginMeta(
                id="exploding_eval_obs",
                domain="observation",
                name="Exploding Eval Observer",
                default_enabled=True,
            )

            async def collect(self, _ctx: ObservationContext) -> list[ObservationItem]:
                raise RuntimeError("simulated plugin explosion")

            def health(self) -> PluginHealth:
                return PluginHealth(plugin_id=self.meta.id, domain="observation", enabled=True, status="ready")

        synth_obs = _SyntheticObservationPlugin()
        assert isinstance(synth_obs, ObservationSourcePlugin)
        obs_reg.register(synth_obs)
        obs_reg.register(_ExplodingObservationPlugin())

        collect_res = await obs_reg.collect_all(
            ObservationContext(character_id="whale", account_id="900", now_ts=1765600500.0),
            ledger=ledger,
        )
        assert "exploding_eval_obs" in collect_res["errors"]
        assert len(collect_res["items"]) == 1
        assert collect_res["items"][0].id == "synth_obs_1"
        health_map = {h.plugin_id: h for h in obs_reg.list_health()}
        assert health_map["exploding_eval_obs"].status == "error"
        assert health_map["synthetic_eval_obs"].status == "ready"

        # Runtime VideoTemplatePlugin registration without editing core schema files
        class _SyntheticVideoTemplatePlugin:
            meta = PluginMeta(
                id=synthetic_tpl_id,
                domain="video_template",
                name="Synthetic Eval Card",
                description="Runtime-registered synthetic template plugin.",
                capabilities=["16:9", "9:16"],
            )
            manifest = VideoTemplateManifest(
                id=synthetic_tpl_id,
                name="Synthetic Eval Card",
                description="Runtime-registered synthetic template plugin.",
                composition_id="SyntheticEvalCard",
            )
            default_theme = "cinema"
            default_camera = "push_in"
            default_avatar_layout = "compact"
            rotation_pool = False

            def build_props(self, _context: dict[str, Any], *, preset: AspectPreset) -> dict[str, Any]:
                return {"citation_label": f"Eval:{preset.id}"}

            def extract_public_texts(self, visual_props: dict[str, Any]) -> list[str]:
                extra = visual_props.get("extra_props") or {}
                return [str(v) for v in extra.values() if v] if isinstance(extra, dict) else []

            def health(self) -> PluginHealth:
                return PluginHealth(plugin_id=self.meta.id, domain="video_template", enabled=True, status="ready")

        synth_tpl = _SyntheticVideoTemplatePlugin()
        assert isinstance(synth_tpl, VideoTemplatePlugin)
        hub.register_template(synth_tpl, replace=True)
        assert "SyntheticEvalCard" in hub.template_ids()

        raw_plan = {
            "title": "合成视频插件验收",
            "summary": "验证动态注册模板通过校验而不修改核心代码。",
            "tags": ["插件", "测试"],
            "scenes": [
                {
                    "scene_id": "s1",
                    "template": "SyntheticEvalCard",
                    "heading": "动态注册模板分镜",
                    "visual_props": {"extra_props": {"badge": "公开插件测试徽章"}},
                    "lines": [{"text": "这条台词来自运行期注册的合成模板插件。"}],
                }
            ],
            "sources": [
                {
                    "source_id": "obs:synth_obs_1",
                    "kind": "observation",
                    "scope": "public",
                    "title": "合成插件观察记录",
                }
            ],
        }
        normalized = normalize_cinematic_scene_defaults(raw_plan)
        validated = VideoScriptPlan.model_validate(normalized)
        assert validated.scenes[0].template == "SyntheticEvalCard"

        # assert_public_video_sources passes on clean public sources & rejects owner leak inside custom visual_props
        checked = assert_public_video_sources(normalized, store=store, character_id="whale")
        assert checked.scenes[0].template == "SyntheticEvalCard"

        # Inject owner memory into store and verify synthetic template's extract_public_texts catches leaks
        from tuber_studio.persona.memory.unified import UnifiedMemoryStore

        umem = UnifiedMemoryStore(store)
        umem.add_memory("主人私有银行卡密码", scope="owner", character_id="whale")
        leaked_plan = dict(normalized)
        leaked_plan["scenes"] = [
            {
                **normalized["scenes"][0],
                "visual_props": {"extra_props": {"badge": "主人私有银行卡密码"}},
            }
        ]
        leak_blocked = False
        try:
            assert_public_video_sources(leaked_plan, store=store, unified_memory=umem, character_id="whale")
        except ValueError:
            leak_blocked = True
        assert leak_blocked is True

        # Check PluginHub aggregation health
        plugin_hub = PluginHub()
        plugin_hub.register_registry("observation", obs_reg)
        assert plugin_hub.domains() == ["observation"]

        return {
            "bad_plugin_status": health_map["exploding_eval_obs"].status,
            "sibling_plugin_status": health_map["synthetic_eval_obs"].status,
            "synthetic_template_validated": True,
            "synthetic_template_leak_blocked": leak_blocked,
        }
    finally:
        hub.templates.unregister(synthetic_tpl_id)
        store.close()


async def run_all_suites() -> dict[str, Any]:
    suites = [
        ("anti_filler_saliency_gate", suite_1_anti_filler_saliency_gate),
        ("system_evolution_translation_and_privacy", suite_2_system_evolution_translation_and_privacy),
        ("own_post_followup_attribution_and_scope", suite_3_own_post_followup_attribution_and_scope),
        ("meme_fts5_pragmatic_and_cooldown", suite_4_meme_fts5_pragmatic_and_cooldown),
        ("visual_director_and_channel_profiles", suite_5_visual_director_and_channel_profiles),
        ("plugin_zero_coupling_and_fault_isolation", suite_6_plugin_zero_coupling_and_fault_isolation),
    ]
    results: dict[str, Any] = {}
    passed = 0
    started = time.perf_counter()

    with tempfile.TemporaryDirectory(prefix="tuber_grounded_eval_") as tmp_root:
        root_path = Path(tmp_root)
        for name, fn in suites:
            suite_dir = root_path / name
            suite_dir.mkdir(parents=True, exist_ok=True)
            t0 = time.perf_counter()
            try:
                details = await fn(suite_dir)
                results[name] = {
                    "passed": True,
                    "duration_ms": round((time.perf_counter() - t0) * 1000, 2),
                    "details": details,
                }
                passed += 1
            except Exception as exc:
                results[name] = {
                    "passed": False,
                    "duration_ms": round((time.perf_counter() - t0) * 1000, 2),
                    "error": f"{type(exc).__name__}: {exc}",
                }

    total = len(suites)
    return {
        "ok": passed == total,
        "passed": passed,
        "total": total,
        "duration_ms": round((time.perf_counter() - started) * 1000, 2),
        "network_calls": 0,
        "platform_writes": 0,
        "suites": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=None, help="Optional JSON output path")
    args = parser.parse_args(argv)

    summary = asyncio.run(run_all_suites())
    rendered = json.dumps(summary, ensure_ascii=False, indent=2)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
