"""Tests for OperationOverrideLayer, schedule overrides, effective policy reads, and OperationsControlProvider."""

from __future__ import annotations

import datetime as dt
import json
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from tests.support.operations_helpers import ControlledPlatform
from tests.support.operations_helpers import browsing as browsing
from tuber_studio.agent.control import ControlAuditStore, ControlPlaneEngine, ControlRegistry
from tuber_studio.app.runtime import Runtime
from tuber_studio.core.control_plane import ControlBatch, ControlOp
from tuber_studio.core.store import Store
from tuber_studio.infra.platforms.bilibili.account import BilibiliAccount
from tuber_studio.operations.channels.attachments import image_permissions
from tuber_studio.operations.channels.comments import Comments
from tuber_studio.operations.channels.direct_messages import DirectMessages
from tuber_studio.operations.channels.dynamics import Dynamics
from tuber_studio.operations.facade import (
    OPERATION_T2_TARGETS,
    OPERATIONS_INTERNAL_ONLY_FIELDS,
    BrowsingPolicy,
    DynamicsPolicy,
    IllustrationPolicy,
    MessagePolicy,
    OperationOverrideLayer,
    OperationScheduleCreate,
    OperationScheduleUpdate,
    OperationsControlProvider,
    OperationsFacade,
    OperationsPolicy,
    operation_control_provider,
    operations_facade,
)
from tuber_studio.operations.kernel import schedules as schedule_kernel
from tuber_studio.operations.kernel.overrides import read_active_operation_overrides
from tuber_studio.operations.service import BrowsingService


async def _prepare_ready(svc):
    svc.bilibili_account.credentials = {"sessdata": "sess", "csrf": "csrf"}
    await svc.configure(
        {
            "discovery_enabled": True,
            "inbox_enabled": False,
            "keywords": ["科普"],
            "business_timezone": "Asia/Taipei",
        },
        scope="persistent",
    )
    svc.operations.configure(
        {"max_per_hour": 5, "max_per_day": 20, "direct_quota_reserve": 2},
        account_id="100",
        character=svc.runtime.character,
    )
    await svc.messages.configure(MessagePolicy(enabled=True, auto_poll=False).model_dump())
    await svc.dynamics.set_policy({"enabled": False, "max_posts_per_day": 2})
    svc.set_illustration_policy({"use_memes": True, "generate_images": False}, scope="persistent")
    svc.set_comment_transport("auto", scope="persistent")


