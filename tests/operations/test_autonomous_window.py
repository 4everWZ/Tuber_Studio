from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from tests.support.operations_helpers import browsing as browsing
from tuber_studio.core.control_plane import ControlOp
from tuber_studio.operations.control_specs import OperationsControlProvider
from tuber_studio.operations.kernel.autonomous_window import AutonomousWindow
from tuber_studio.operations.kernel.control import OperationsControl


def timestamp(hour, minute=0, day=22):
    return datetime(2026, 12, day, hour, minute, tzinfo=ZoneInfo("Asia/Taipei")).timestamp()


def test_daily_window_inclusive_start_and_exclusive_end():
    window = AutonomousWindow()
    for hour, minute, expected in ((18, 59, False), (19, 0, True), (20, 59, True), (21, 0, False)):
        assert window.status(now=timestamp(hour, minute))["open"] is expected
    assert window.status(now=timestamp(21))["next_transition_at"] == timestamp(19, day=23)
    assert window.status(now=timestamp(19))["next_transition_at"] == timestamp(21)
    assert window.admits_draft(timestamp(19), now=timestamp(20))
    assert not window.admits_draft(timestamp(20), now=timestamp(21))
    assert not window.admits_draft(timestamp(20), now=timestamp(19, day=23))
    assert not window.admits_draft(timestamp(21, 1), now=timestamp(19, day=23))
    overnight = AutonomousWindow(start="23:00", end="02:00")
    assert overnight.status(now=timestamp(1))["open"]
    assert not overnight.status(now=timestamp(2))["open"]
    with pytest.raises(ValueError):
        AutonomousWindow(start="19:00", end="19:00")


@pytest.mark.asyncio
async def test_off_window_allows_read_and_owner_but_not_autonomous_write(store, monkeypatch):
    store.set("browsing_policy", {"autonomous_window": {"enabled": True}})
    control = OperationsControl(store)
    character = store.character() | {"bilibili_owner": {"uid": "777", "name": "搭档"}}
    control.configure({"enabled": True}, account_id="100", character=character)
    monkeypatch.setattr("tuber_studio.operations.kernel.autonomous_window.time.time", lambda: timestamp(21))
    assert control.accepting_work and not control.autonomous_window_open()
    async with control.automatic_work() as admitted:
        assert not admitted
    for options in ({"receiving": True}, {"owner": True}, {"reconciliation": True}):
        async with control.automatic_work(**options) as admitted:
            assert admitted
    args = dict(automatic=True, account_id="100", character=character, epoch=control.policy()["epoch"])
    for channel, recipient in (("dynamics", "777"), ("messages", "123"), ("comments", "123"), ("comments", "777")):
        with pytest.raises(ValueError, match="每日自主运营窗口"):
            control.assert_allowed(channel=channel, recipient=recipient, **args)
    control.assert_allowed(channel="messages", recipient="777", **args)
    restarted = OperationsControl(store)
    assert restarted.policy()["enabled"]
    control.configure({"enabled": False})
    assert not OperationsControl(store).policy()["enabled"]


async def test_window_control_persistent_api_and_chat_readback(browsing):
    provider = OperationsControlProvider()
    value = {"enabled": True, "start": "17:30", "end": "20:15", "timezone": "Asia/Taipei"}
    op = ControlOp(domain="operations", target="browsing.autonomous_window", value=value)
    await provider.apply_op(browsing, op, scope="persistent")
    assert browsing.base_policy()["autonomous_window"] == value
    assert browsing.status()["settings"]["autonomous_window"] == value
    with pytest.raises(ValueError, match="不支持作用域"):
        await provider.apply_op(browsing, op, scope="session")
    new_value = value | {"end": "21:45"}
    await browsing.configure({"autonomous_window": new_value}, scope="persistent")
    assert provider.read_value(browsing, op.target, scope="persistent") == new_value


async def test_cutoff_blocks_background_collection_and_cold_start(runtime, monkeypatch):
    import asyncio

    from tuber_studio.core.turns import model_request_guard
    from tuber_studio.infra.inference.http_api import prepare_cold_service
    from tuber_studio.persona.runtime.bootstrap import schedule_runtime_post_turn

    ops = runtime.operations
    ops.configure({"enabled": True}, account_id="100", character=runtime.character)
    monkeypatch.setattr(ops, "autonomous_window_open", lambda: False)
    harvester = runtime.meme_harvester
    with monkeypatch.context() as scope:
        scope.setattr(harvester, "_worker", asyncio.current_task())
        assert not harvester._background_allowed()
        with model_request_guard(harvester._check_background), pytest.raises(ValueError, match="自主采集"):
            await prepare_cold_service(None, "llm")
    assert harvester._background_allowed()

    scheduled = []
    monkeypatch.setattr(runtime.persona_runtime.observer, "schedule_post_turn", lambda **kw: scheduled.append(kw))
    data = dict(character_id=runtime.character["id"], platform="mock", uid="17", account_id="100",
                user_text="新消息", assistant_text="收到", source_id="delivered:1")
    schedule_runtime_post_turn(runtime, channel="direct_message", **data)
    assert not scheduled
    schedule_runtime_post_turn(runtime, channel="owner_chat", authorized=lambda: True, **data)
    assert len(scheduled) == 1


async def test_public_sharing_is_persistent_and_does_not_grant_publication(browsing):
    provider = OperationsControlProvider()
    key = "browsing.public_owner_mentions_enabled"
    op = ControlOp(domain="operations", target=key, value=True)
    assert provider.read_value(browsing, key) is False
    before = browsing.base_policy()
    await provider.apply_op(browsing, op, scope="persistent")
    assert browsing.status()["settings"]["public_owner_mentions_enabled"] is True
    assert browsing.base_policy() == before | {"public_owner_mentions_enabled": True}
    with pytest.raises(ValueError):
        await provider.apply_op(browsing, op, scope="session")
    await browsing.configure({"public_owner_mentions_enabled": False}, scope="persistent")
    assert provider.read_value(browsing, key) is False


async def test_storage_pressure_is_temporary_and_rechecks_schedule(store, monkeypatch):
    from types import SimpleNamespace

    from tuber_studio.core import storage_pressure

    store.set("browsing_policy", {"autonomous_window": {"timezone": "Asia/Shanghai"}})
    control = OperationsControl(store)
    before = control.policy()
    tick = 0
    free = 0
    monkeypatch.setattr(storage_pressure, "time", SimpleNamespace(monotonic=lambda: tick))
    monkeypatch.setattr(storage_pressure.shutil, "disk_usage", lambda path: SimpleNamespace(free=free))
    monkeypatch.setattr("tuber_studio.operations.kernel.autonomous_window.time.time", lambda: timestamp(20))
    pressure = control.autonomous_window_status()["storage_pressure"]
    assert pressure["state"] == "critical"
    assert not control.autonomous_window_open() and not control.permits("exploration")
    assert control.policy() == before
    free = pressure["maintenance_bytes"] * 3
    tick += 6
    assert not control.autonomous_window_open()
    tick += 6
    assert control.autonomous_window_open() and control.permits("exploration")
    assert not control.autonomous_window_open(now=timestamp(21))
    assert control.policy() == before


async def test_workbench_and_health_share_pressure(browsing, monkeypatch):
    from tuber_studio.agent.control.system_specs import _sanitized_operations_health

    monkeypatch.setattr(browsing.operations.storage_pressure, "status", lambda: {"state": "critical"})
    assert browsing.status()["autonomous_window"]["storage_pressure"]["state"] == "critical"
    _, health = _sanitized_operations_health(browsing.runtime)
    assert health["storage_pressure"] == "critical"
