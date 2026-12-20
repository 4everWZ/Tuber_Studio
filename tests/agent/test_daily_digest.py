"""Tests for Phase 2 Part B: observation hook, dual-track daily digest, and /api/v1/agent/observations|digest routes."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from tests.support.operations_helpers import ControlledPlatform
from tuber_studio.agent.heartbeat import HeartbeatService
from tuber_studio.agent.heartbeat.digest import (
    build_daily_digest_event,
    build_daily_digest_view,
    get_daily_digest,
    list_daily_digest_history,
    persist_daily_digest,
)
from tuber_studio.agent.heartbeat.observation_hook import collect_and_record_observations
from tuber_studio.agent.skills.remotion_assets import PublicSourceRef
from tuber_studio.agent.skills.remotion_video import PlanVideoScriptArgs
from tuber_studio.app import create_app
from tuber_studio.core.observations import ObservationContext, ObservationItem
from tuber_studio.core.plugins import PluginHealth, PluginMeta
from tuber_studio.persona.control_specs import fictional_life_enabled
from tuber_studio.persona.memory.observations import ObservationLedger, save_observation_policy


def _ts_taipei(year: int, month: int, day: int, hour: int, minute: int) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo("Asia/Taipei")).timestamp()


def _obs_item(
    *,
    item_id: str,
    kind: str = "system_evolution",
    scope: str = "public",
    fictional: bool = False,
    surface_policy: str = "proactive_eligible",
    self_relevance: float = 0.85,
    title: str = "更新了日常衣橱",
    plain_fact: str = "新添了一套浅蓝色常服造型，可以在日常画图时用上。",
    dedup_key: str | None = None,
    character_id: str = "whale",
    account_id: str = "900",
    observed_at: float = 1765680000.0,
    evidence: dict | None = None,
) -> ObservationItem:
    return ObservationItem(
        id=item_id,
        source_plugin_id=kind if kind in {"system_evolution", "operator_drop"} else "bilibili_sightings",
        kind=kind,  # type: ignore[arg-type]
        scope=scope,  # type: ignore[arg-type]
        fictional=fictional,
        title=title,
        plain_fact=plain_fact,
        evidence=evidence or {},
        self_relevance=self_relevance,
        novelty=0.8,
        surface_policy=surface_policy,  # type: ignore[arg-type]
        dedup_key=dedup_key or f"dedup:{item_id}",
        occurred_at=observed_at,
        observed_at=observed_at,
        character_id=character_id,
        account_id=account_id,
        tags=[kind],
    )


def _clean_snapshot(account_id: str = "900") -> dict:
    return {
        "account_id": account_id,
        "control_state": "running",
        "account_error": None,
        "credentials_configured": True,
        "discovery": {"state": "running", "enabled": True, "error": None, "read_cooldown_until": None},
        "inbox": {
            "state": "running",
            "enabled": True,
            "pending_events": 0,
            "dm_enabled": True,
            "dm_error": None,
            "dm_pending": 0,
            "dm_pending_ids": [],
            "dm_latest_created_at": 0.0,
        },
        "dynamics": {
            "enabled": True,
            "auto_publish": False,
            "pending_review": 0,
            "pending_ids": [],
            "pending_latest_created_at": 0.0,
            "uncertain": 0,
            "error": None,
        },
        "writes": {"uncertain_count": 0, "uncertain_ids": []},
        "hot_topics": [],
    }


def test_plugin_wiring_registers_observation_plugins_and_keeps_fictional_off(settings):
    app = create_app(settings, adapter=ControlledPlatform())
    runtime = app.state.runtime
    assert isinstance(runtime.observation_ledger, ObservationLedger)
    registry = runtime.plugins.get_registry("observation")
    assert registry is not None
    ids = {meta.id for meta in registry.list_meta()}
    assert ids == {
        "system_evolution", "ai_feeds", "bilibili_sightings", "operator_drop", "fictional_life",
        "business_calendar",
        "desktop_perception",
        "resource_changes", "platform_campaigns",
    }
    assert registry.is_enabled("fictional_life") is False
    assert fictional_life_enabled(runtime.store) is False


async def test_observation_hook_isolates_plugins_respects_policy_and_blocks_silent_store(settings):
    clock_now = [_ts_taipei(2026, 12, 14, 14, 0)]
    app = create_app(settings, adapter=ControlledPlatform())
    runtime = app.state.runtime
    store = runtime.store
    char_id = store.character()["id"]
    ledger = runtime.observation_ledger

    registry = runtime.plugins.get_registry("observation")
    # Disable network feed polling in test and register synthetic plugins.
    registry.set_enabled("ai_feeds", False)
    registry.set_enabled("system_evolution", False)
    registry.set_enabled("bilibili_sightings", False)

    class _SilentAndProactivePlugin:
        meta = PluginMeta(id="test_obs_source", domain="observation", name="测试观察源", default_enabled=True)

        async def collect(self, ctx: ObservationContext):
            return [
                _obs_item(
                    item_id="silent_release_1",
                    kind="official_release",
                    scope="public",
                    surface_policy="silent_store",
                    self_relevance=0.95,
                    title="DeepSeek: DeepSeek-V3.2 Released",
                    plain_fact="DeepSeek 官方发布了新版本，支持更长上下文。",
                    character_id=ctx.character_id,
                    account_id=ctx.account_id,
                    observed_at=ctx.now_ts,
                    evidence={"url": "https://github.com/deepseek-ai/DeepSeek-V3/releases/tag/v3.2"},
                ),
                _obs_item(
                    item_id="followup_1",
                    kind="own_post_followup",
                    scope="public",
                    surface_policy="proactive_eligible",
                    self_relevance=0.88,
                    title="收到「海盐」在动态下的新评论",
                    plain_fact="观众「海盐」在我的动态下评论：「今天这个浅海配色太好看了！」",
                    character_id=ctx.character_id,
                    account_id=ctx.account_id,
                    observed_at=ctx.now_ts,
                    evidence={
                        "comment_id": "998877",
                        "dynamic_id": "112233",
                        "source_url": "https://t.bilibili.com/112233#reply998877",
                        "author_name": "海盐",
                        "verbatim_excerpt": "今天这个浅海配色太好看了！",
                    },
                ),
            ]

        def health(self) -> PluginHealth:
            return PluginHealth(plugin_id=self.meta.id, domain="observation", enabled=True, status="ready")

    class _BrokenObsPlugin:
        meta = PluginMeta(id="broken_test_obs", domain="observation", name="故障测试源", default_enabled=True)

        async def collect(self, _ctx: ObservationContext):
            raise RuntimeError("boom in plugin")

        def health(self) -> PluginHealth:
            return PluginHealth(plugin_id=self.meta.id, domain="observation", enabled=True, status="ready")

    registry.register(_SilentAndProactivePlugin())
    registry.register(_BrokenObsPlugin())

    # Disabled policy skips cleanly.
    save_observation_policy(store, {"enabled": False})
    disabled_res = await collect_and_record_observations(runtime, ledger, account_id="900", character_id=char_id, now=clock_now[0])
    assert disabled_res["enabled"] is False
    assert disabled_res["items"] == []

    # Re-enable policy -> runs isolated plugins, records all, filters proactive only.
    save_observation_policy(store, {"enabled": True, "proactive_min_relevance": 0.72})
    hb = HeartbeatService(runtime, store, clock=lambda: clock_now[0])
    hb.configure({
        "pulse_cooldown_seconds": 0.0,
        "max_pulses_per_day": 0,
        "max_unreplied_pulses": 0,
        "quiet_hours_start": "",
        "quiet_hours_end": "",
        "daily_digest_enabled": False,
    })

    tick1 = await hb.tick(snapshot=_clean_snapshot("900"))
    assert tick1["pulse"] is not None
    assert "巡检完成" not in tick1["pulse"]["brief"]
    assert "心跳巡检" not in tick1["pulse"]["brief"]
    assert "海盐" in tick1["pulse"]["brief"] or "动态" in tick1["pulse"]["brief"]

    # silent_store item was recorded in ledger but NEVER emitted a pulse.
    stored_pub = ledger.query_public(character_id=char_id, account_id="900")
    assert {r["id"] for r in stored_pub} == {"silent_release_1", "followup_1"}
    pulses = hb.list_pulses(character_id=char_id, account_id="900")
    assert len(pulses) == 1
    assert "silent_release_1" not in str(pulses[0])

    # A failed invocation degrades only its own plugin.
    health_by_id = {h.plugin_id: h for h in registry.list_health()}
    assert health_by_id["broken_test_obs"].status == "degraded"
    assert health_by_id["test_obs_source"].status == "ready"

    # Second tick does NOT re-emit the same proactive observation.
    clock_now[0] += 1200.0
    tick2 = await hb.tick(snapshot=_clean_snapshot("900"))
    assert tick2["pulse"] is None

    # Only silent_store items -> zero pulses emitted.
    registry.unregister("test_obs_source")
    registry.unregister("broken_test_obs")

    class _OnlySilentPlugin:
        meta = PluginMeta(id="only_silent", domain="observation", name="静默源", default_enabled=True)

        async def collect(self, ctx: ObservationContext):
            return [
                _obs_item(
                    item_id="silent_only_2",
                    kind="official_release",
                    scope="public",
                    surface_policy="silent_store",
                    self_relevance=0.99,
                    title="Qwen3 Major Release",
                    plain_fact="Qwen 官方发布了新版开源模型。",
                    character_id=ctx.character_id,
                    account_id=ctx.account_id,
                    observed_at=ctx.now_ts,
                )
            ]

        def health(self) -> PluginHealth:
            return PluginHealth(plugin_id=self.meta.id, domain="observation", enabled=True, status="ready")

    registry.register(_OnlySilentPlugin())
    clock_now[0] += 1200.0
    tick3 = await hb.tick(snapshot=_clean_snapshot("900"))
    assert tick3["pulse"] is None


def test_dual_track_daily_digest_isolates_owner_and_persists_idempotently(settings):
    app = create_app(settings, adapter=ControlledPlatform())
    runtime = app.state.runtime
    store = runtime.store
    char_id = store.character()["id"]
    ledger = runtime.observation_ledger

    now_ts = _ts_taipei(2026, 12, 14, 9, 15)
    y_ts = _ts_taipei(2026, 12, 13, 15, 0)

    ledger.record_many([
        _obs_item(
            item_id="obs_sys_pub",
            kind="system_evolution",
            scope="public",
            surface_policy="proactive_eligible",
            self_relevance=0.86,
            title="衣橱新添了冬日大衣",
            plain_fact="我的衣橱新添了冬日大衣造型，画日常图时能换上这身了。",
            character_id=char_id,
            account_id="900",
            observed_at=y_ts + 10,
            evidence={"change_key": "outfits:winter_coat"},
        ),
        _obs_item(
            item_id="obs_owner_secret",
            kind="operator_drop",
            scope="owner",
            surface_policy="digest_only",
            self_relevance=0.92,
            title="号主私下歌单备忘",
            plain_fact="这是号主私下记的歌单安排，不对外公开。",
            character_id=char_id,
            account_id="900",
            observed_at=y_ts + 20,
        ),
        _obs_item(
            item_id="obs_followup_pub",
            kind="own_post_followup",
            scope="public",
            surface_policy="proactive_eligible",
            self_relevance=0.84,
            title="收到观众「小墨」的新评论",
            plain_fact="观众「小墨」在我的动态下评论：「这套配色很有海洋感！」",
            character_id=char_id,
            account_id="900",
            observed_at=y_ts + 30,
            evidence={
                "comment_id": "556677",
                "dynamic_id": "889900",
                "source_url": "https://t.bilibili.com/889900#reply556677",
                "author_name": "小墨",
                "verbatim_excerpt": "这套配色很有海洋感！",
                "preferred_visual_hint": "chibi_reaction",
            },
        ),
        _obs_item(
            item_id="obs_release_pub",
            kind="official_release",
            scope="public",
            surface_policy="silent_store",
            self_relevance=0.78,
            title="DeepSeek: DeepSeek-R2 Release",
            plain_fact="DeepSeek 官方发布了 R2 版本模型。",
            character_id=char_id,
            account_id="900",
            observed_at=y_ts + 40,
            evidence={"url": "https://github.com/deepseek-ai/DeepSeek-V3/releases/tag/v2.0"},
        ),
    ])

    hb = HeartbeatService(runtime, store, clock=lambda: now_ts)
    eval_res = {"fault_events": [], "attention_events": []}
    event = build_daily_digest_event(
        store,
        hb.state_store,
        tz_name="Asia/Taipei",
        daily_digest_enabled=True,
        daily_digest_time="09:00",
        account_id="900",
        char_id=char_id,
        persisted_state={},
        eval_res=eval_res,
        now=now_ts,
        force_brief=False,
    )
    assert event is not None
    payload = event.payload
    assert len(payload["highlights"]) == 4
    assert all(h["fictional"] is False for h in payload["highlights"])
    # Owner item appears in owner highlights but NEVER in public_candidates.
    assert any(h["id"] == "obs_owner_secret" and h["scope"] == "owner" for h in payload["highlights"])
    pub_ids = {h["id"] for h in payload["public_candidates"]}
    assert pub_ids == {"obs_sys_pub", "obs_followup_pub", "obs_release_pub"}
    assert "obs_owner_secret" not in pub_ids
    assert payload["narrative_brief"]
    assert "巡检完成" not in payload["narrative_brief"]
    assert payload["illustration_candidate"]["eligible"] is True
    assert payload["illustration_candidate"]["preferred_variant"] in {"mature", "q"}
    assert payload["illustration_candidate"]["prompt_hint"]

    # Custom brief_generator hook works and is sanitized.
    custom_view = build_daily_digest_view(
        store,
        hb.state_store,
        tz_name="Asia/Taipei",
        daily_digest_enabled=True,
        daily_digest_time="09:00",
        account_id="900",
        char_id=char_id,
        persisted_state={},
        eval_res=eval_res,
        latest_pulse=None,
        now=now_ts,
        brief_generator=lambda ctx: f"今天记下了 {len(ctx['highlights'])} 条小事，还换了冬日大衣。",
    )
    assert custom_view["narrative_brief"] == "今天记下了 4 条小事，还换了冬日大衣。"
    assert "delivered" in custom_view and "faults" in custom_view and "emitted_today" in custom_view

    # Disabling daily_digest_illustration_enabled flips illustration_candidate.eligible to False.
    save_observation_policy(store, {"daily_digest_illustration_enabled": False})
    view_no_ill = build_daily_digest_view(
        store,
        hb.state_store,
        tz_name="Asia/Taipei",
        daily_digest_enabled=True,
        daily_digest_time="09:00",
        account_id="900",
        char_id=char_id,
        persisted_state={},
        eval_res=eval_res,
        latest_pulse=None,
        now=now_ts,
    )
    assert view_no_ill["illustration_candidate"]["eligible"] is False
    assert view_no_ill["illustration_candidate"]["reason"] == "daily_digest_illustration_disabled"

    # Idempotent SQLite persistence.
    first = persist_daily_digest(store, account_id="900", character_id=char_id, payload=payload, now=now_ts)
    second = persist_daily_digest(
        store, account_id="900", character_id=char_id, payload=payload | {"narrative_brief": "changed"}, now=now_ts + 60,
    )
    assert first is not None and second is not None
    assert second["payload"]["narrative_brief"] == payload["narrative_brief"]
    assert first["visual_job_id"] is None and first["visual_artifact_id"] is None
    assert get_daily_digest(store, account_id="900", character_id=char_id, day_key="2026-12-14") is not None
    history = list_daily_digest_history(store, account_id="900", character_id=char_id, limit=10)
    assert len(history) == 1


async def test_observation_and_digest_http_routes(settings, monkeypatch):
    monkeypatch.setenv("TUBER_ADMIN_TOKEN", settings.admin_token)
    app = create_app(settings, adapter=ControlledPlatform())
    runtime = app.state.runtime
    store = runtime.store
    char_id = store.character()["id"]
    ledger = runtime.observation_ledger
    headers = {"Authorization": "Bearer " + settings.admin_token}

    # Disable network feed polling during on-demand collect test.
    obs_reg = runtime.plugins.get_registry("observation")
    obs_reg.set_enabled("ai_feeds", False)

    # Seed fictional item (must never be promoted) and a digest record.
    fict = ObservationItem(
        id="obs_fict_1",
        source_plugin_id="fictional_life",
        kind="fictional_story",
        scope="public",
        fictional=True,
        title="海边捡到一枚贝壳",
        plain_fact="今天午后在虚构海湾捡到了一枚蓝色贝壳。",
        self_relevance=0.5,
        novelty=0.6,
        surface_policy="digest_only",
        dedup_key="fict:shell",
        occurred_at=1765680000.0,
        observed_at=1765680000.0,
        character_id=char_id,
        account_id="",
    )
    ledger.record(fict)
    persist_daily_digest(
        store,
        account_id="",
        character_id=char_id,
        day_key="2026-12-14",
        payload={"day_key": "2026-12-14", "highlights": [], "public_candidates": []},
    )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
        # Unauthenticated request rejected.
        unauth = await client.get("/api/v1/agent/observations")
        assert unauth.status_code == 401

        # Drop owner observation and public observation.
        drop_owner = await client.post(
            "/api/v1/agent/observations/drop",
            headers=headers,
            json={
                "title": "号主私人备忘",
                "plain_fact": "今晚记得把麦克风增益调小一点。",
                "scope": "owner",
            },
        )
        assert drop_owner.status_code == 200
        owner_id = drop_owner.json()["item"]["id"]

        drop_pub = await client.post(
            "/api/v1/agent/observations/drop",
            headers=headers,
            json={
                "title": "开源渲染器发布新版",
                "plain_fact": "今天看到一个新的公开视频渲染小工具发布，支持自动对齐字幕轨。",
                "url": "https://github.com/example/video-tool",
                "scope": "public",
                "tags": ["video", "opensource"],
            },
        )
        assert drop_pub.status_code == 200
        pub_id = drop_pub.json()["item"]["id"]

        # List observations with filters.
        listed_pub = (
            await client.get(
                "/api/v1/agent/observations",
                headers=headers,
                params={"scope": "public", "source_plugin_id": "operator_drop"},
            )
        ).raise_for_status().json()
        assert [item["id"] for item in listed_pub["items"]] == [pub_id]

        # On-demand collect.
        collected = (await client.post("/api/v1/agent/observations/collect", headers=headers)).raise_for_status().json()
        assert collected["ok"] is True

        # Digest today & history.
        today = (await client.get("/api/v1/agent/digest/today", headers=headers)).raise_for_status().json()
        assert "highlights" in today and "public_candidates" in today and "illustration_candidate" in today
        history = (await client.get("/api/v1/agent/digest/history", headers=headers)).raise_for_status().json()
        assert history["count"] >= 1

        # Owner & fictional items are strictly rejected on promote-dynamic and promote-video.
        assert (
            await client.post(
                "/api/v1/agent/digest/2026-12-14/promote-dynamic",
                headers=headers,
                json={"observation_id": owner_id},
            )
        ).status_code == 403
        assert (
            await client.post(
                "/api/v1/agent/digest/2026-12-14/promote-dynamic",
                headers=headers,
                json={"observation_id": "obs_fict_1"},
            )
        ).status_code == 403
        assert (
            await client.post(
                "/api/v1/agent/digest/2026-12-14/promote-video",
                headers=headers,
                json={"observation_id": owner_id},
            )
        ).status_code == 403
        assert (
            await client.post(
                "/api/v1/agent/digest/2026-12-14/promote-video",
                headers=headers,
                json={"observation_id": "obs_fict_1"},
            )
        ).status_code == 403

        # Public observation promotes cleanly to pending_review dynamic draft (never auto-published).
        dyn_res = (
            await client.post(
                "/api/v1/agent/digest/2026-12-14/promote-dynamic",
                headers=headers,
                json={"observation_id": pub_id},
            )
        ).raise_for_status().json()
        assert dyn_res["ok"] is True
        assert dyn_res["status"] == "pending_review"
        assert dyn_res["source_id"] == f"obs:{pub_id}"

        # Public observation promotes cleanly to structured video_brief + PublicSourceRef.
        vid_res = (
            await client.post(
                "/api/v1/agent/digest/2026-12-14/promote-video",
                headers=headers,
                json={"observation_id": pub_id},
            )
        ).raise_for_status().json()
        assert vid_res["ok"] is True
        validated_ref = PublicSourceRef.model_validate(vid_res["source_ref"])
        validated_brief = PlanVideoScriptArgs.model_validate(vid_res["video_brief"])
        assert validated_ref.source_id == f"obs:{pub_id}"
        assert validated_ref.kind == "web_research"
        assert validated_brief.reference_urls == ["https://github.com/example/video-tool"]