async def test_operation_override_layer_restart_persistence_and_stop_clears(tmp_path, settings):
    db_path = tmp_path / "ops_restart.sqlite3"
    seeds = json.loads((settings.root / "config/characters.json").read_text(encoding="utf-8"))

    def _build_service(db_store: Store):
        rt = Runtime(settings, db_store)
        adapter = ControlledPlatform()
        adapter._comment_transport = "auto"
        account = BilibiliAccount(settings, db_store, adapter)
        comments = Comments(settings, db_store, rt, account)

        class _MsgTransport:
            async def sessions(self):
                return "100", []

            async def close(self):
                pass

        messages = DirectMessages(settings, db_store, rt, comments, _MsgTransport(), account=account)
        dynamics = Dynamics(settings, db_store, rt, comments, account=account)
        comments.direct_messages = messages
        svc = BrowsingService(
            settings, db_store, rt, comments, messages, dynamics, read_interval=0, bilibili_account=account
        )
        rt.browsing = svc
        return rt, svc, account, comments

    store1 = Store(db_path, seeds)
    rt1, svc1, acct1, comm1 = _build_service(store1)
    try:
        await _prepare_ready(svc1)
        facade1 = OperationsFacade(store1, svc1)
        assert isinstance(svc1.overrides, OperationOverrideLayer)
        assert facade1.active_overrides()["active"] is False

        svc1.overrides.apply_session_patch(
            {
                "pipelines.discovery_enabled": False,
                "pipelines.inbox_enabled": True,
                "quotas.max_per_hour": 3,
                "quotas.max_per_day": 0,  # 0 = 不限
                "quotas.direct_quota_reserve": 0,
                "quotas.recipient_cooldown_seconds": 300,
                "quotas.min_comment_interval_seconds": 15,
                "quotas.min_reaction_interval_seconds": 2,
                "channels.comment_transport": "http_api",
                "browsing.keywords": ["今晚限定"],
                "messages.auto_poll": True,
                "dynamics.enabled": True,
                "illustrations.use_memes": False,
                "illustrations.generate_images": True,
            }
        )
        svc1.sync_comment_transport()

        # Effective reads merge Base + Active Override
        assert svc1.policy()["discovery_enabled"] is False
        assert svc1.policy()["inbox_enabled"] is True
        assert svc1.policy()["keywords"] == ["今晚限定"]
        assert svc1.operations.policy()["max_per_hour"] == 3
        assert svc1.operations.policy()["max_per_day"] == 0
        assert svc1.status()["policy"]["max_per_hour"] == 3
        assert svc1.status()["policy"]["max_per_day"] == 0
        assert svc1.comments.publication_limits() == {"max_per_hour": 3, "max_per_day": 0}
        assert svc1.operations.account_limits()["max_per_hour"] == 3
        assert svc1.operations.account_limits()["max_per_day"] == 0
        assert svc1.operations.policy()["direct_quota_reserve"] == 0
        assert svc1.operations.policy()["recipient_cooldown_seconds"] == 300
        assert svc1.operations.policy()["min_comment_interval_seconds"] == 15
        assert svc1.operations.policy()["min_reaction_interval_seconds"] == 2
        assert svc1.comment_transport() == "http_api"
        assert svc1.adapter._comment_transport == "http_api"
        assert svc1.illustration_policy() == {"use_memes": False, "generate_images": True}
        assert image_permissions(store1) == (False, True)

        # Base KV stays clean
        assert svc1.base_policy()["discovery_enabled"] is True
        assert svc1.base_policy()["keywords"] == ["科普"]
        assert svc1.operations.base_policy()["max_per_hour"] == 5
        assert svc1.operations.base_policy()["max_per_day"] == 20
        assert svc1.base_comment_transport() == "auto"
        assert svc1.base_illustration_policy() == {"use_memes": True, "generate_images": False}
    finally:
        await svc1.close()
        await comm1.close()
        await acct1.close()
        await rt1.close()
        store1.db.close()

    # Reopen Store + Service -> overrides survive restart!
    store2 = Store(db_path, seeds)
    rt2, svc2, acct2, comm2 = _build_service(store2)
    try:
        facade2 = OperationsFacade(store2, svc2)
        summary = facade2.active_overrides()
        assert summary["active"] is True
        assert summary["scope"] == "session"
        assert summary["count"] == 14
        assert svc2.policy()["keywords"] == ["今晚限定"]
        assert svc2.operations.policy()["max_per_day"] == 0
        assert svc2.comment_transport() == "http_api"
        assert svc2.adapter._comment_transport == "http_api"
        assert image_permissions(store2) == (False, True)

        # stop() automatically clears overrides and restores Base cleanly
        await svc2.stop()
        assert facade2.active_overrides()["active"] is False
        assert svc2.policy()["discovery_enabled"] is True
        assert svc2.policy()["inbox_enabled"] is False
        assert svc2.policy()["keywords"] == ["科普"]
        assert svc2.operations.policy()["max_per_hour"] == 5
        assert svc2.operations.policy()["max_per_day"] == 20
        assert svc2.comment_transport() == "auto"
        assert svc2.adapter._comment_transport == "auto"
        assert image_permissions(store2) == (True, False)
    finally:
        await svc2.close()
        await comm2.close()
        await acct2.close()
        await rt2.close()
        store2.db.close()


