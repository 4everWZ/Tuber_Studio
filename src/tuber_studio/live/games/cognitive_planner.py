"""Dual-brain Cognitive Planner and Idempotent Executor for Live Games."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from collections import deque
from collections.abc import Callable
from copy import deepcopy
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from .milestone_store import (
    PLANNER_TOOL_NAMES,
    GameDeltaEvent,
    GameDirective,
    GameMilestoneStore,
    GamePlanSnapshot,
    detect_game_state_deltas,
)
from .stardew_device import DeviceCommand, StardewDevice

logger = logging.getLogger(__name__)

_UNSET = object()
_DEVICE_ACTIONS = frozenset(
    {"takeover", "release", "turn_right", "next_slot", "till_front", "plant_front", "water_front"}
)

_PLANNER_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "active_goal": {"type": "string"},
        "plan_steps": {"type": "array", "items": {"type": "string"}},
        "proactive_cue": {"type": ["string", "null"]},
        "tool_calls": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "tool": {"type": "string", "enum": list(PLANNER_TOOL_NAMES)},
                    "args": {"type": "object"},
                },
                "required": ["tool", "args"],
            },
        },
        "game_directives": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "action_id": {"type": "string"},
                    "action": {"type": "string"},
                    "params": {"type": "object"},
                    "priority": {"type": "integer"},
                    "reason": {"type": "string"},
                    "preconditions": {"type": "object"},
                },
                "required": ["action"],
            },
        },
    },
}


def _stable_uuid(action_id: str) -> UUID:
    try:
        return UUID(str(action_id))
    except (ValueError, AttributeError):
        return uuid5(NAMESPACE_URL, f"tuber-studio-game-action:{action_id}")


def _record_milestone_events(
    milestone_store: GameMilestoneStore,
    game_id: str,
    status: dict[str, Any],
    events: list[GameDeltaEvent],
    *,
    save_key: str = "default",
) -> None:
    for ev in events:
        if not ev.milestone:
            continue
        if ev.kind == "day_changed":
            ms_key = f"stardew:day:{status.get('season', '')}:{status.get('day')}"
        elif ev.kind == "wave_changed":
            ms_key = f"pvz:{status.get('level', '')}:wave:{status.get('wave')}"
        else:
            ms_key = f"{game_id}:{ev.kind}:{int(ev.created_at)}"
        milestone_store.record_milestone(
            game_id, ms_key, ev.summary, kind=ev.kind,
            day=status.get("day"), season=status.get("season"), wave=status.get("wave"),
            save_key=save_key, metadata=ev.delta,
        )


class GameCognitivePlanner:
    """Asynchronous slow planner maintaining tactical goals, tool calls, and fallback planning."""

    def __init__(
        self,
        milestone_store: GameMilestoneStore,
        *,
        llm: Any = None,
        roi_inspector: Callable[..., Any] | None = None,
        on_event: Callable[[GameDeltaEvent], Any] | None = None,
    ) -> None:
        self.milestone_store = milestone_store
        self.llm = llm
        self.roi_inspector = roi_inspector
        self.on_event = on_event
        self.snapshots: dict[str, GamePlanSnapshot] = {}
        self._last_status: dict[str, dict[str, Any]] = {}
        self._pending_events: deque[GameDeltaEvent] = deque(maxlen=64)

    def _emit(self, event: GameDeltaEvent) -> GameDeltaEvent:
        self._pending_events.append(event)
        if callable(self.on_event):
            try:
                self.on_event(event)
            except Exception:
                logger.exception("GameCognitivePlanner on_event callback failed")
        return event

    def drain_events(self) -> list[GameDeltaEvent]:
        items = list(self._pending_events)
        self._pending_events.clear()
        return items

    def get_snapshot(self, game_id: str) -> GamePlanSnapshot | None:
        return self.snapshots.get(game_id)

    def resume_from_store(
        self, game_id: str, *, save_key: str = "default", epoch: int = 0
    ) -> GamePlanSnapshot:
        resumed = self.milestone_store.resume_state(game_id, save_key=save_key)
        snapshot = GamePlanSnapshot(
            game_id=game_id, active_goal=resumed["active_goal"],
            plan_steps=resumed["plan_steps"], epoch=epoch, source="resumed",
        )
        self.snapshots[game_id] = snapshot
        return snapshot

    def _ensure_snapshot(self, game_id: str, *, epoch: int = 0) -> GamePlanSnapshot:
        snap = self.snapshots.get(game_id)
        return snap if snap is not None else self.resume_from_store(game_id, epoch=epoch)

    # ---- Planner Tools ----

    def propose_game_goal(
        self,
        game_id: str,
        goal: str,
        plan_steps: list[str] | None = None,
        *,
        save_key: str = "default",
        day: int | None = None,
        season: str | None = None,
        wave: int | None = None,
        round_num: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_goal = str(goal or "").strip()
        steps = [str(s).strip() for s in (plan_steps or []) if str(s).strip()]
        saved = self.milestone_store.save_active_goal(
            game_id, clean_goal, plan_steps=steps, save_key=save_key,
            day=day, season=season, wave=wave, round_num=round_num, metadata=metadata,
        )
        snap = self._ensure_snapshot(game_id)
        updated = snap.model_copy(update={
            "active_goal": clean_goal, "plan_steps": steps,
            "paused_for_owner": False, "pause_reason": None, "updated_at": time.time(),
        })
        self.snapshots[game_id] = updated
        self._emit(GameDeltaEvent(
            game_id=game_id, kind="goal_proposed", summary=f"设定游戏目标：{clean_goal}",
            urgency="low", epoch=updated.epoch, delta={"active_goal": clean_goal, "plan_steps": steps},
        ))
        return saved

    def enqueue_game_actions(
        self,
        game_id: str,
        actions: list[dict[str, Any] | GameDirective],
        *,
        epoch: int | None = None,
    ) -> list[GameDirective]:
        snap = self._ensure_snapshot(game_id, epoch=epoch or 0)
        eff_epoch = snap.epoch if epoch is None else int(epoch)
        existing_by_id = {d.action_id: d for d in snap.game_directives}
        directives: list[GameDirective] = []
        for item in actions:
            if isinstance(item, GameDirective):
                directive = item if item.epoch is not None else item.model_copy(update={"epoch": eff_epoch})
            else:
                raw = dict(item)
                raw.setdefault("game_id", game_id)
                if raw.get("epoch") is None:
                    raw["epoch"] = eff_epoch
                directive = GameDirective.model_validate(raw)
            prior_snap = existing_by_id.get(directive.action_id)
            if prior_snap is not None:
                if prior_snap.action == directive.action and prior_snap.params == directive.params:
                    continue
                directive = directive.model_copy(update={"action_id": f"{directive.action_id}:{uuid4().hex[:6]}"})
            prior_db = self.milestone_store.get_action_attempt(game_id, directive.action_id)
            if prior_db is not None and (
                prior_db["action"] != directive.action or prior_db["params"] != directive.params
            ):
                directive = directive.model_copy(update={"action_id": f"{directive.action_id}:{uuid4().hex[:6]}"})
            existing_by_id[directive.action_id] = directive
            directives.append(directive)
        self.snapshots[game_id] = snap.model_copy(
            update={"game_directives": list(snap.game_directives) + directives, "updated_at": time.time()}
        )
        return directives

    async def request_screen_roi(
        self,
        game_id: str,
        region: str = "full",
        reason: str = "",
        question: str = "",
        *,
        frame: Any = None,
        roi_inspector: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        """On-demand visual ROI inspection hook (invoked only when planner requests it)."""
        inspector = roi_inspector or self.roi_inspector
        inspection_result: Any = None
        status = "requested"
        if callable(inspector):
            payload = {
                "game_id": game_id, "region": region, "reason": reason,
                "question": question, "frame": frame,
            }
            try:
                sig = inspect.signature(inspector)
                if all(k in sig.parameters for k in ("region", "question")):
                    kwargs = {"region": region, "question": question}
                    for opt_k, opt_v in (("reason", reason), ("frame", frame), ("game_id", game_id)):
                        if opt_k in sig.parameters:
                            kwargs[opt_k] = opt_v
                    res = inspector(**kwargs)
                else:
                    res = inspector(payload)
            except (TypeError, ValueError):
                res = inspector(payload)
            if inspect.isawaitable(res):
                res = await res
            inspection_result = res
            status = "inspected"

        roi_record = {
            "region": region, "reason": reason, "question": question,
            "status": status, "result": inspection_result, "requested_at": time.time(),
        }
        snap = self._ensure_snapshot(game_id)
        self.snapshots[game_id] = snap.model_copy(
            update={"roi_requested": roi_record, "updated_at": time.time()}
        )
        self._emit(GameDeltaEvent(
            game_id=game_id, kind="roi_inspected",
            summary=f"按需画面巡检 ({region})：{reason or question or '确认界面状态'}",
            urgency="normal", epoch=snap.epoch, delta=roi_record,
        ))
        return roi_record

    def pause_for_owner_help(
        self, game_id: str, reason: str, *, cue: str | None = None
    ) -> dict[str, Any]:
        clean_reason = str(reason or "需要号主确认或手动操作").strip()
        clean_cue = cue or f"先暂停自动操作，麻烦号主看一下：{clean_reason}"
        snap = self._ensure_snapshot(game_id)
        self.snapshots[game_id] = snap.model_copy(update={
            "paused_for_owner": True, "pause_reason": clean_reason,
            "proactive_cue": clean_cue, "game_directives": [], "updated_at": time.time(),
        })
        self._emit(GameDeltaEvent(
            game_id=game_id, kind="owner_help_requested", summary=f"请求号主协助：{clean_reason}",
            urgency="high", epoch=snap.epoch, delta={"reason": clean_reason}, proactive_cue=clean_cue,
        ))
        return {"paused_for_owner": True, "reason": clean_reason, "proactive_cue": clean_cue}

    def record_game_milestone(
        self,
        game_id: str,
        milestone_key: str,
        summary: str,
        *,
        kind: str = "milestone",
        day: int | None = None,
        season: str | None = None,
        wave: int | None = None,
        round_num: int | None = None,
        save_key: str = "default",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        saved = self.milestone_store.record_milestone(
            game_id, milestone_key, summary, kind=kind, day=day, season=season,
            wave=wave, round_num=round_num, save_key=save_key, metadata=metadata,
        )
        snap = self._ensure_snapshot(game_id)
        self._emit(GameDeltaEvent(
            game_id=game_id, kind="milestone_recorded", summary=summary,
            urgency="normal", milestone=True, epoch=snap.epoch,
            delta={"milestone_key": milestone_key, "day": day, "season": season, "wave": wave, "round_num": round_num},
        ))
        return saved

    async def execute_tool(
        self,
        game_id: str,
        tool_name: str,
        args: dict[str, Any] | None = None,
        *,
        epoch: int = 0,
        save_key: str = "default",
        status: dict[str, Any] | None = None,
        roi_inspector: Callable[..., Any] | None = None,
        frame: Any = None,
    ) -> Any:
        payload = dict(args or {})
        st = status or {}
        if tool_name == "propose_game_goal":
            return self.propose_game_goal(
                game_id, str(payload.get("goal") or payload.get("active_goal") or ""),
                payload.get("plan_steps"), save_key=save_key,
                day=payload.get("day", st.get("day")), season=payload.get("season", st.get("season")),
                wave=payload.get("wave", st.get("wave")), round_num=payload.get("round_num"),
                metadata=payload.get("metadata"),
            )
        if tool_name == "enqueue_game_actions":
            raw_actions = payload.get("actions") or payload.get("directives") or []
            if isinstance(raw_actions, dict):
                raw_actions = [raw_actions]
            return [d.model_dump() for d in self.enqueue_game_actions(game_id, raw_actions, epoch=epoch)]
        if tool_name == "request_screen_roi":
            return await self.request_screen_roi(
                game_id, region=str(payload.get("region") or "full"),
                reason=str(payload.get("reason") or ""), question=str(payload.get("question") or ""),
                frame=frame if frame is not None else payload.get("frame"), roi_inspector=roi_inspector,
            )
        if tool_name == "pause_for_owner_help":
            return self.pause_for_owner_help(
                game_id, str(payload.get("reason") or "需要号主确认"), cue=payload.get("cue"),
            )
        if tool_name == "record_game_milestone":
            return self.record_game_milestone(
                game_id, str(payload.get("milestone_key") or f"ms-{int(time.time())}"),
                str(payload.get("summary") or ""), kind=str(payload.get("kind") or "milestone"),
                day=payload.get("day", st.get("day")), season=payload.get("season", st.get("season")),
                wave=payload.get("wave", st.get("wave")), round_num=payload.get("round_num"),
                save_key=save_key, metadata=payload.get("metadata"),
            )
        raise ValueError(f"未知游戏规划工具: {tool_name}")

    async def _call_llm(self, llm: Any, messages: list[dict[str, Any]]) -> dict[str, Any]:
        if hasattr(llm, "generate_json") and callable(llm.generate_json):
            cfg_max = int((getattr(llm, "config", None) or {}).get("max_tokens", 2048) or 2048)
            raw = await llm.generate_json(
                messages,
                _PLANNER_RESPONSE_SCHEMA,
                max_tokens=max(1024, min(4096, cfg_max)),
            )
        elif callable(llm):
            raw = llm(messages, _PLANNER_RESPONSE_SCHEMA)
            if inspect.isawaitable(raw):
                raw = await raw
        else:
            raise TypeError("LLM provider does not support generate_json or callable invocation")
        if not isinstance(raw, dict):
            raise ValueError("Planner LLM response must be a JSON object")
        return raw

    def _build_planner_messages(
        self,
        game_id: str,
        status: dict[str, Any],
        resumed: dict[str, Any],
        delta: dict[str, Any],
        delta_events: list[GameDeltaEvent],
        *,
        roi_result: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        ctx: dict[str, Any] = {
            "game_id": game_id,
            "status": status,
            "resumed_goal": resumed.get("active_goal", ""),
            "resumed_plan_steps": resumed.get("plan_steps", []),
            "recent_milestones": [
                {"key": m["milestone_key"], "day": m.get("day"), "wave": m.get("wave"), "summary": m.get("summary")}
                for m in resumed.get("milestones", [])[:5]
            ],
            "status_delta": delta,
            "delta_events": [e.summary for e in delta_events],
        }
        if roi_result is not None:
            ctx["roi_inspection"] = roi_result
        return [
            {
                "role": "system",
                "content": (
                    "你是直播游戏认知规划器（Slow Brain）。根据当前状态、延续目标、里程碑和变化，"
                    "调用工具或输出规划：propose_game_goal / enqueue_game_actions / "
                    "request_screen_roi / pause_for_owner_help / record_game_milestone。"
                ),
            },
            {"role": "user", "content": json.dumps(ctx, ensure_ascii=False)},
        ]

    def _record_status_deltas(
        self, game_id: str, status: dict[str, Any], *, epoch: int, save_key: str
    ) -> tuple[dict[str, Any], list[GameDeltaEvent]]:
        prev = self._last_status.get(game_id)
        delta, events = detect_game_state_deltas(game_id, prev, status, epoch=epoch)
        self._last_status[game_id] = deepcopy(status)
        for ev in events:
            self._emit(ev)
        _record_milestone_events(self.milestone_store, game_id, status, events, save_key=save_key)
        return delta, events

    async def plan_once(
        self,
        game_id: str,
        status: dict[str, Any],
        *,
        adapter: Any = None,
        llm: Any = _UNSET,
        roi_inspector: Callable[..., Any] | None = None,
        frame: Any = None,
        epoch: int = 0,
        save_key: str = "default",
        run_fallback: bool = True,
    ) -> GamePlanSnapshot:
        """Run one slow cognitive planning cycle; cleanly falls back when LLM is unavailable."""
        delta, delta_events = self._record_status_deltas(game_id, status, epoch=epoch, save_key=save_key)
        resumed = self.milestone_store.resume_state(game_id, save_key=save_key)
        base_snap = self._ensure_snapshot(game_id, epoch=epoch).model_copy(update={
            "active_goal": resumed["active_goal"], "plan_steps": resumed["plan_steps"],
            "game_directives": [], "status_delta": delta, "roi_requested": None, "epoch": epoch,
        })
        self.snapshots[game_id] = base_snap

        effective_llm = self.llm if llm is _UNSET else llm
        if effective_llm is None:
            return self._fallback_snapshot(game_id, base_snap, delta_events, adapter=adapter, run_fallback=run_fallback)

        roi_result: dict[str, Any] | None = None
        try:
            for round_idx in range(2):
                messages = self._build_planner_messages(
                    game_id, status, resumed, delta, delta_events, roi_result=roi_result
                )
                raw = await self._call_llm(effective_llm, messages)
                if raw.get("active_goal") or raw.get("plan_steps"):
                    self.propose_game_goal(
                        game_id, str(raw.get("active_goal") or base_snap.active_goal),
                        raw.get("plan_steps") if raw.get("plan_steps") is not None else base_snap.plan_steps,
                        save_key=save_key, day=status.get("day"), season=status.get("season"), wave=status.get("wave"),
                    )
                called_roi = False
                for call in raw.get("tool_calls") or ():
                    if not isinstance(call, dict) or not call.get("tool"):
                        continue
                    t_name = str(call["tool"]).strip()
                    t_args = call.get("args") if isinstance(call.get("args"), dict) else {}
                    t_res = await self.execute_tool(
                        game_id, t_name, t_args, epoch=epoch, save_key=save_key,
                        status=status, roi_inspector=roi_inspector, frame=frame,
                    )
                    if t_name == "request_screen_roi":
                        roi_result = t_res
                        called_roi = True
                if raw.get("game_directives"):
                    self.enqueue_game_actions(game_id, list(raw["game_directives"]), epoch=epoch)

                snap = self.snapshots[game_id]
                cue = raw.get("proactive_cue")
                if cue is None and not snap.proactive_cue:
                    cue = next((e.proactive_cue for e in delta_events if e.proactive_cue), None)
                if cue is not None:
                    snap = snap.model_copy(update={"proactive_cue": cue})
                    self.snapshots[game_id] = snap
                if called_roi and round_idx == 0 and not snap.game_directives and not snap.paused_for_owner:
                    continue
                break

            final_snap = self.snapshots[game_id].model_copy(
                update={"source": "llm", "epoch": epoch, "status_delta": delta, "updated_at": time.time()}
            )
            self.snapshots[game_id] = final_snap
            return final_snap
        except Exception as exc:
            logger.warning("Cognitive planner LLM cycle failed for %s, falling back: %s", game_id, exc)
            return self._fallback_snapshot(game_id, base_snap, delta_events, adapter=adapter, run_fallback=run_fallback)

    def _fallback_snapshot(
        self,
        game_id: str,
        base_snap: GamePlanSnapshot,
        delta_events: list[GameDeltaEvent],
        *,
        adapter: Any = None,
        run_fallback: bool = True,
    ) -> GamePlanSnapshot:
        extra_delta = dict(base_snap.status_delta)
        cue = next((e.proactive_cue for e in delta_events if e.proactive_cue), base_snap.proactive_cue)
        if run_fallback and adapter is not None and hasattr(adapter, "decide_and_step"):
            step_res = adapter.decide_and_step()
            extra_delta["fallback_step"] = step_res
            if not cue and isinstance(step_res, dict):
                msg = (step_res.get("result") or {}).get("message")
                if msg:
                    cue = str(msg)
        snap = base_snap.model_copy(update={
            "source": "fallback", "status_delta": extra_delta, "proactive_cue": cue, "updated_at": time.time(),
        })
        self.snapshots[game_id] = snap
        return snap


class GameExecutor:
    """Asynchronous sequential executor with idempotent action_id dedup and <1s invalidation."""

    def __init__(
        self,
        milestone_store: GameMilestoneStore,
        *,
        stardew_device: StardewDevice | None = None,
        on_delta: Callable[[GameDeltaEvent], Any] | None = None,
        on_executed: Callable[[], Any] | None = None,
    ) -> None:
        self.milestone_store = milestone_store
        self.stardew_device = stardew_device
        self.on_delta = on_delta
        self.on_executed = on_executed
        self._pending: list[GameDirective] = []
        self._lock = asyncio.Lock()
        self._wake_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._current_epoch: int = 0
        self._owner: str = "studio"
        self._in_flight_device_cmd: tuple[UUID, UUID] | None = None
        self._deltas: deque[GameDeltaEvent] = deque(maxlen=64)
        self._last_statuses: dict[str, dict[str, Any]] = {}
        self._loop_task: asyncio.Task[Any] | None = None

    def attach_stardew_device(self, device: StardewDevice | None) -> None:
        self.stardew_device = device

    def sync_context(self, *, epoch: int | None = None, owner: str | None = None) -> None:
        if epoch is not None:
            self._current_epoch = int(epoch)
        if owner is not None:
            self._owner = str(owner)

    def pending_count(self) -> int:
        return len(self._pending)

    def pending_directives(self) -> list[GameDirective]:
        return list(self._pending)

    def _emit_delta(self, event: GameDeltaEvent) -> GameDeltaEvent:
        self._deltas.append(event)
        if callable(self.on_delta):
            try:
                self.on_delta(event)
            except Exception:
                logger.exception("GameExecutor on_delta callback failed")
        return event

    def recent_deltas(self, *, limit: int = 10) -> list[GameDeltaEvent]:
        return [] if limit <= 0 else list(self._deltas)[-limit:]

    def drain_deltas(self) -> list[GameDeltaEvent]:
        items = list(self._deltas)
        self._deltas.clear()
        return items

    def enqueue(
        self, directives: list[GameDirective | dict[str, Any]], *, session_id: str = ""
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for item in directives:
            directive = item if isinstance(item, GameDirective) else GameDirective.model_validate(item)
            attempt = self.milestone_store.record_action_attempt(
                directive.game_id, directive.action_id,
                epoch=self._current_epoch if directive.epoch is None else directive.epoch,
                action=directive.action, params=directive.params, status="pending",
                session_id=session_id, owner=self._owner,
                requested_by=directive.requested_by, gift_name=directive.gift_name,
            )
            if attempt.get("deduplicated"):
                results.append({"action_id": directive.action_id, "status": attempt["status"], "deduplicated": True})
                continue
            self._pending.append(directive)
            results.append({"action_id": directive.action_id, "status": "pending", "deduplicated": False})
        if self._pending:
            self._pending.sort(key=lambda d: -d.priority)
            self._wake_event.set()
        return results

    def invalidate_sync(
        self, reason: str = "invalidated", *, new_epoch: int | None = None, owner: str | None = None
    ) -> list[str]:
        """Synchronously flush all pending directives and bump epoch/owner."""
        if owner is not None:
            self._owner = str(owner)
        self._current_epoch = int(new_epoch) if new_epoch is not None else self._current_epoch + 1

        flushed_ids: list[str] = []
        affected_games: set[str] = set()
        while self._pending:
            item = self._pending.pop(0)
            flushed_ids.append(item.action_id)
            affected_games.add(item.game_id)
            self.milestone_store.update_action_status(
                item.game_id, item.action_id, status="invalidated", error=reason,
                epoch=self._current_epoch, owner=self._owner,
            )
        for gid in affected_games or {"stardew_valley"}:
            if flushed_ids or reason in {"human_takeover", "takeover", "control_owner_changed", "disconnect"}:
                self._emit_delta(GameDeltaEvent(
                    game_id=gid, kind="plan_invalidated", urgency="high", epoch=self._current_epoch,
                    summary=f"规划已立即失效并清空 {len(flushed_ids)} 条待执行动作（原因：{reason}）",
                    delta={"reason": reason, "owner": self._owner, "flushed_action_ids": flushed_ids},
                    proactive_cue="控制权或游戏状态发生变化，已立即停止后续自动动作。",
                ))
        self._wake_event.set()
        return flushed_ids

    async def invalidate(
        self,
        reason: str = "invalidated",
        *,
        new_epoch: int | None = None,
        owner: str | None = None,
        cancel_in_flight: bool = True,
    ) -> dict[str, Any]:
        """Immediately (<1s) flush pending actions and cancel any unclaimed in-flight device command."""
        flushed_ids = self.invalidate_sync(reason=reason, new_epoch=new_epoch, owner=owner)
        cancelled_device = None
        if cancel_in_flight and self._in_flight_device_cmd and self.stardew_device and self.stardew_device.directory:
            sess, cmd_id = self._in_flight_device_cmd
            try:
                cancelled_device = await self.stardew_device.async_cancel(sess, cmd_id)
            except Exception as exc:
                cancelled_device = {"status": "cancel_error", "error": str(exc)}
            finally:
                self._in_flight_device_cmd = None
        return {
            "invalidated": True, "reason": reason, "epoch": self._current_epoch,
            "owner": self._owner, "flushed_count": len(flushed_ids),
            "flushed_action_ids": flushed_ids, "device_cancel": cancelled_device,
        }

    @staticmethod
    def _check_adapter_preconditions(status: dict[str, Any], preconditions: dict[str, Any]) -> str | None:
        if not preconditions:
            return None
        checks = (
            ("min_stamina", status.get("stamina", 0) < preconditions.get("min_stamina", 0), "体力不足"),
            ("min_sun", status.get("sun", 0) < preconditions.get("min_sun", 0), "阳光不足"),
            ("day", status.get("day") != preconditions.get("day"), "日期前置条件不匹配"),
            ("wave", status.get("wave") != preconditions.get("wave"), "波次前置条件不匹配"),
            ("location", status.get("location") != preconditions.get("location"), "地点前置条件不匹配"),
        )
        for key, failed, msg in checks:
            if key in preconditions and failed:
                return f"{msg}（{key}={preconditions[key]}）"
        return None

    @staticmethod
    def _check_device_preconditions(directive: GameDirective, state: dict[str, Any]) -> str | None:
        if directive.action not in {"takeover", "release"}:
            if state.get("owner") != "studio" or not state.get("can_act", True):
                return "当前由号主控制或角色不可行动"
        if directive.action.endswith("_front"):
            farm = state.get("farm") or {}
            inv = farm.get("inventory") or []
            slot = farm.get("slot", 0)
            equipped = inv[slot] if 0 <= slot < len(inv) else None
            front_key = (farm.get("front") or {}).get("key")
            exp_target = directive.target or directive.preconditions.get("front_key")
            exp_item = directive.item or directive.preconditions.get("equipped_item")
            if exp_target is not None and front_key != exp_target:
                return f"面前地块已变化（期望 {exp_target}，实际 {front_key}）"
            if exp_item is not None and (not equipped or equipped.get("item") != exp_item):
                return f"手持物品已变化（期望 {exp_item}）"
        return None

    async def step_directive(
        self,
        directive: GameDirective | dict[str, Any],
        *,
        adapter: Any = None,
        device: StardewDevice | None = None,
        session_id: str = "",
    ) -> dict[str, Any]:
        """Execute a single directive with idempotency, epoch, owner, and precondition enforcement."""
        dir_obj = directive if isinstance(directive, GameDirective) else GameDirective.model_validate(directive)
        target_device = device if device is not None else self.stardew_device

        async with self._lock:
            existing = self.milestone_store.get_action_attempt(dir_obj.game_id, dir_obj.action_id)
            if existing:
                if existing["action"] != dir_obj.action or existing["params"] != dir_obj.params:
                    raise ValueError(f"动作编号 {dir_obj.action_id} 已绑定其他请求")
                if existing["status"] == "completed":
                    return dict(existing["result"]) | {
                        "action_id": dir_obj.action_id, "status": "completed",
                        "success": True, "deduplicated": True,
                    }
                if existing["status"] in {"invalidated", "cancelled", "executing"}:
                    return {
                        "action_id": dir_obj.action_id, "status": existing["status"],
                        "success": False, "deduplicated": True, "error": existing.get("error", ""),
                    }
                self.milestone_store.update_action_status(
                    dir_obj.game_id, dir_obj.action_id, status="executing",
                    epoch=self._current_epoch if dir_obj.epoch is None else dir_obj.epoch, owner=self._owner,
                )
            else:
                self.milestone_store.record_action_attempt(
                    dir_obj.game_id, dir_obj.action_id,
                    epoch=self._current_epoch if dir_obj.epoch is None else dir_obj.epoch,
                    action=dir_obj.action, params=dir_obj.params, status="executing",
                    session_id=session_id, owner=self._owner,
                    requested_by=dir_obj.requested_by, gift_name=dir_obj.gift_name,
                )

            if self._owner != "studio" and dir_obj.action not in {"takeover", "release"}:
                return await self._reject_invalid(dir_obj, "control_owner_changed")
            if dir_obj.epoch is not None and dir_obj.epoch != self._current_epoch:
                return await self._reject_invalid(dir_obj, "epoch_mismatch")

            use_device = bool(
                target_device is not None
                and target_device.directory is not None
                and (dir_obj.action in _DEVICE_ACTIONS or dir_obj.game_id == "stardew_device")
            )
            if use_device:
                assert target_device is not None
                return await self._execute_on_device(dir_obj, target_device)
            if adapter is None:
                raise ValueError(f"未提供游戏适配器以执行 {dir_obj.game_id}.{dir_obj.action}")
            return await self._execute_on_adapter(dir_obj, adapter)

    async def _reject_invalid(
        self, dir_obj: GameDirective, reason: str, *, new_epoch: int | None = None, owner: str | None = None
    ) -> dict[str, Any]:
        eff_epoch = self._current_epoch if new_epoch is None else new_epoch
        await self.invalidate(reason=reason, new_epoch=eff_epoch, owner=owner or self._owner)
        self.milestone_store.update_action_status(
            dir_obj.game_id, dir_obj.action_id, status="invalidated", error=reason, epoch=eff_epoch
        )
        return {
            "action_id": dir_obj.action_id, "status": "invalidated",
            "success": False, "deduplicated": False, "reason": reason,
        }

    async def _execute_on_device(self, dir_obj: GameDirective, device: StardewDevice) -> dict[str, Any]:
        transition = await device.async_observe_transition()
        state = (transition.get("status") or {}).get("state") or {}
        if (
            not transition["online"]
            or (dir_obj.action not in {"takeover", "release"} and transition["owner"] != "studio")
            or (dir_obj.epoch is not None and transition["epoch"] is not None and dir_obj.epoch != transition["epoch"])
        ):
            new_epoch = transition["epoch"] if transition["epoch"] is not None else self._current_epoch + 1
            reason = ",".join(transition.get("reasons") or ()) or "device_state_invalidated"
            return await self._reject_invalid(
                dir_obj, reason, new_epoch=new_epoch, owner=transition.get("owner") or self._owner
            )

        pre_err = self._check_device_preconditions(dir_obj, state)
        if pre_err:
            self.milestone_store.update_action_status(dir_obj.game_id, dir_obj.action_id, status="failed", error=pre_err)
            self._emit_delta(GameDeltaEvent(
                game_id=dir_obj.game_id, kind="action_failed", summary=f"实机动作前置校验失败：{pre_err}",
                urgency="normal", action_id=dir_obj.action_id, epoch=self._current_epoch,
                delta={"action": dir_obj.action, "error": pre_err},
            ))
            return {"action_id": dir_obj.action_id, "status": "failed", "success": False, "deduplicated": False, "error": pre_err}

        sess_uuid = UUID(str(state["session"]))
        cmd_uuid = _stable_uuid(dir_obj.action_id)
        cmd = DeviceCommand(
            session=sess_uuid, id=cmd_uuid, epoch=int(state["epoch"]),
            action=dir_obj.action,  # type: ignore[arg-type]
            target=dir_obj.target or dir_obj.params.get("target"),
            item=dir_obj.item or dir_obj.params.get("item"),
        )
        self._in_flight_device_cmd = (sess_uuid, cmd_uuid)
        try:
            receipt = await device.async_submit(cmd)
        except Exception as exc:
            self._in_flight_device_cmd = None
            self.milestone_store.update_action_status(dir_obj.game_id, dir_obj.action_id, status="failed", error=str(exc))
            return {"action_id": dir_obj.action_id, "status": "failed", "success": False, "deduplicated": False, "error": str(exc)}

        receipt_status = receipt.get("status", "pending")
        final_status = "completed" if receipt_status in {"pending", "completed", "ok", "succeeded"} else str(receipt_status)
        self.milestone_store.update_action_status(
            dir_obj.game_id, dir_obj.action_id, status=final_status, result=receipt, epoch=int(state["epoch"])
        )
        self._emit_delta(GameDeltaEvent(
            game_id=dir_obj.game_id, kind="action_executed", summary=f"已提交实机动作 {dir_obj.action}",
            urgency="low", action_id=dir_obj.action_id, epoch=int(state["epoch"]),
            delta={"action": dir_obj.action, "receipt": receipt},
        ))
        return receipt | {
            "action_id": dir_obj.action_id, "device_status": receipt_status,
            "status": final_status, "success": True, "deduplicated": False,
        }

    async def _execute_on_adapter(self, dir_obj: GameDirective, adapter: Any) -> dict[str, Any]:
        before_status = adapter.get_status()
        pre_err = self._check_adapter_preconditions(before_status, dir_obj.preconditions)
        if pre_err:
            self.milestone_store.update_action_status(dir_obj.game_id, dir_obj.action_id, status="failed", error=pre_err)
            self._emit_delta(GameDeltaEvent(
                game_id=dir_obj.game_id, kind="action_failed", summary=f"动作前置条件未满足：{pre_err}",
                urgency="normal", action_id=dir_obj.action_id, epoch=self._current_epoch,
                delta={"action": dir_obj.action, "error": pre_err},
            ))
            return {"action_id": dir_obj.action_id, "status": "failed", "success": False, "deduplicated": False, "error": pre_err}

        res = adapter.execute_action(dir_obj.action, dir_obj.params)
        after_status = adapter.get_status()
        success = bool(res.get("success", True))
        final_status = "completed" if success else "failed"
        self.milestone_store.update_action_status(
            dir_obj.game_id, dir_obj.action_id, status=final_status, result=res,
            error="" if success else str(res.get("message", "")), epoch=self._current_epoch,
        )

        prev_ref = self._last_statuses.get(dir_obj.game_id, before_status)
        self._last_statuses[dir_obj.game_id] = deepcopy(after_status)
        _, state_deltas = detect_game_state_deltas(dir_obj.game_id, prev_ref, after_status, epoch=self._current_epoch)
        for ev in state_deltas:
            self._emit_delta(ev)
        _record_milestone_events(self.milestone_store, dir_obj.game_id, after_status, state_deltas)

        self._emit_delta(GameDeltaEvent(
            game_id=dir_obj.game_id, kind="action_executed" if success else "action_failed",
            summary=str(res.get("message") or f"执行 {dir_obj.action}"),
            urgency="low" if success else "normal", action_id=dir_obj.action_id,
            epoch=self._current_epoch, delta={"action": dir_obj.action, "result": res},
        ))
        if callable(self.on_executed):
            self.on_executed()
        return dict(res) | {
            "action_id": dir_obj.action_id, "status": final_status,
            "success": success, "deduplicated": False, "state": after_status,
        }

    async def step_once(
        self,
        *,
        adapter_provider: Callable[[str], Any] | None = None,
        adapter: Any = None,
        device: StardewDevice | None = None,
        session_id: str = "",
    ) -> dict[str, Any] | None:
        if not self._pending:
            return None
        directive = self._pending.pop(0)
        resolved_adapter = adapter_provider(directive.game_id) if (adapter is None and callable(adapter_provider)) else adapter
        return await self.step_directive(directive, adapter=resolved_adapter, device=device, session_id=session_id)

    async def run_loop(
        self, *, adapter_provider: Callable[[str], Any] | None = None, poll_interval: float = 0.2
    ) -> None:
        """Background step loop consuming queued directives and invalidating on device transitions."""
        interval = max(0.05, min(float(poll_interval), 0.5))
        while not self._stop_event.is_set():
            if self.stardew_device and self.stardew_device.directory:
                transition = await self.stardew_device.async_observe_transition()
                if transition["invalidated"] and (transition["changed"] or self._pending):
                    await self.invalidate(
                        reason=",".join(transition["reasons"]) or "device_invalidated",
                        new_epoch=transition["epoch"], owner=transition["owner"],
                    )
            if self._pending and self._owner == "studio":
                await self.step_once(adapter_provider=adapter_provider)
                continue
            self._wake_event.clear()
            if self._stop_event.is_set():
                break
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=interval)
            except TimeoutError:
                continue

    def start(self, *, adapter_provider: Callable[[str], Any] | None = None, poll_interval: float = 0.2) -> asyncio.Task[Any]:
        if self._loop_task is not None and not self._loop_task.done():
            return self._loop_task
        self._stop_event.clear()
        self._loop_task = asyncio.create_task(
            self.run_loop(adapter_provider=adapter_provider, poll_interval=poll_interval)
        )
        return self._loop_task

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        task = self._loop_task
        self._loop_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


__all__ = [
    "PLANNER_TOOL_NAMES",
    "GameCognitivePlanner",
    "GameDeltaEvent",
    "GameDirective",
    "GameExecutor",
    "GameMilestoneStore",
    "GamePlanSnapshot",
    "detect_game_state_deltas",
]
