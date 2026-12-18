"""Deterministic local-time simulations. No external platform or inference calls."""

import datetime as dt
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from tests.support.operations_helpers import ControlledPlatform
from tests.support.operations_helpers import browsing as browsing
from tuber_studio.agent.agenda.models import AgendaConflict, AgendaPolicy, AgendaSkip, AgendaUpdate
from tuber_studio.agent.agenda.service import AgendaService
from tuber_studio.agent.control.system_specs import _policy_snapshot
from tuber_studio.app import create_app
from tuber_studio.core.activity import ActivityOffer, ActivityYield
from tuber_studio.core.plugins import PluginMeta

ROUTE = "/api/v1/operations/automation/agenda"
ZONE = "Asia/Taipei"
DAY = "2026-12-18"


def at(clock, day=DAY):
    return dt.datetime.fromisoformat(day + "T" + clock).replace(tzinfo=ZoneInfo(ZONE)).timestamp()


class Worker:
    meta = PluginMeta(id="producer", domain="activity", name="制片试验", capabilities=["production"])

    def __init__(self, ready=True):
        self.running = False
        self.ready = ready
        self.starts = []
        self.pauses = []
        self.minimum = 0

    def inspect(self, ctx):
        return ActivityOffer(
            available=self.ready,
            active=self.running,
            minimum_seconds=self.minimum,
            resources=["render"],
            checkpoint="clip",
            phase="render" if self.running else "idle",
        )

    async def advance(self, ctx):
        assert ctx.allowed
        if not self.running:
            self.starts.append(ctx.now)
            self.running = True

    async def pause(self, ctx, reason):
        self.running = False
        self.pauses.append(reason)

    async def close(self):
        pass


async def setup_clock(runtime):
    await runtime.agenda.close()
    agenda = AgendaService(runtime, lambda: ZONE)
    runtime.operations.agenda = runtime.agenda = agenda
    return agenda


async def apply(agenda, time, **changes):
    status = agenda.status(now=time)
    policy = AgendaPolicy.model_validate(status.policy.model_dump() | {"enabled": True} | changes)
    return await agenda.apply(AgendaUpdate(revision=status.revision, policy=policy), now=time)


def window(activity="live", start="19:00", end="20:00", **fields):
    return dict(activity=activity, id="night", start_time=start, end_time=end, **fields)


@pytest.mark.parametrize("live,production", [(False, False), (False, True), (True, False), (True, True)])
async def test_feature_matrix_and_reallocation(runtime, live, production):
    clock = await setup_clock(runtime)
    runtime.settings.data["features"]["live_enabled"] = live
    worker = Worker(production)
    worker.minimum = 120
    clock.registry.register(worker)
    view = await apply(clock, at("19:15"), modes={"live": "fixed", "producer": "auto"}, windows=[window()])
    assert view.current == ("live" if live else "producer" if production else "")
    assert worker.running == (production and not live)
    assert (runtime.live.state == "live") == live
    await clock.tick(now=at("20:00"))
    assert runtime.live.state == "stopped"
    assert worker.running == production


async def test_skip_durable_and_new_revision(runtime):
    clock = await setup_clock(runtime)
    runtime.settings.data["features"]["live_enabled"] = True
    worker = Worker()
    worker.minimum = 120
    clock.registry.register(worker)
    now = at("19:10")
    view = await apply(clock, now, modes={"live": "fixed", "producer": "auto"}, windows=[window()])
    skip = AgendaSkip(revision=view.revision, occurrence=view.windows[0].occurrence)
    result = await clock.apply(skip, now=now)
    assert result.current == "producer"
    assert result.windows[0].reason == "已跳过本次"
    assert runtime.live.state == "stopped"
    clock = await setup_clock(runtime)
    await clock.tick(now=now + 5)
    assert clock.status(now=now + 5).current == "producer"
    with pytest.raises(AgendaConflict):
        await clock.apply(skip, now=now + 10)
    tomorrow = at("19:05", "2026-12-19")
    await clock.tick(now=tomorrow)
    assert worker.pauses == ["resource"]
    assert runtime.live.state == "live"