async def test_operation_schedules_session_override_lifecycle(browsing):
    await _prepare_ready(browsing)
    cols = {row[1] for row in browsing.store.db.execute("PRAGMA table_info(operation_schedules)")}
    assert "session_override" in cols

    zone = ZoneInfo("Asia/Taipei")
    start_dt = dt.datetime(2026, 11, 29, 22, 0, tzinfo=zone)
    end_dt = dt.datetime(2026, 11, 30, 0, 0, tzinfo=zone)
    before = start_dt.timestamp() - 600

    # Schedule in future: must NOT mutate active running policy prematurely
    created = await browsing.schedules.create(
        {
            "kind": "once_window",
            "start_local": "2026-11-29 22:00",
            "end_local": "2026-11-30 00:00",
            "timezone": "Asia/Taipei",
            "session_override": {
                "pipelines.inbox_enabled": True,
                "pipelines.discovery_enabled": False,
                "quotas.max_per_hour": 3,
                "channels": {"comment_transport": "browser_ui"},
                "browsing": {"keywords": ["夜聊"]},
            },
        },
        now=before,
    )
    assert created["status"] == "scheduled"
    assert created["scope_discovery"] is False
    assert created["scope_inbox"] is True
    assert created["session_override"]["quotas"]["max_per_hour"] == 3
    assert browsing.overrides.active() is None
    assert browsing.policy()["discovery_enabled"] is True
    assert browsing.operations.policy()["max_per_hour"] == 5

    # Window enters active -> activates session_override with schedule_id
    await browsing.schedules.tick(now=start_dt.timestamp() + 10)
    active_ov = browsing.overrides.active()
    assert active_ov is not None
    assert active_ov["scope"] == "schedule"
    assert active_ov["schedule_id"] == created["id"]
    assert browsing.policy()["discovery_enabled"] is False
    assert browsing.policy()["inbox_enabled"] is True
    assert browsing.policy()["keywords"] == ["夜聊"]
    assert browsing.operations.policy()["max_per_hour"] == 3
    assert browsing.comment_transport() == "browser_ui"
    assert browsing.base_policy()["discovery_enabled"] is True
    assert browsing.base_policy()["keywords"] == ["科普"]

    # Window ends -> clears override and restores Base Config
    await browsing.schedules.tick(now=end_dt.timestamp())
    assert browsing.overrides.active() is None
    assert browsing.operations.policy()["enabled"] is False
    assert browsing.policy()["discovery_enabled"] is True
    assert browsing.policy()["inbox_enabled"] is False
    assert browsing.policy()["keywords"] == ["科普"]
    assert browsing.operations.policy()["max_per_hour"] == 5
    assert browsing.comment_transport() == "auto"

    # Active duration schedule cancelled via update -> also clears overrides
    dur = await browsing.schedules.create(
        {
            "kind": "duration",
            "duration_minutes": 30,
            "session_override": {"quotas.max_per_hour": 0},
        },
        now=end_dt.timestamp() + 60,
    )
    assert dur["status"] == "active"
    assert browsing.operations.policy()["max_per_hour"] == 0
    await browsing.schedules.update(dur["id"], {"action": "cancel"}, now=end_dt.timestamp() + 120)
    assert browsing.overrides.active() is None
    assert browsing.operations.policy()["max_per_hour"] == 5


async def test_t2_auto_publish_strict_rejection_across_overrides_schedules_and_provider(browsing):
    await _prepare_ready(browsing)
    provider = operation_control_provider()
    runtime = SimpleNamespace(store=browsing.store, browsing=browsing, character=browsing.runtime.character)

    t2_cases = [
        ("browsing.top_level_auto_publish", True),
        ("browsing.reply_auto_publish", True),
        ("browsing.comment_like_auto_publish", True),
        ("browsing.video_like_auto_publish", True),
        ("browsing.video_fav_auto_publish", True),
        ("browsing.dynamic_like_auto_publish", True),
        ("messages.auto_send", True),
        ("dynamics.auto_publish", True),
    ]
    for target, val in t2_cases:
        assert target in OPERATION_T2_TARGETS
        assert provider.resolve_risk_tier(target, val) == "T2"
        with pytest.raises(ValueError):
            browsing.overrides.apply_session_patch({target: val})
        with pytest.raises(ValueError):
            OperationScheduleCreate.model_validate(
                {"kind": "duration", "duration_minutes": 30, "session_override": {target: val}}
            )
        with pytest.raises(ValueError):
            OperationScheduleUpdate.model_validate({"session_override": {target: val}})
        with pytest.raises(ValueError):
            await provider.apply_op(runtime, ControlOp(domain="operations", target=target, value=val), scope="session")

    for bare_field in ("top_level_auto_publish", "reply_auto_publish", "auto_send", "auto_publish",
                       "auto_publish_enabled", "publish_mode"):
        assert bare_field in OPERATION_T2_TARGETS
        with pytest.raises(ValueError):
            browsing.overrides.apply_session_patch({bare_field: True})


