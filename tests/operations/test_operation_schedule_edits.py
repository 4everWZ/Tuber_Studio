"""Editing and restoring schedules through the shared domain and control plane."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from tests.support.operations_helpers import browsing as browsing
from tuber_studio.agent.chat.models import OperationScheduleSpec
from tuber_studio.agent.chat.router.schemas import _OPERATION_SCHEDULE_SCHEMA
from tuber_studio.core.control_plane import ControlOp
from tuber_studio.operations.control_specs import OperationsControlProvider, schedule_override_fields
from tuber_studio.operations.kernel.overrides import validate_operation_override
from tuber_studio.operations.kernel.schedules import (
    OperationScheduleCreate,
    OperationSchedules,
    OperationScheduleUpdate,
)


def _time(day: str, hour: str) -> float:
    return datetime.fromisoformat(f"{day} {hour}").replace(tzinfo=ZoneInfo("Asia/Taipei")).timestamp()


async def _ready(svc):
    svc.bilibili_account.credentials = {"sessdata": "sess", "csrf": "csrf"}
    await svc.configure({"discovery_enabled": False, "inbox_enabled": True, "business_timezone": "Asia/Taipei"})


async def test_daily_edit_merges_weekdays_timezone_and_reconciles_active_override(browsing):
    await _ready(browsing)
    start = _time("2026-11-27", "23:10")
    schedules = browsing.schedules
    created = await schedules.create(
        {
            "kind": "daily_window", "timezone": "UTC", "start_time": "23:00", "end_time": "02:00",
            "session_override": {"quotas.max_per_hour": 3, "pipelines.discovery_enabled": False},
        },
        now=start,
    )
    sid = created["id"]
    assert created["status"] == "scheduled"
    for invalid in (
        {"start_time": "02:00"}, {"scope_inbox": False}, {"timezone": "Bad/Zone"}, {"weekdays": [-1]},
        {"weekdays": [True]}, {"session_override": {"messages.auto_send": True}}, {"duration_minutes": 60},
    ):
        with pytest.raises(ValueError):
            await schedules.update(sid, invalid, now=start)
        assert schedules.list(now=start) == [created]
        assert browsing.overrides.active() is None

    active = await schedules.update(
        sid,
        {
            "timezone": "Asia/Taipei", "weekdays": [4, 1, 4], "scope_discovery": True, "stop_on_end": False,
            "closeout": {"dynamic_mode": "review"}, "end_time": "01:15",
        },
        now=start,
    )
    assert active["weekdays"] == [1, 4]
    assert active["status"] == "active" and active["end_behavior"] == "inbox_only"
    assert active["end_at"] == _time("2026-11-28", "01:15")
    assert active["closeout"]["dynamic_mode"] == "review"
    assert browsing.policy()["discovery_enabled"] is True
    assert browsing.operations.policy()["max_per_hour"] == 3
    with pytest.raises(ValueError, match="收尾"):
        await schedules.update(sid, {"closeout": {"dynamic_mode": "automatic"}}, now=start)
    moved = await schedules.update(sid, {"weekdays": [1]}, now=start + 60)
    assert moved["status"] == "scheduled" and moved["start_at"] is None
    assert moved["next_start_at"] == _time("2026-12-01", "23:00")
    assert browsing.policy()["discovery_enabled"] is False and browsing.policy()["inbox_enabled"] is True
    assert browsing.operations.policy()["enabled"] is True
    assert browsing.overrides.active() is None
    assert schedules.closeouts.list(sid) == []
    assert OperationSchedules(browsing).list(now=start + 60) == [moved]


async def test_duration_edits_keep_anchor_release_overrides_and_preserve_end_action(browsing):
    await _ready(browsing)
    schedules = browsing.schedules
    start = _time("2026-11-27", "16:00")
    created = await schedules.create(
        {"kind": "duration", "duration_minutes": 60, "scope_discovery": False,
         "session_override": {"quotas.max_per_hour": 3}},
        now=start,
    )
    sid = created["id"]
    assert browsing.overrides.active()["schedule_id"] == sid
    edited = await schedules.update(
        sid, {"duration_minutes": 20, "enabled": True, "session_override": {}}, now=start + 60,
    )
    assert edited["status"] == "active" and edited["end_at"] == start + 1200
    assert edited["end_behavior"] == "stop_all"
    assert browsing.overrides.active() is None
    assert browsing.operations.policy()["max_per_hour"] == browsing.operations.base_policy()["max_per_hour"]
    with pytest.raises(ValueError, match="已过"):
        await schedules.update(sid, {"duration_minutes": 1}, now=start + 120)
    await schedules.tick(now=start + 1200)
    assert browsing.operations.policy()["enabled"] is False


async def test_paused_window_restarts_but_manual_stop_is_not_undone_by_edit(browsing):
    await _ready(browsing)
    start = _time("2026-11-27", "23:10")
    schedule = await browsing.schedules.create(
        {"kind": "daily_window", "start_time": "23:00", "end_time": "01:00", "stop_on_end": False}, now=start,
    )
    sid = schedule["id"]
    paused = await browsing.schedules.update(sid, {"enabled": False}, now=start + 10)
    assert paused["status"] == "paused"
    resumed = await browsing.schedules.update(sid, {"enabled": True}, now=start + 20)
    assert resumed["status"] == "active"
    await browsing.stop(emergency=False)
    edited = await browsing.schedules.update(sid, {"end_time": "02:00"}, now=start + 30)
    assert edited["status"] == "scheduled"
    assert edited["next_start_at"] == _time("2026-11-28", "23:00")
    assert browsing.operations.policy()["enabled"] is False


async def test_once_window_checks_merged_end_and_inherited_publish_risk(browsing):
    await _ready(browsing)
    now = _time("2036-11-27", "18:00")
    schedule = await browsing.schedules.create(
        {"kind": "once_window", "start_local": "2036-11-27 20:00", "duration_minutes": 30,
         "closeout": {"video_mode": "automatic_publish", "video_start": "02:00", "video_end": "03:00"}},
        now=now,
    )
    sid = schedule["id"]
    with pytest.raises(ValueError, match="结束时间"):
        await browsing.schedules.update(sid, {"start_local": "2036-11-27 21:00"}, now=now)
    edited = await browsing.schedules.update(
        sid, {"start_local": "2036-11-27 22:00", "duration_minutes": 180}, now=now,
    )
    assert edited["end_at"] == _time("2036-11-28", "01:00")
    provider = OperationsControlProvider()
    op = ControlOp(domain="operations", target="schedules.update", value={"schedule_id": sid, "duration_minutes": 10})
    with pytest.raises(ValueError, match="自动发布"):
        await provider.apply_op(SimpleNamespace(browsing=browsing), op, scope="schedule")
    assert browsing.schedules.list(now=now) == [edited]


def test_schedule_contract_and_override_controls_are_derived_from_models():
    provider = OperationsControlProvider()
    specs = {spec.target: spec for spec in provider.specs()}
    schema = specs["schedules.update"].value_schema
    assert set(schema["properties"]) == set(OperationScheduleUpdate.model_fields) | {"schedule_id"}
    assert set(OperationScheduleCreate.model_fields) <= set(OperationScheduleSpec.model_fields)
    assert set(_OPERATION_SCHEDULE_SCHEMA["properties"]) == set(OperationScheduleSpec.model_fields)
    assert provider.resolve_risk_tier("schedules.update", {"closeout": {"dynamic_mode": "automatic"}}) == "T2"
    assert provider.resolve_risk_tier("schedules.update", {"session_override": {"messages.auto_send": True}}) == "T2"
    fields = {entry["key"]: entry for entry in schedule_override_fields()}
    assert fields["quotas.max_per_hour"]["minimum"] == 0 and fields["browsing.workers"]["maximum"] == 8
    for target, field in fields.items():
        assert "schedule" in specs[target].allowed_scopes and specs[target].risk_tier != "T2"
        assert not target.startswith("pipelines.")
        validate_operation_override({target: True if field["kind"] == "bool" else field["minimum"]})
