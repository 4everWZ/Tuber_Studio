"""Tests for Milestone D4 Dual-Brain Game Cognitive Planner, Executor, StardewDevice, and Control Specs."""

from __future__ import annotations

import asyncio
import json
import time
from uuid import uuid4

import pytest

from tuber_studio.core.config import ROOT
from tuber_studio.core.control_plane import ControlOp
from tuber_studio.core.store import Store
from tuber_studio.live.control_specs import LiveControlProvider
from tuber_studio.live.facade import (
    GameDirective,
    GameExecutor,
    GameLivestreamService,
    GameMilestoneStore,
    LiveFacade,
    StardewDevice,
    create_live_facade,
)


def _character_seeds() -> list[dict]:
    return json.loads((ROOT / "config/characters.json").read_text(encoding="utf-8"))


class _FakePlannerLLM:
    def __init__(self, responses: list[dict] | None = None, *, error: Exception | None = None) -> None:
        self.responses = list(responses or [])
        self.error = error
        self.calls: list[list[dict]] = []

    async def generate_json(self, messages, schema, *, max_tokens: int = 800):
        del schema, max_tokens
        self.calls.append(messages)
        if self.error is not None:
            raise self.error
        if not self.responses:
            return {}
        return self.responses.pop(0)


@pytest.mark.asyncio
async def test_stardew_multiday_goal_persistence_and_resume(tmp_path):
    db_path = tmp_path / "game_state.sqlite3"
    store1 = Store(db_path, _character_seeds())
    try:
        llm1 = _FakePlannerLLM(
            [
                {
                    "tool_calls": [
                        {
                            "tool": "propose_game_goal",
                            "args": {
                                "goal": "春季农场日常：浇水、收获并砍树攒木材",
                                "plan_steps": ["给防风草浇水", "砍树收集木材", "夜里回屋睡觉进入第6天"],
                            },
                        }
                    ],
                    "game_directives": [
                        {"action_id": "sd-water-day5", "action": "water_crops", "priority": 2},
                        {"action_id": "sd-sleep-day5", "action": "sleep_day", "priority": 1},
                    ],
                    "proactive_cue": "先给干涸的防风草浇水，然后准备休息迎接第6天！",
                }
            ]
        )
        svc1 = GameLivestreamService(store=store1, llm=llm1)
        step1 = await svc1.step_planner_once()
        assert step1["mode"] == "planner"
        assert step1["executed"] is True
        assert step1["execution"]["action_id"] == "sd-water-day5"
        assert step1["execution"]["success"] is True

        # Execute the second queued directive (sleep_day -> transitions Day 5 -> Day 6)
        step2 = await svc1.executor.step_once(adapter=svc1.get_active_adapter())
        assert step2 is not None
        assert step2["success"] is True
        assert svc1.get_active_adapter().day == 6

        world = svc1.snapshot_for_world_state()
        assert world["active_goal"] == "春季农场日常：浇水、收获并砍树攒木材"
        assert len(world["plan_steps"]) == 3
        assert world["recent_milestones"]
        assert world["recent_milestones"][0]["day"] == 6
        assert svc1.plan_status()["snapshot"]["proactive_cue"] is not None
    finally:
        store1.close()

    # Cross-session resume on fresh Store & GameLivestreamService
    store2 = Store(db_path, _character_seeds())
    try:
        svc2 = GameLivestreamService(store=store2)
        resumed_world = svc2.snapshot_for_world_state()
        assert resumed_world["active_goal"] == "春季农场日常：浇水、收获并砍树攒木材"
        assert resumed_world["plan_steps"] == ["给防风草浇水", "砍树收集木材", "夜里回屋睡觉进入第6天"]
        assert resumed_world["game_status"]["day"] == 6
        assert any(ms["day"] == 6 for ms in resumed_world["recent_milestones"])
    finally:
        store2.close()