async def test_schedule_effective_t2_payload_is_blocked_before_any_field_is_staged(browsing):
    await _prepare_ready(browsing)
    runtime = SimpleNamespace(store=browsing.store, browsing=browsing, character=browsing.runtime.character)
    engine = ControlPlaneEngine(ControlRegistry(), ControlAuditStore(browsing.store))
    provider = engine.registry.provider("operations")
    base = {"kind": "duration", "duration_minutes": 30}
    quota = ControlOp(domain="operations", target="quotas.max_per_hour", value=1)
    for source in ("value", "params", "schedule_ref"):
        for payload in (
            {"closeout": {"dynamic_mode": "automatic"}},
            {"closeout": {"video_mode": "automatic_publish", "video_start": "12:00", "video_end": "13:00"}},
            {"session_override": {"system.video.auto_publish_enabled": True}},
        ):
            create = ControlOp(domain="operations", target="schedules.create",
                               value=base | (payload if source == "value" else {}),
                               params=payload if source == "params" else {})
            ref = payload if source == "schedule_ref" else None
            batch = ControlBatch(scope="schedule", schedule_ref=ref, ops=[create, quota])
            receipt = await engine.commit_batch(runtime, batch, request_id="blocked")
            assert receipt.status == "noop"
            assert [blocked.target for blocked in receipt.blocked_t2_ops] == ["schedules.create"]
            with pytest.raises(ValueError, match="高风险"):
                await provider.apply_op(runtime, create, scope="schedule", schedule_ref=ref)
    assert not browsing.store.all("SELECT id FROM operation_schedules")
    assert not browsing.overrides.pop_staged_schedule_patch()
    assert not browsing.overrides.active()


async def test_schedule_fields_cannot_leak_to_another_batch_on_error_or_partial_selection(browsing, monkeypatch):
    await _prepare_ready(browsing)
    runtime = SimpleNamespace(store=browsing.store, browsing=browsing, character=browsing.runtime.character)
    engine = ControlPlaneEngine(ControlRegistry(), ControlAuditStore(browsing.store))
    create = ControlOp(domain="operations", target="schedules.create",
                       value={"kind": "duration", "duration_minutes": 30, "closeout": {"dynamic_mode": "review"}})
    quota = ControlOp(domain="operations", target="quotas.max_per_hour", value=1)
    batch = ControlBatch(scope="schedule", ops=[create, quota])
    preview = engine.preview_batch(runtime, batch)
    assert not preview.blocked_t2_ops and preview.max_risk_tier == "T1"
    with pytest.raises(ValueError, match="创建排班"):
        await engine.commit_batch(runtime, batch, request_id="partial", selected_op_ids=[quota.op_id])
    provider = engine.registry.provider("operations")
    apply_op = provider.apply_op

    async def fail_before_create(rt, op, **kwargs):
        if op.target == "schedules.create":
            raise ValueError("模拟提交前失败")
        return await apply_op(rt, op, **kwargs)

    monkeypatch.setattr(provider, "apply_op", fail_before_create)
    with pytest.raises(ValueError, match="模拟提交前失败"):
        await engine.commit_batch(runtime, batch, request_id="failure")
    assert not browsing.overrides.pop_staged_schedule_patch()
    assert not browsing.overrides.active()


async def test_invalid_legacy_override_cannot_restore_autopublish_on_restart(browsing):
    await _prepare_ready(browsing)
    browsing.overrides.apply_session_patch({"quotas.max_per_hour": 1})
    browsing.store.execute(
        "UPDATE operation_session_overrides SET override_json=? WHERE active=1",
        (json.dumps({"dynamics": {"auto_publish": True}, "quotas": {"max_per_hour": 1}}),),
    )
    expected = {"quotas": {"max_per_hour": 1}}
    assert read_active_operation_overrides(browsing.store) == expected
    assert OperationOverrideLayer(browsing.store).effective_dict() == expected
    browsing.overrides.reload()
    assert browsing.operations.policy()["max_per_hour"] == 1
    browsing.overrides.clear()

    start = dt.datetime(2026, 12, 18, 13, tzinfo=ZoneInfo("Asia/Taipei")).timestamp()
    schedule = await browsing.schedules.create(
        {"kind": "once_window", "start_at": start, "end_at": start + 3600}, now=start - 600,
    )
    browsing.store.execute(
        "UPDATE operation_schedules SET session_override=? WHERE id=?",
        (json.dumps(expected | {"dynamics": {"auto_publish": True}}), schedule["id"]),
    )
    assert browsing.schedules.list(now=start - 600)[0]["session_override"] == expected
    await browsing.schedules.tick(now=start + 10)
    assert browsing.operations.policy()["max_per_hour"] == 1
    assert "dynamics" not in browsing.overrides.effective_dict()
    await browsing.schedules.update(schedule["id"], {"action": "cancel"}, now=start + 20)
    assert not read_active_operation_overrides(browsing.store)
    assert browsing.operations.policy()["max_per_hour"] == 5