async def test_reservation_pause_failure_and_manual_stop(runtime, monkeypatch):
    clock = await setup_clock(runtime)
    runtime.settings.data["features"]["live_enabled"] = True
    worker = Worker()
    worker.minimum = 900
    clock.registry.register(worker)
    view = await apply(clock, at("18:55"), modes={"live": "fixed", "producer": "auto"}, windows=[window()])
    assert not view.current
    assert "直播" in clock.block_reason("producer", 900, now=at("18:55"))
    original = runtime.live.control

    async def broken(action):
        if action == "start":
            raise RuntimeError("test start failure")
        return await original(action)

    monkeypatch.setattr(runtime.live, "control", broken)
    await clock.tick(now=at("19:00"))
    assert worker.running
    assert clock.status(now=at("19:01")).windows[0].reason == "活动启动失败"
    assert next(x for x in clock.registry.list_health() if x.plugin_id == "live").status == "degraded"
    monkeypatch.setattr(runtime.live, "control", original)
    tomorrow = at("19:05", "2026-12-19")
    await clock.tick(now=tomorrow)
    await runtime.live.control("pause")
    await clock.tick(now=tomorrow + 1)
    assert runtime.live.state == "paused"
    await runtime.live.control("stop")
    await clock.tick(now=tomorrow + 2)
    assert runtime.live.state == "stopped"
    assert worker.running


async def test_overnight_and_late_budget(runtime):
    clock = await setup_clock(runtime)
    worker = Worker()
    clock.registry.register(worker)
    modes = {"producer": "auto"}
    await apply(clock, at("23:28"), modes=modes)
    await clock.tick(now=at("23:30"))
    assert worker.running
    await clock.tick(now=at("00:15", "2026-12-19"))
    assert not worker.running
    await clock.tick(now=at("23:29", "2026-12-19"))
    assert worker.running
    await clock.tick(now=at("23:31", "2026-12-19"))
    assert not worker.running
    fixed = window("producer", "23:45", "00:15", weekdays=[5])
    status = await apply(clock, at("00:10", "2026-12-20"), modes={"producer": "fixed"}, windows=[fixed])
    assert status.current == "producer" and status.windows[0].occurrence == "night:2026-12-19"
    await clock.tick(now=at("00:15", "2026-12-20"))
    assert not worker.running


async def test_24h_polling_keeps_original_permissions_and_emergency(browsing):
    runtime = browsing.runtime
    clock = await setup_clock(runtime)
    browsing.bilibili_account.credentials = {"sessdata": "sess", "csrf": "csrf"}
    await browsing.configure({"discovery_enabled": True, "inbox_enabled": True})
    await browsing.set_enabled(True)
    worker = Worker()
    clock.registry.register(worker)
    view = await apply(clock, at("12:00"))
    assert view.discovery and view.inbox
    await clock.tick(now=at("01:00"))
    assert browsing.inbox_enabled() and not browsing.discovery.enabled
    assert browsing.policy()["discovery_enabled"]
    assert not browsing.operations.permits("interaction")
    with pytest.raises(ActivityYield):
        browsing.check_step({"preview": False, "config": {"video_only": True}})
    with pytest.raises(ValueError, match="暂缓自动发送"):
        browsing.operations.assert_allowed(
            automatic=True, channel="messages", account_id=browsing.account, character=runtime.character
        )
    browsing.check_step({"preview": False, "config": browsing.effective()})
    await apply(clock, at("14:00"), modes={"producer": "auto", "discovery": "off"})
    assert worker.running and not browsing.discovery.enabled and browsing.operations.permits("interaction")
    await browsing.stop(emergency=True)
    await clock.tick(now=at("14:05"))
    assert not worker.running and not browsing.inbox_enabled()
    assert clock.status(now=at("14:05")).paused