@pytest.mark.asyncio
async def test_idempotent_action_id_resubmission_and_conflict(tmp_path):
    db_path = tmp_path / "idempotent.sqlite3"
    store1 = Store(db_path, _character_seeds())
    calls: list[str] = []
    try:
        svc1 = GameLivestreamService(store=store1)
        adapter = svc1.get_active_adapter()
        orig_exec = adapter.execute_action

        def tracked_exec(action, params=None):
            calls.append(action)
            return orig_exec(action, params)

        adapter.execute_action = tracked_exec  # type: ignore[method-assign]

        directive = GameDirective(
            action_id="water-once-001",
            game_id="stardew_valley",
            action="water_crops",
            epoch=svc1.control_version,
        )
        res1 = await svc1.enqueue_or_execute(directive)
        assert res1["success"] is True
        assert res1["deduplicated"] is False
        assert len(calls) == 1

        # Resubmit same action_id in-process -> deduplicated, no second execution
        res2 = await svc1.enqueue_or_execute(directive)
        assert res2["success"] is True
        assert res2["deduplicated"] is True
        assert len(calls) == 1

        # Conflicting payload under same action_id raises ValueError
        with pytest.raises(ValueError, match="已绑定其他请求"):
            await svc1.enqueue_or_execute(
                GameDirective(
                    action_id="water-once-001",
                    game_id="stardew_valley",
                    action="chop_wood",
                    epoch=svc1.control_version,
                )
            )
    finally:
        store1.close()

    # Resubmit after restart on fresh Store/Service -> still deduplicated via game_session_logs
    store2 = Store(db_path, _character_seeds())
    try:
        svc2 = GameLivestreamService(store=store2)
        adapter2 = svc2.get_active_adapter()
        calls2: list[str] = []
        orig_exec2 = adapter2.execute_action

        def tracked_exec2(action, params=None):
            calls2.append(action)
            return orig_exec2(action, params)

        adapter2.execute_action = tracked_exec2  # type: ignore[method-assign]
        res3 = await svc2.enqueue_or_execute(
            {"action_id": "water-once-001", "game_id": "stardew_valley", "action": "water_crops"}
        )
        assert res3["success"] is True
        assert res3["deduplicated"] is True
        assert len(calls2) == 0
    finally:
        store2.close()


@pytest.mark.asyncio
async def test_stardew_device_epoch_takeover_invalidation_under_1s(tmp_path):
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    session_id = uuid4()
    inbox = bridge_dir / str(session_id)
    inbox.mkdir()

    def write_state(*, owner: str = "studio", epoch: int = 1, can_act: bool = True, observed: float | None = None):
        payload = {
            "session": str(session_id),
            "owner": owner,
            "epoch": epoch,
            "can_act": can_act,
            "observed": time.time() * 1000 if observed is None else observed,
            "farm": {
                "slot": 0,
                "inventory": [{"item": "(T)Hoe"}],
                "front": {"key": "Farm:2:1"},
            },
        }
        (bridge_dir / "state.json").write_text(json.dumps(payload), encoding="utf-8")

    write_state(owner="studio", epoch=1)
    device = StardewDevice(bridge_dir)
    store = Store(tmp_path / "device.sqlite3", _character_seeds())
    try:
        svc = GameLivestreamService(store=store, stardew_device=device)
        svc.control_version = 1
        svc.executor.sync_context(epoch=1, owner="studio")

        # Async submit one unclaimed device command
        cmd_id = str(uuid4())
        res = await svc.enqueue_or_execute(
            GameDirective(
                action_id=cmd_id,
                game_id="stardew_valley",
                action="till_front",
                epoch=1,
                target="Farm:2:1",
                item="(T)Hoe",
            )
        )
        assert res["success"] is True
        assert (inbox / f"{cmd_id}.request").exists()

        # Enqueue additional pending directives
        await svc.enqueue_or_execute(
            GameDirective(action_id="pending-a", game_id="stardew_valley", action="water_crops", epoch=1),
            execute_now=False,
        )
        await svc.enqueue_or_execute(
            GameDirective(action_id="pending-b", game_id="stardew_valley", action="chop_wood", epoch=1),
            execute_now=False,
        )
        assert svc.executor.pending_count() == 2

        # Human takeover on device (owner="operator", epoch=2)
        write_state(owner="operator", epoch=2)
        t0 = time.monotonic()
        inv_result = await svc.step_planner_once()
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0
        assert inv_result["status"] == "invalidated"
        assert svc.owner == "operator"
        assert svc.control_version == 2
        assert svc.executor.pending_count() == 0
        # Unclaimed request file on disk was cancelled
        assert (inbox / f"{cmd_id}.cancelled").exists()
        assert not (inbox / f"{cmd_id}.request").exists()

        # Stale epoch directive is rejected immediately
        stale_res = await svc.enqueue_or_execute(
            GameDirective(action_id="stale-act", game_id="stardew_valley", action="water_crops", epoch=1)
        )
        assert stale_res["status"] == "invalidated"
        assert stale_res["success"] is False

        # Explicit handle_human_takeover when studio regains control then loses it via disconnect
        await svc.handle_human_takeover(owner="studio", reason="owner_released", new_epoch=3)
        write_state(owner="studio", epoch=3)
        svc.executor.sync_context(epoch=3, owner="studio")
        await svc.enqueue_or_execute(
            GameDirective(action_id="queued-before-disconnect", game_id="stardew_valley", action="water_crops", epoch=3),
            execute_now=False,
        )
        assert svc.executor.pending_count() == 1

        # Simulate disconnect (stale observed timestamp)
        write_state(owner="studio", epoch=3, observed=0)
        t1 = time.monotonic()
        disc_res = await svc.step_planner_once()
        assert (time.monotonic() - t1) < 1.0
        assert disc_res["status"] == "invalidated"
        assert svc.executor.pending_count() == 0
    finally:
        store.close()