async def test_operations_control_provider_coverage_risk_tiers_and_scoped_configure(browsing, monkeypatch):
    await _prepare_ready(browsing)
    facade = operations_facade(SimpleNamespace(store=browsing.store, browsing=browsing))
    provider = facade.control_provider()
    assert isinstance(provider, OperationsControlProvider)
    assert provider.domain == "operations"

    # Full Pydantic field coverage + T2 auto-publish check
    specs = provider.specs()
    bound = {spec.model_binding: spec for spec in specs if spec.model_binding}
    assert provider.internal_only_fields() == OPERATIONS_INTERNAL_ONLY_FIELDS
    for model_cls in (BrowsingPolicy, OperationsPolicy, MessagePolicy, DynamicsPolicy, IllustrationPolicy):
        for field_name in model_cls.model_fields:
            key = f"{model_cls.__name__}.{field_name}"
            spec = bound.get(key)
            if field_name in {"auto_send", "auto_publish"} or field_name.endswith("_auto_publish"):
                assert spec is not None and spec.risk_tier == "T2"
                assert spec.settings_href == "#automation"
            else:
                assert spec is not None or key in OPERATIONS_INTERNAL_ONLY_FIELDS, f"Missing binding for {key}"

    # Risk tiers: T0 vs T1 vs T2
    assert provider.resolve_risk_tier("automation.start", True) == "T1"
    assert provider.resolve_risk_tier("automation.stop", True) == "T0"
    assert provider.resolve_risk_tier("automation.enabled", True) == "T1"
    assert provider.resolve_risk_tier("automation.enabled", False) == "T0"
    assert provider.resolve_risk_tier("pipelines.discovery_enabled", True) == "T1"
    assert provider.resolve_risk_tier("pipelines.discovery_enabled", False) == "T0"
    assert provider.resolve_risk_tier("pipelines.inbox_enabled", True) == "T1"
    assert provider.resolve_risk_tier("pipelines.inbox_enabled", False) == "T0"
    assert provider.resolve_risk_tier("dynamics.enabled", True) == "T1"
    assert provider.resolve_risk_tier("dynamics.enabled", False) == "T0"
    assert provider.resolve_risk_tier("schedules.create", {"kind": "duration"}) == "T1"
    assert provider.resolve_risk_tier("schedules.cancel", "sch-1") == "T0"
    assert provider.resolve_risk_tier("overrides.clear", True) == "T0"
    for t0_target, sample in (
        ("quotas.max_per_hour", 0),
        ("quotas.max_per_day", 0),
        ("quotas.direct_quota_reserve", 0),
        ("browsing.max_replies_per_video", 0),
        ("browsing.daily_watch_limit", 0),
        ("browsing.candidate_limit", 5),
        ("browsing.max_reads", 0),
        ("browsing.frame_sampling", "adaptive"),
        ("browsing.sources", ["popular"]),
        ("browsing.keywords", ["技术"]),
        ("channels.comment_transport", "http_api"),
        ("illustrations.use_memes", True),
        ("illustrations.generate_images", False),
        ("messages.auto_poll", True),
        ("messages.allow_comment_handoff", True),
    ):
        assert provider.resolve_risk_tier(t0_target, sample) == "T0"

    # scope="schedule" batch buffering into schedules.create without mutating running policy
    runtime = SimpleNamespace(store=browsing.store, browsing=browsing, character=browsing.runtime.character)
    start_ts = dt.datetime(2026, 11, 29, 23, 0, tzinfo=ZoneInfo("Asia/Taipei")).timestamp()
    end_ts = start_ts + 7200
    monkeypatch.setattr(schedule_kernel, "time", SimpleNamespace(time=lambda: start_ts - 600))
    await provider.apply_op(runtime, ControlOp(domain="operations", target="pipelines.inbox_enabled", value=True), scope="schedule")
    await provider.apply_op(runtime, ControlOp(domain="operations", target="pipelines.discovery_enabled", value=False), scope="schedule")
    await provider.apply_op(runtime, ControlOp(domain="operations", target="quotas.max_per_hour", value=0), scope="schedule")
    assert browsing.overrides.active() is None  # not prematurely active
    sched = await provider.apply_op(
        runtime,
        ControlOp(
            domain="operations",
            target="schedules.create",
            value={"kind": "once_window", "start_at": start_ts, "end_at": end_ts},
        ),
        scope="schedule",
    )
    assert sched["status"] == "scheduled"
    assert sched["scope_discovery"] is False
    assert sched["scope_inbox"] is True
    assert sched["session_override"]["quotas"]["max_per_hour"] == 0

    # Active overrides redirect configure_* helpers unless scope="persistent"
    browsing.overrides.apply_session_patch({"browsing.keywords": ["临时关键词"]})
    await facade.configure_discovery({"keywords": ["只改本次"]})
    assert browsing.policy()["keywords"] == ["只改本次"]
    assert browsing.base_policy()["keywords"] == ["科普"]

    await facade.configure_control({"max_per_hour": 0})
    assert browsing.operations.policy()["max_per_hour"] == 0
    assert browsing.operations.base_policy()["max_per_hour"] == 5

    await facade.configure_discovery({"keywords": ["永久新词"]}, scope="persistent")
    assert browsing.base_policy()["keywords"] == ["永久新词"]
    assert browsing.policy()["keywords"] == ["只改本次"]  # active override still wins until cleared

    facade.clear_overrides()
    assert facade.active_overrides()["active"] is False
    assert browsing.policy()["keywords"] == ["永久新词"]
    assert browsing.operations.policy()["max_per_hour"] == 5