def test_calendar_validation():
    with pytest.raises(ValidationError, match="重叠"):
        AgendaPolicy(
            windows=[
                window(start="23:30", end="03:40", weekdays=[4]),
                window(start="01:20", end="02:00", date="2026-12-19") | {"id": "other"},
            ]
        )
    with pytest.raises(ValidationError):
        AgendaPolicy(windows=[window(start="25:30")])


def test_status_edit_chat_restart_and_conflict(settings):
    app = create_app(settings, adapter=ControlledPlatform())
    with TestClient(app, base_url="http://127.0.0.1:8020", client=("127.0.0.1", 52000)) as client:
        original = client.get(ROUTE).json()
        policy = original["policy"] | {"wake_time": "09:30", "windows": [window(date="2030-01-03")]}
        update = {"revision": original["revision"], "policy": policy}
        edited = client.put(ROUTE, json=update)
        assert edited.status_code == 200, edited.text
        assert client.put(ROUTE, json=update).status_code == 409
        chat = _policy_snapshot(app.state.runtime)
        assert chat["system.agenda.wake_time"] == "09:30"
        assert chat["system.agenda.windows"] == edited.json()["policy"]["windows"]
    with TestClient(
        create_app(settings, adapter=ControlledPlatform()),
        base_url="http://127.0.0.1:8020",
        client=("127.0.0.1", 52000),
    ) as client:
        assert client.get(ROUTE).json()["policy"] == edited.json()["policy"]


async def test_live_holds_resources_through_actual_wind_down(runtime, monkeypatch):
    clock = await setup_clock(runtime)
    runtime.settings.data["features"]["live_enabled"] = True
    worker = Worker()
    clock.registry.register(worker)
    await apply(clock, at("19:59"), modes={"live": "fixed", "producer": "auto"}, windows=[window()])
    monkeypatch.setattr(runtime.live, "blocking_tasks", lambda: ["round"])
    await clock.tick(now=at("20:00"))
    assert runtime.live.state == "winding_down"
    assert not worker.running and clock.block_reason("producer", now=at("20:03"))
    await clock.tick(now=at("20:03"))
    assert not worker.running
    monkeypatch.setattr(runtime.live, "blocking_tasks", lambda: [])
    await runtime.live._finalize_wind_down()
    await clock.tick(now=at("20:04"))
    assert worker.running and not clock.block_reason("producer", now=at("20:04"))


async def test_plugin_disable_isolation_and_cross_account_stale_edit(runtime, monkeypatch):
    clock = await setup_clock(runtime)
    worker = Worker()
    clock.registry.register(worker)
    now = at("14:00")
    view = await apply(clock, now, modes={"producer": "auto"})
    assert worker.running
    clock.registry.set_enabled("producer", False)
    await clock.tick(now=now + 1)
    assert not worker.running
    assert not clock.status(now=now + 1).current
    with pytest.raises(ValueError, match="未注册"):
        await apply(clock, now, modes={"missing": "auto"})
    runtime.operations.configure({"enabled": True}, account_id="fixture-second", character=runtime.character)
    with pytest.raises(AgendaConflict):
        await clock.apply(AgendaUpdate(revision=view.revision, policy=view.policy), now=now + 2)
    assert not clock.status(now=now + 2).policy.enabled


def test_policy_metadata_and_read_only_guards():
    from tuber_studio.agent.agenda.control_specs import AGENDA_CONTROL_SPECS, WINDOW_CONTROL_SPECS
    from tuber_studio.agent.agenda.models import AgendaWindow

    for model, specs in ((AgendaWindow, WINDOW_CONTROL_SPECS), (AgendaPolicy, AGENDA_CONTROL_SPECS)):
        assert {spec.model_binding for spec in specs} == {
            f"{model.__name__}.{name}" for name in model.model_fields
        }
        assert all(spec.read_only and spec.allowed_scopes == ["persistent"] for spec in specs)