@pytest.mark.asyncio
async def test_executor_background_loop_invalidates_on_device_takeover_under_1s(tmp_path):
    bridge_dir = tmp_path / "loop_bridge"
    bridge_dir.mkdir()
    session_id = uuid4()
    (bridge_dir / str(session_id)).mkdir()
    state = {
        "session": str(session_id),
        "owner": "studio",
        "epoch": 1,
        "can_act": True,
        "observed": time.time() * 1000,
    }
    (bridge_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")

    device = StardewDevice(bridge_dir)
    milestone_store = GameMilestoneStore()
    executor = GameExecutor(milestone_store, stardew_device=device)
    executor.sync_context(epoch=1, owner="studio")
    executor.start(poll_interval=0.05)
    try:
        # Pause owner temporarily so queued items remain pending until device flips to operator
        executor.sync_context(epoch=1, owner="operator")
        executor._pending.append(
            GameDirective(action_id="bg-1", game_id="stardew_valley", action="water_crops", epoch=1)
        )
        assert executor.pending_count() == 1

        # Flip device state to takeover/epoch=2 and wait up to 0.8s (<1s)
        (bridge_dir / "state.json").write_text(
            json.dumps(state | {"owner": "operator", "epoch": 2, "observed": time.time() * 1000}),
            encoding="utf-8",
        )
        deadline = time.monotonic() + 0.8
        while executor.pending_count() > 0 and time.monotonic() < deadline:
            await asyncio.sleep(0.03)
        assert executor.pending_count() == 0
        deltas = executor.drain_deltas()
        assert any(d.kind == "plan_invalidated" for d in deltas)
    finally:
        await executor.stop()
        milestone_store.close()


@pytest.mark.asyncio
async def test_pvz_wave_planning_and_emergency_wave_delta_detection(tmp_path):
    store = Store(tmp_path / "pvz.sqlite3", _character_seeds())
    try:
        llm = _FakePlannerLLM(
            [
                {
                    "tool_calls": [
                        {
                            "tool": "propose_game_goal",
                            "args": {
                                "goal": "PVZ 1-3 稳住向日葵经济并应对前线突进僵尸",
                                "plan_steps": ["监测僵尸列位置", "紧急时使用樱桃炸弹清场", "记录波次里程碑"],
                            },
                        },
                        {
                            "tool": "record_game_milestone",
                            "args": {
                                "milestone_key": "pvz:1-3:wave:3",
                                "summary": "推进至第3波僵尸攻势",
                                "wave": 3,
                            },
                        },
                    ],
                    "game_directives": [
                        {
                            "action_id": "pvz-emergency-bomb",
                            "action": "use_cherry_bomb",
                            "priority": 10,
                            "preconditions": {"min_sun": 150},
                        }
                    ],
                }
            ]
        )
        svc = GameLivestreamService(store=store, llm=llm)
        svc.switch_game("pvz")
        pvz = svc.get_active_adapter()

        # First baseline status snapshot in planner
        await svc.planner.plan_once("pvz", pvz.get_status(), llm=None, run_fallback=False)
        svc.planner.drain_events()

        # Advance wave & place a breaching zombie at col=1.8 (< 2.5)
        pvz.wave = 3
        pvz.sun = 200
        pvz.zombies.append({"row": 2, "col": 1.8, "hp": 10, "type": "铁桶僵尸"})

        res = await svc.step_planner_once()
        assert res["mode"] == "planner"
        assert res["executed"] is True
        assert res["execution"]["success"] is True
        assert len(pvz.zombies) == 0

        delta_kinds = {d["kind"] for d in res["deltas"]}
        assert "wave_changed" in delta_kinds
        assert "emergency_wave" in delta_kinds
        assert "milestone_recorded" in delta_kinds
        emergency_ev = next(d for d in res["deltas"] if d["kind"] == "emergency_wave")
        assert emergency_ev["urgency"] == "critical"
        assert emergency_ev["proactive_cue"]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_on_demand_roi_inspection_and_planner_tools(tmp_path):
    store = Store(tmp_path / "roi.sqlite3", _character_seeds())
    roi_calls: list[dict] = []

    async def fake_roi_inspector(payload: dict) -> dict:
        roi_calls.append(payload)
        return {"detected_dialog": "体力不足提示框", "recommended": "eat_snack"}

    try:
        # Round 1: LLM requests screen ROI; Round 2: LLM reads ROI result and enqueues eat_snack
        llm = _FakePlannerLLM(
            [
                {
                    "tool_calls": [
                        {
                            "tool": "request_screen_roi",
                            "args": {
                                "region": "bottom_left_hud",
                                "reason": "确认体力条与背包状态",
                                "question": "当前是否弹出体力不足提示？",
                            },
                        }
                    ]
                },
                {
                    "game_directives": [
                        {"action_id": "roi-eat-snack", "action": "eat_snack", "priority": 5}
                    ],
                    "proactive_cue": "看到画面左下角提示体力快见底了，先吃一块点心补补！",
                },
            ]
        )
        svc = GameLivestreamService(store=store, llm=llm, roi_inspector=fake_roi_inspector)

        # Normal cycle without request_screen_roi never calls roi_inspector (zero polling)
        idle_llm = _FakePlannerLLM([{"active_goal": "巡田", "plan_steps": ["观察"]}])
        await svc.planner.plan_once("stardew_valley", svc.get_active_adapter().get_status(), llm=idle_llm, run_fallback=False)
        assert len(roi_calls) == 0

        # Now run cycle where planner invokes request_screen_roi on demand
        res = await svc.step_planner_once(frame={"mock_frame": "hud"})
        assert len(roi_calls) == 1
        assert roi_calls[0]["region"] == "bottom_left_hud"
        assert res["snapshot"]["roi_requested"] is not None
        assert res["snapshot"]["roi_requested"]["status"] == "inspected"
        assert res["execution"]["action"] == "eat_snack"
        assert res["execution"]["success"] is True

        # Also verify pause_for_owner_help tool
        pause_res = await svc.planner.execute_tool(
            "stardew_valley",
            "pause_for_owner_help",
            {"reason": "弹出存档覆盖确认框，请号主决定"},
        )
        assert pause_res["paused_for_owner"] is True
        assert svc.planner.get_snapshot("stardew_valley").paused_for_owner is True
    finally:
        store.close()


@pytest.mark.asyncio
async def test_llm_unavailable_or_disabled_falls_back_to_decide_and_step(tmp_path):
    store = Store(tmp_path / "fallback.sqlite3", _character_seeds())
    try:
        svc = GameLivestreamService(store=store, llm=None, planner_enabled=True)
        adapter = svc.get_active_adapter()
        decide_calls = 0
        orig_decide = adapter.decide_and_step

        def tracked_decide():
            nonlocal decide_calls
            decide_calls += 1
            return orig_decide()

        adapter.decide_and_step = tracked_decide  # type: ignore[method-assign]

        # Case 1: llm=None
        res_no_llm = await svc.step_planner_once()
        assert res_no_llm["mode"] == "fallback"
        assert res_no_llm["executed"] is True
        assert decide_calls == 1

        # Case 2: planner_enabled=False even when LLM is attached
        svc.attach_llm(_FakePlannerLLM([{"active_goal": "不应调用"}]))
        svc.set_planner_enabled(False)
        res_disabled = await svc.step_planner_once()
        assert res_disabled["mode"] == "fallback"
        assert decide_calls == 2
        assert len(svc.llm.calls) == 0

        # Case 3: LLM raises RuntimeError -> graceful fallback without crashing
        svc.set_planner_enabled(True)
        svc.attach_llm(_FakePlannerLLM(error=RuntimeError("gateway timeout")))
        res_err = await svc.step_planner_once()
        assert res_err["mode"] == "fallback"
        assert res_err["executed"] is True
        assert decide_calls == 3
    finally:
        store.close()


@pytest.mark.asyncio
async def test_control_plane_registration_and_scope_behavior_for_new_live_specs(runtime):
    provider = LiveControlProvider()
    specs = {spec.target: spec for spec in provider.specs()}

    expected = {
        "live.duplex_barge_in_enabled": ("boolean", "T0"),
        "live.game_planner_enabled": ("boolean", "T0"),
        "live.proactive_commentary_cooldown_seconds": ("number", "T0"),
    }
    for target, (schema_type, tier) in expected.items():
        assert target in specs
        spec = specs[target]
        assert spec.domain == "live"
        assert spec.risk_tier == tier
        assert spec.allowed_scopes == ["persistent", "session"]
        assert spec.value_schema.get("type") == schema_type
        assert spec.model_binding is not None

    rt = runtime
    facade: LiveFacade = create_live_facade(rt.live)

    # Persistent updates write to LiveOptions / base_options()
    await provider.apply_op(
        rt, ControlOp(domain="live", target="live.duplex_barge_in_enabled", value=False), scope="persistent"
    )
    await provider.apply_op(
        rt, ControlOp(domain="live", target="live.game_planner_enabled", value=False), scope="persistent"
    )
    await provider.apply_op(
        rt,
        ControlOp(domain="live", target="live.proactive_commentary_cooldown_seconds", value=45),
        scope="persistent",
    )

    assert provider.read_value(rt, "live.duplex_barge_in_enabled", scope="persistent") is False
    assert provider.read_value(rt, "live.game_planner_enabled", scope="persistent") is False
    assert provider.read_value(rt, "live.proactive_commentary_cooldown_seconds", scope="persistent") == 45.0
    assert rt.live.game_livestream.planner_enabled is False

    # Session override leaves persistent base intact and clears cleanly
    await provider.apply_op(
        rt, ControlOp(domain="live", target="live.game_planner_enabled", value=True), scope="session"
    )
    await provider.apply_op(
        rt,
        ControlOp(domain="live", target="live.proactive_commentary_cooldown_seconds", value=12.5),
        scope="session",
    )
    assert provider.read_value(rt, "live.game_planner_enabled", scope="session") is True
    assert provider.read_value(rt, "live.game_planner_enabled", scope="persistent") is False
    assert provider.read_value(rt, "live.proactive_commentary_cooldown_seconds", scope="session") == 12.5
    assert facade.live_options()["game_planner_enabled"] is True
    assert rt.live.game_livestream.planner_enabled is True

    await provider.clear_overrides(rt)
    assert provider.read_value(rt, "live.game_planner_enabled", scope="session") is False
    assert provider.read_value(rt, "live.proactive_commentary_cooldown_seconds", scope="session") == 45.0
    assert rt.live.game_livestream.planner_enabled is False

    # Schedule scope rejected, bool rejected for cooldown
    with pytest.raises(ValueError, match="不支持作用域"):
        await provider.apply_op(
            rt, ControlOp(domain="live", target="live.game_planner_enabled", value=True), scope="schedule"
        )
    with pytest.raises(ValueError, match="必须为数值"):
        await provider.apply_op(
            rt,
            ControlOp(domain="live", target="live.proactive_commentary_cooldown_seconds", value=True),
            scope="session",
        )