def test_quota_single_source_of_truth_across_settings_and_control_quotas(settings, monkeypatch):
    from fastapi.testclient import TestClient

    from tuber_studio.app import create_app

    monkeypatch.setenv("TUBER_ADMIN_TOKEN", settings.admin_token)
    with TestClient(create_app(settings)) as client:
        client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()
        store = client.app.state.store
        browsing = client.app.state.browsing

        # Simulate stale browsing_policy (60 / 240) alongside explicit OperationsControl limits (5 / 25).
        store.set("browsing_policy", {"max_per_hour": 60, "max_per_day": 240})
        browsing.operations.configure({"max_per_hour": 5, "max_per_day": 25, "min_comment_interval_seconds": 180})

        quotas_before = client.get("/api/v1/operations/control/quotas").raise_for_status().json()
        status_before = client.get("/api/v1/operations/automation").raise_for_status().json()
        assert quotas_before["max_per_hour"] == 5
        assert quotas_before["max_per_day"] == 25
        assert status_before["policy"]["max_per_hour"] == 5
        assert status_before["policy"]["max_per_day"] == 25
        assert status_before["settings"]["max_per_hour"] == 5
        assert status_before["settings"]["max_per_day"] == 25

        # Updating via /automation/settings syncs /control/quotas & OperationsControl.
        updated = client.put(
            "/api/v1/operations/automation/settings",
            json={"max_per_hour": 9, "max_per_day": 36},
        ).raise_for_status().json()
        quotas_after = client.get("/api/v1/operations/control/quotas").raise_for_status().json()
        assert updated["policy"]["max_per_hour"] == 9
        assert updated["policy"]["max_per_day"] == 36
        assert updated["settings"]["max_per_hour"] == 9
        assert updated["settings"]["max_per_day"] == 36
        assert quotas_after["max_per_hour"] == 9
        assert quotas_after["max_per_day"] == 36

        # Updating via /control/quotas with scope=session reflects in both status.settings and quotas.
        ov_quotas = client.put(
            "/api/v1/operations/control/quotas?scope=session",
            json={"max_per_hour": 3},
        ).raise_for_status().json()
        ov_status = client.get("/api/v1/operations/automation").raise_for_status().json()
        assert ov_quotas["max_per_hour"] == 3
        assert ov_status["policy"]["max_per_hour"] == 3
        assert ov_status["settings"]["max_per_hour"] == 3
        assert ov_status["active_overrides"]["active"] is True

        # Clearing session override restores both to persistent 9 / 36.
        client.delete("/api/v1/control/overrides/operations").raise_for_status()
        restored_status = client.get("/api/v1/operations/automation").raise_for_status().json()
        restored_quotas = client.get("/api/v1/operations/control/quotas").raise_for_status().json()
        assert restored_status["settings"]["max_per_hour"] == 9
        assert restored_quotas["max_per_hour"] == 9
