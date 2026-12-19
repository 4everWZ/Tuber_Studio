"""Durable timed and time-window live broadcast schedules with operations staggering."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from uuid import uuid4

from ...core.control_plane import merge_effective_dict
from ...core.store import dump
from ...core.time import WEEKDAY_LABELS, daily_window_bounds, format_local_datetime, parse_local_datetime
from ...infra.inference.providers import public_error
from .overrides import validate_session_override
from .schedule_models import LiveScheduleCreate as LiveScheduleCreate
from .schedule_models import LiveScheduleUpdate as LiveScheduleUpdate
from .schedule_models import LiveScheduleWindow


class LiveSchedules:
    """Persistent scheduler for timed/recurring live broadcasts with OvertimeTheater & ops stagger."""

    def __init__(self, live) -> None:
        self.live = live
        self.runtime = live.runtime
        self.store = live.store
        self.settings = live.settings
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._tick_lock = asyncio.Lock()
        self._stopping_from_schedule = False
        self._wind_down_ended_rows: list[dict] = []
        self._closed = False
        self.store.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS live_schedules(
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                label TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                start_at REAL,
                end_at REAL,
                duration_minutes INTEGER,
                start_time TEXT,
                end_time TEXT,
                weekdays TEXT NOT NULL DEFAULT '[]',
                timezone TEXT NOT NULL DEFAULT 'Asia/Taipei',
                base_duration_minutes INTEGER NOT NULL DEFAULT 60,
                max_overtime_minutes INTEGER NOT NULL DEFAULT 120,
                extension_step_minutes INTEGER NOT NULL DEFAULT 15,
                auto_pause_operations INTEGER NOT NULL DEFAULT 1,
                paused_operations INTEGER NOT NULL DEFAULT 0,
                paused_ops_snapshot TEXT NOT NULL DEFAULT '{}',
                last_run_key TEXT NOT NULL DEFAULT '',
                last_error TEXT,
                session_override TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS live_schedules_status_idx
                ON live_schedules(enabled, status, start_at, end_at);
            """
        )
        columns = {row[1] for row in self.store.db.execute("PRAGMA table_info(live_schedules)")}
        if "session_override" not in columns:
            with self.store.db:
                self.store.db.execute(
                    "ALTER TABLE live_schedules ADD COLUMN session_override TEXT NOT NULL DEFAULT '{}'"
                )

    def live_enabled(self) -> bool:
        return bool(self.settings.data.get("features", {}).get("live_enabled", False))

    def _default_timezone(self) -> str:
        return str(self.live.timezone() or "Asia/Taipei")

    def start(self) -> None:
        """Start the background live schedule loop if not already running."""
        self._closed = False
        if (agenda := getattr(self.runtime, "agenda", None)) is not None:
            agenda.start(self)
            return
        if self._task is not None and not self._task.done():
            self._wake.set()
            return
        self._wake.clear()
        self._task = asyncio.create_task(self._loop())

    async def close(self) -> None:
        """Stop the background live schedule loop cleanly without altering persisted schedule state."""
        self._closed = True
        if (agenda := getattr(self.runtime, "agenda", None)) is not None:
            agenda.detach(self)
        self._wake.set()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _next_wake_seconds(self, *, now: float | None = None) -> float | None:
        now = time.time() if now is None else float(now)
        rows = self.store.all("SELECT * FROM live_schedules WHERE enabled=1")
        nearest: float | None = None
        for row in rows:
            candidates: list[float] = []
            if row["kind"] in {"duration", "once_window"}:
                if row["status"] == "scheduled" and row["start_at"] is not None:
                    candidates.append(float(row["start_at"]))
                if row["end_at"] is not None:
                    candidates.append(float(row["end_at"]))
            elif row["kind"] == "daily_window" and row["start_time"] and row["end_time"]:
                weekdays = json.loads(row["weekdays"] or "[]")
                active_key, _, active_end, next_start, _ = daily_window_bounds(
                    now, row["start_time"], row["end_time"], row["timezone"], weekdays
                )
                if row["status"] == "active" and row["end_at"] is not None:
                    candidates.append(float(row["end_at"]))
                elif active_key and active_end is not None:
                    if row["last_run_key"] != active_key:
                        candidates.append(now)
                    elif next_start is not None:
                        candidates.append(next_start)
                elif next_start is not None:
                    candidates.append(next_start)
            for target in candidates:
                delay = max(0.0, target - now)
                if not delay and row["status"] == "scheduled":
                    if self.live.state in {"paused", "winding_down"}:
                        delay = 15.0
                    elif row.get("last_error"):
                        delay = max(0.0, float(row["updated_at"]) + 15.0 - now)
                if nearest is None or delay < nearest:
                    nearest = delay
        if self.live.overtime_theater.active and self.live.overtime_theater.scheduled_end_at is not None:
            ot_delay = max(0.0, float(self.live.overtime_theater.scheduled_end_at) - now)
            if nearest is None or ot_delay < nearest:
                nearest = ot_delay
        return nearest

    async def _loop(self) -> None:
        try:
            await self.tick()
        except asyncio.CancelledError:
            return
        except Exception:
            pass
        while not self._closed:
            try:
                self._wake.clear()
                delay = self._next_wake_seconds()
                wait_seconds = 15.0 if delay is None else min(delay, 15.0)
                if wait_seconds > 0 and not self._wake.is_set():
                    try:
                        await asyncio.wait_for(self._wake.wait(), timeout=wait_seconds)
                    except TimeoutError:
                        pass
                if self._closed:
                    break
                await self.tick()
            except asyncio.CancelledError:
                break
            except Exception:
                await asyncio.sleep(5)

    def _serialize(self, row: dict, *, now: float) -> dict:
        weekdays = json.loads(row.get("weekdays") or "[]")
        tz = row.get("timezone") or "Asia/Taipei"
        start_at = float(row["start_at"]) if row.get("start_at") is not None else None
        end_at = float(row["end_at"]) if row.get("end_at") is not None else None
        if (
            row["status"] == "active"
            and self.live.overtime_theater.active
            and self.live.overtime_theater.scheduled_end_at is not None
        ):
            end_at = max(end_at or 0.0, float(self.live.overtime_theater.scheduled_end_at))

        next_start_at = start_at if row["status"] == "scheduled" and start_at is not None else None
        next_end_at = end_at if end_at is not None and row["status"] in {"scheduled", "active"} else None

        if row["kind"] == "daily_window" and row.get("start_time") and row.get("end_time"):
            active_key, act_s, act_e, nxt_s, nxt_e = daily_window_bounds(
                now, row["start_time"], row["end_time"], tz, weekdays
            )
            if row["status"] == "active":
                start_at = start_at or act_s
                end_at = end_at or act_e
                next_end_at = end_at
                next_start_at = nxt_s
            elif row["enabled"]:
                if active_key and row.get("last_run_key") != active_key and act_s is not None and act_e is not None:
                    next_start_at = act_s
                    next_end_at = act_e
                else:
                    next_start_at = nxt_s
                    next_end_at = nxt_e

        remaining = max(0, int(end_at - now)) if row["status"] == "active" and end_at is not None else None
        default_label = (
            f"限时直播 {row['duration_minutes']} 分钟"
            if row["kind"] == "duration" and row.get("duration_minutes")
            else (
                f"每日直播 {row['start_time']}–{row['end_time']}"
                if row["kind"] == "daily_window"
                else "定时直播时间段"
            )
        )
        return {
            "id": row["id"],
            "kind": row["kind"],
            "label": row["label"] or default_label,
            "status": row["status"],
            "enabled": bool(row["enabled"]),
            "start_at": start_at,
            "end_at": end_at,
            "start_local_display": format_local_datetime(start_at, tz),
            "end_local_display": format_local_datetime(end_at, tz),
            "next_start_at": next_start_at,
            "next_end_at": next_end_at,
            "next_start_local_display": format_local_datetime(next_start_at, tz),
            "next_end_local_display": format_local_datetime(next_end_at, tz),
            "duration_minutes": row.get("duration_minutes"),
            "start_time": row.get("start_time"),
            "end_time": row.get("end_time"),
            "weekdays": weekdays,
            "weekday_labels": [WEEKDAY_LABELS[d] for d in weekdays if 0 <= d <= 6],
            "timezone": tz,
            "base_duration_minutes": int(row.get("base_duration_minutes") or 60),
            "max_overtime_minutes": int(row.get("max_overtime_minutes") or 0),
            "extension_step_minutes": int(row.get("extension_step_minutes") or 15),
            "auto_pause_operations": bool(row.get("auto_pause_operations", 1)),
            "paused_operations": bool(row.get("paused_operations", 0)),
            "remaining_seconds": remaining,
            "last_error": row.get("last_error"),
            "session_override": self._parse_override(row.get("session_override")),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }

    @staticmethod
    def _parse_override(raw: Any) -> dict[str, Any]:
        if isinstance(raw, dict):
            return dict(raw)
        if not raw or not isinstance(raw, str):
            return {}
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            return {}

    async def _apply_schedule_override(self, schedule_id: str, session_override: dict[str, Any]) -> None:
        layer = getattr(self.live, "overrides", None)
        if layer is None or not session_override:
            return
        rundown_ov = session_override.get("rundown")
        preset_id = rundown_ov.get("preset") if isinstance(rundown_ov, dict) else None
        layer.apply_session_patch(
            session_override,
            preset_id=preset_id if isinstance(preset_id, str) else None,
            schedule_id=schedule_id,
            replace=True,
        )
        if hasattr(self.live, "online_songs"):
            self.live.online_songs.sync()
        if hasattr(self.live, "send_overlay"):
            await self.live.send_overlay({"type": "scene"})

    async def _clear_overrides_for_ended(self, ended_rows: list[dict]) -> None:
        layer = getattr(self.live, "overrides", None)
        if layer is None:
            return
        active = layer.active()
        ended_ids = {row["id"] for row in ended_rows if row.get("id")}
        if active is None or active.get("schedule_id") not in ended_ids:
            return
        other = self.store.one(
            "SELECT id, session_override FROM live_schedules "
            "WHERE enabled=1 AND status='active' ORDER BY COALESCE(end_at, 9999999999) ASC, updated_at DESC LIMIT 1"
        )
        other_override = self._parse_override(other.get("session_override")) if other else {}
        if other and other_override:
            await self._apply_schedule_override(other["id"], other_override)
        else:
            layer.clear()
            if hasattr(self.live, "online_songs"):
                self.live.online_songs.sync()
            if hasattr(self.live, "send_overlay"):
                await self.live.send_overlay({"type": "scene"})

    def update_session_override(
        self, schedule_id: str, patch: dict[str, Any], *, replace: bool = False
    ) -> dict[str, Any]:
        """Update or merge validated session_override on an existing live schedule."""
        row = self.store.one("SELECT * FROM live_schedules WHERE id=?", (schedule_id,))
        if row is None:
            raise ValueError("找不到指定的定时直播计划")
        current = {} if replace else self._parse_override(row.get("session_override"))
        candidate = merge_effective_dict(current, patch)
        validated = validate_session_override(candidate)
        now = time.time()
        with self.store.db:
            self.store.db.execute(
                "UPDATE live_schedules SET session_override=?, updated_at=? WHERE id=?",
                (dump(validated), now, schedule_id),
            )
        layer = getattr(self.live, "overrides", None)
        if row["status"] == "active" and layer is not None:
            rundown_ov = validated.get("rundown")
            preset_id = rundown_ov.get("preset") if isinstance(rundown_ov, dict) else None
            if validated:
                layer.apply_session_patch(
                    validated,
                    preset_id=preset_id if isinstance(preset_id, str) else None,
                    schedule_id=schedule_id,
                    replace=True,
                )
            elif (layer.active() or {}).get("schedule_id") == schedule_id:
                layer.clear()
        updated = self.store.one("SELECT * FROM live_schedules WHERE id=?", (schedule_id,))
        return self._serialize(updated, now=now)

    def list(self, *, now: float | None = None, include_finished: bool = True) -> list[dict]:
        """Return serialized live schedules ordered active -> scheduled -> recent finished."""
        now = time.time() if now is None else float(now)
        active_rows = self.store.all(
            "SELECT * FROM live_schedules WHERE status='active' ORDER BY end_at ASC, created_at ASC"
        )
        scheduled_rows = self.store.all(
            "SELECT * FROM live_schedules WHERE status='scheduled' ORDER BY COALESCE(start_at, created_at) ASC"
        )
        if not include_finished:
            return [self._serialize(r, now=now) for r in (*active_rows, *scheduled_rows)]
        other_rows = self.store.all(
            "SELECT * FROM live_schedules WHERE status NOT IN ('active','scheduled') "
            "ORDER BY updated_at DESC LIMIT 15"
        )
        return [self._serialize(r, now=now) for r in (*active_rows, *scheduled_rows, *other_rows)]

    def active(self, *, now: float | None = None) -> dict | None:
        """Return the active live schedule with nearest end timestamp, if any."""
        now = time.time() if now is None else float(now)
        row = self.store.one(
            "SELECT * FROM live_schedules WHERE enabled=1 AND status='active' "
            "ORDER BY COALESCE(end_at, 9999999999) ASC, updated_at DESC LIMIT 1"
        )
        return self._serialize(row, now=now) if row else None

    def status(self, *, now: float | None = None) -> dict:
        """Return combined live schedule status including feature flag & OvertimeTheater."""
        now = time.time() if now is None else float(now)
        items = self.list(now=now)
        active_item = self.active(now=now)
        paused_by_live = bool(
            self.store.one("SELECT 1 FROM live_schedules WHERE paused_operations=1 AND status='active' LIMIT 1")
        )
        return {
            "live_enabled": self.live_enabled(),
            "active_schedule": active_item,
            "items": items,
            "schedules": items,
            "overtime": self.live.overtime_theater.status(now=now),
            "operations_paused_by_live": paused_by_live,
        }

    async def _pause_operations_if_needed(self) -> tuple[bool, dict]:
        """The shared agenda handles resource contention without changing authorization."""
        if (agenda := getattr(self.runtime, "agenda", None)) is not None and agenda.policy().enabled:
            return False, {}
        ops = getattr(self.runtime, "operations", None)
        if ops is None:
            return False, {}
        policy = ops.policy()
        if not policy.get("enabled") or policy.get("emergency"):
            return False, {}

        snapshot = {
            "account_id": policy.get("account_id"),
            "character_id": policy.get("character_id"),
            "character_version": policy.get("character_version"),
        }
        browsing = getattr(self.runtime, "browsing", None)
        if browsing is not None and hasattr(browsing, "stop"):
            await browsing.stop(emergency=False)
            if ops.policy().get("enabled"):
                ops.configure({"enabled": False})
        else:
            ops.configure({"enabled": False})
        snapshot["epoch"] = ops.policy().get("epoch")
        snapshot["control_generation"] = getattr(browsing, "control_generation", None)
        return True, snapshot

    async def _restore_operations_if_needed(self, rows: list[dict], *, now: float) -> str | None:
        """Restore autonomous operations once all live schedules that paused it have ended."""
        paused_rows = [row for row in rows if row.get("paused_operations")]
        if not paused_rows:
            return None
        still_pausing = self.store.one(
            "SELECT 1 FROM live_schedules WHERE enabled=1 AND status='active' AND paused_operations=1 LIMIT 1"
        )
        if still_pausing is not None:
            return None

        ops = getattr(self.runtime, "operations", None)
        if ops is None:
            return None
        policy = ops.policy()
        if policy.get("emergency") or policy.get("enabled"):
            return None

        snapshot: dict = {}
        for row in reversed(paused_rows):
            try:
                parsed = json.loads(row.get("paused_ops_snapshot") or "{}")
                if isinstance(parsed, dict) and parsed.get("account_id"):
                    snapshot = parsed
                    break
            except Exception:
                continue

        browsing = getattr(self.runtime, "browsing", None)
        role = self.runtime.character or {}
        if (
            not snapshot or any(snapshot.get(k) != policy.get(k) for k in (
                "account_id", "character_id", "character_version", "epoch"
            ))
            or snapshot.get("character_id") != role.get("id")
            or snapshot.get("character_version") != role.get("version")
            or snapshot.get("control_generation") != getattr(browsing, "control_generation", None)
            or getattr(browsing, "account", snapshot["account_id"]) != snapshot["account_id"]
        ):
            return "运营授权、账号或角色已变更，未自动恢复"
        if browsing is not None and hasattr(browsing, "set_enabled"):
            try:
                await browsing.set_enabled(True)
                return None
            except Exception as error:
                return public_error(error)

        try:
            ops.configure({"enabled": True}, account_id=snapshot["account_id"], character=role)
        except Exception as error:
            return public_error(error)
        return None

    async def _activate_live_window(
        self,
        *,
        win_start: float,
        win_end: float,
        base_duration_minutes: int,
        max_overtime_minutes: int,
        extension_step_minutes: int,
        auto_pause_operations: bool,
        now: float,
        schedule_id: str | None = None,
        session_override: dict[str, Any] | None = None,
    ) -> tuple[bool, dict]:
        if not self.live_enabled():
            raise ValueError("直播功能未启用（features.live_enabled=false），无法自动开播")
        ops = getattr(self.runtime, "operations", None)
        if ops and ops.policy().get("emergency"):
            raise ValueError("紧急停止仍有效，未自动开播")
        if self.live.state in {"paused", "winding_down"}:
            raise ValueError("直播暂停或收尾中，未自动开播")
        layer = getattr(self.live, "overrides", None)
        previous = layer.active() if layer else None
        was_stopped = self.live.state == "stopped"
        paused_ops, snapshot = await self._pause_operations_if_needed() if auto_pause_operations else (False, {})
        try:
            if schedule_id and session_override:
                await self._apply_schedule_override(schedule_id, session_override)
            if ops and ops.policy().get("emergency"):
                raise ValueError("紧急停止仍有效，未自动开播")
            if self.live.state == "stopped":
                await self.live.control("start")
            if self.live.state != "live":
                raise ValueError("直播未启动")
            theater = self.live.overtime_theater
            if not theater.active:
                theater.start_window(
                    base_duration_minutes=base_duration_minutes or max(1, round((win_end - win_start) / 60)),
                    max_overtime_minutes=max_overtime_minutes,
                    extension_step_minutes=extension_step_minutes,
                    now=win_start,
                )
                theater.base_end_at = theater.scheduled_end_at = win_end
                theater.tick(now=now)
        except (Exception, asyncio.CancelledError):
            try:
                if was_stopped and self.live.state == "live":
                    await self.live.control("stop")
            finally:
                if layer and schedule_id and session_override:
                    layer.clear()
                    if previous:
                        layer.apply_session_patch(
                            previous["overrides"], schedule_id=previous.get("schedule_id"),
                            preset_id=previous.get("preset_id"), replace=True,
                        )
                    self.live.online_songs.sync()
                if paused_ops:
                    await self._restore_operations_if_needed(
                        [{"paused_operations": True, "paused_ops_snapshot": dump(snapshot)}], now=now,
                    )
            raise
        return paused_ops, snapshot

    async def on_wind_down_completed(self, *, now: float | None = None) -> str | None:
        """Clear schedule overrides and restore operations once graceful wind-down finishes."""
        ended_rows, self._wind_down_ended_rows = list(self._wind_down_ended_rows), []
        now_ts = time.time() if now is None else float(now)
        if not ended_rows:
            # A manually requested graceful stop must not restart this same window.
            ended_rows = self.store.all("SELECT * FROM live_schedules WHERE enabled=1 AND status='active'")
            self.on_manual_stop(now=now_ts)
        try:
            await self._clear_overrides_for_ended(ended_rows)
            error = await self._restore_operations_if_needed(ended_rows, now=now_ts)
            with self.store.db:
                for row in ended_rows:
                    self.store.db.execute(
                        "UPDATE live_schedules SET paused_operations=0, last_error=COALESCE(?, last_error) WHERE id=?",
                        (error, row["id"]),
                    )
            return error
        finally:
            self._wake.set()

    async def _deactivate_live_if_no_active(
        self,
        ended_rows: list[dict],
        *,
        now: float,
        immediate: bool = False,
    ) -> str | None:
        remaining = self.store.one(
            "SELECT id, paused_operations FROM live_schedules WHERE enabled=1 AND status='active' "
            "ORDER BY paused_operations DESC, end_at DESC LIMIT 1"
        )
        if remaining is not None:
            # Only the last overlapping window may restore a pause. Move the original
            # snapshot, including its authorization checks, when its owner ends first.
            owner = next((row for row in ended_rows if row.get("paused_operations")), None)
            if owner and not remaining["paused_operations"]:
                with self.store.db:
                    self.store.db.execute(
                        "UPDATE live_schedules SET paused_operations=1, paused_ops_snapshot=? WHERE id=?",
                        (owner["paused_ops_snapshot"], remaining["id"]),
                    )
            return None

        if self.live.overtime_theater.active:
            self.live.overtime_theater.stop()
        if self.live.state != "stopped":
            if immediate:
                self._stopping_from_schedule = True
                try:
                    await self.live.control("stop")
                finally:
                    self._stopping_from_schedule = False
            else:
                self._wind_down_ended_rows.extend(ended_rows)
                if self.live.state != "winding_down":
                    await self.live.request_wind_down(
                        reason="定时直播已到结束时间", source="schedule"
                    )
                if (
                    not self.live.blocking_tasks()
                    and not getattr(self.live, "overlay", None)
                    and not getattr(self.live, "busy", False)
                ):
                    await self.live._complete_wind_down_immediately()
                    return None
                return None
        else:
            await self._clear_overrides_for_ended(ended_rows)
        return await self._restore_operations_if_needed(ended_rows, now=now)

    def preview_create(self, payload: dict | LiveScheduleCreate, *, now: float | None = None):
        """Validate and compute the exact window used by the creation path."""
        if not self.live_enabled():
            raise ValueError("直播功能未启用（features.live_enabled=false），请先开启直播功能后再创建直播计划")
        model = (
            payload
            if isinstance(payload, LiveScheduleCreate)
            else LiveScheduleCreate.model_validate(payload)
        )
        now = time.time() if now is None else float(now)
        tz = model.timezone or self._default_timezone()
        start_at: float | None = None
        end_at: float | None = None
        duration_minutes = model.duration_minutes
        start_time = model.start_time
        end_time = model.end_time
        last_run_key = ""
        activate_now = False

        if model.kind == "duration":
            start_at = now
            end_at = now + int(model.duration_minutes or 0) * 60
            activate_now = True
            base_duration = model.base_duration_minutes or int(model.duration_minutes or 60)
        elif model.kind == "once_window":
            start_at = (
                float(model.start_at)
                if model.start_at is not None
                else parse_local_datetime(model.start_local or "", tz)
            )
            if model.end_at is not None:
                end_at = float(model.end_at)
            elif model.end_local:
                end_at = parse_local_datetime(model.end_local, tz)
            else:
                end_at = start_at + int(model.duration_minutes or 0) * 60
            if end_at <= start_at:
                raise ValueError("结束时间必须晚于开始时间")
            span_seconds = end_at - start_at
            if span_seconds < 60 or span_seconds > 1440 * 60:
                raise ValueError("单次直播时间段长度须在 1 分钟至 24 小时之间")
            if end_at <= now:
                raise ValueError("直播时间段结束时间已过，请选择未来的时间段")
            duration_minutes = max(1, round(span_seconds / 60))
            base_duration = model.base_duration_minutes or duration_minutes
            activate_now = start_at <= now < end_at
        else:
            active_key, act_s, act_e, _, _ = daily_window_bounds(
                now, start_time or "", end_time or "", tz, model.weekdays
            )
            if active_key and act_s is not None and act_e is not None:
                activate_now = True
                start_at, end_at = act_s, act_e
                last_run_key = active_key
                base_duration = model.base_duration_minutes or max(1, round((act_e - act_s) / 60))
            else:
                _, _, _, nxt_s, nxt_e = daily_window_bounds(
                    now, start_time or "", end_time or "", tz, model.weekdays
                )
                span_min = round((nxt_e - nxt_s) / 60) if (nxt_s and nxt_e) else 60
                base_duration = model.base_duration_minutes or max(1, span_min)

        return model, tz, now, LiveScheduleWindow(start_at, end_at, duration_minutes, base_duration, activate_now, last_run_key)

    async def create(self, payload: dict | LiveScheduleCreate, *, now: float | None = None) -> dict:
        """Validate, persist, and immediately activate if the live schedule covers `now`."""
        model, tz, now, window = self.preview_create(payload, now=now)
        schedule_id = f"lsc-{uuid4().hex[:12]}"
        start_at, end_at, duration_minutes = window.start, window.end, window.duration
        base_duration, activate_now, last_run_key = window.base_duration, window.active, window.key
        start_time, end_time = model.start_time, model.end_time
        paused_ops = False
        snapshot: dict = {}
        validated_override = model.session_override or {}
        if activate_now and start_at is not None and end_at is not None:
            paused_ops, snapshot = await self._activate_live_window(
                win_start=start_at,
                win_end=end_at,
                base_duration_minutes=base_duration,
                max_overtime_minutes=model.max_overtime_minutes,
                extension_step_minutes=model.extension_step_minutes,
                auto_pause_operations=model.auto_pause_operations,
                now=now,
                schedule_id=schedule_id,
                session_override=validated_override,
            )

        status = "active" if activate_now else "scheduled"
        with self.store.db:
            self.store.db.execute(
                """
                INSERT INTO live_schedules(
                    id, kind, label, status, enabled, start_at, end_at, duration_minutes,
                    start_time, end_time, weekdays, timezone, base_duration_minutes,
                    max_overtime_minutes, extension_step_minutes, auto_pause_operations,
                    paused_operations, paused_ops_snapshot, last_run_key, last_error,
                    session_override, created_at, updated_at
                ) VALUES(?,?,?,?,1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?,?,?)
                """,
                (
                    schedule_id,
                    model.kind,
                    model.label,
                    status,
                    start_at,
                    end_at,
                    duration_minutes,
                    start_time,
                    end_time,
                    dump(model.weekdays),
                    tz,
                    base_duration,
                    model.max_overtime_minutes,
                    model.extension_step_minutes,
                    int(model.auto_pause_operations),
                    int(paused_ops),
                    dump(snapshot),
                    last_run_key,
                    dump(validated_override),
                    now,
                    now,
                ),
            )
        self._wake.set()
        row = self.store.one("SELECT * FROM live_schedules WHERE id=?", (schedule_id,))
        return self._serialize(row, now=now)

    async def update(
        self,
        schedule_id: str,
        payload: dict | LiveScheduleUpdate,
        *,
        now: float | None = None,
    ) -> dict:
        """Update label/overtime config, pause/resume, or cancel a live schedule."""
        row = self.store.one("SELECT * FROM live_schedules WHERE id=?", (schedule_id,))
        if row is None:
            raise ValueError("找不到指定的定时直播计划")
        model = (
            payload
            if isinstance(payload, LiveScheduleUpdate)
            else LiveScheduleUpdate.model_validate(payload)
        )
        now = time.time() if now is None else float(now)
        was_active = row["status"] == "active"

        next_label = row["label"] if model.label is None else " ".join(model.label.split())
        next_enabled = bool(row["enabled"])
        next_status = row["status"]
        next_error = row["last_error"]
        next_start = row["start_at"]
        next_end = row["end_at"]
        next_auto_pause = (
            bool(row["auto_pause_operations"])
            if model.auto_pause_operations is None
            else bool(model.auto_pause_operations)
        )
        next_max_ot = (
            int(row["max_overtime_minutes"])
            if model.max_overtime_minutes is None
            else int(model.max_overtime_minutes)
        )
        next_step = (
            int(row["extension_step_minutes"])
            if model.extension_step_minutes is None
            else int(model.extension_step_minutes)
        )
        next_override = (
            self._parse_override(row.get("session_override"))
            if model.session_override is None
            else model.session_override
        )

        if model.action == "cancel" or model.enabled is False:
            if row["kind"] == "daily_window" and model.action != "cancel":
                next_enabled = False
                next_status = "paused"
            else:
                next_enabled = False
                next_status = "cancelled"
            if row["kind"] == "daily_window":
                next_start = None
                next_end = None
            next_error = None
        elif model.enabled is True:
            if not self.live_enabled():
                raise ValueError("直播功能未启用（features.live_enabled=false），无法启用直播计划")
            if row["kind"] != "daily_window":
                if row["end_at"] is None or float(row["end_at"]) <= now:
                    raise ValueError("该一次性直播计划已结束或已过期，请新建计划")
            next_enabled = True
            next_status = "active" if was_active else "scheduled"
            next_error = None

        with self.store.db:
            self.store.db.execute(
                "UPDATE live_schedules SET label=?, enabled=?, status=?, start_at=?, end_at=?, "
                "auto_pause_operations=?, max_overtime_minutes=?, extension_step_minutes=?, "
                "session_override=?, last_error=?, updated_at=? WHERE id=?",
                (
                    next_label,
                    int(next_enabled),
                    next_status,
                    next_start,
                    next_end,
                    int(next_auto_pause),
                    next_max_ot,
                    next_step,
                    dump(next_override),
                    next_error,
                    now,
                    schedule_id,
                ),
            )
        if was_active and next_status != "active":
            await self._deactivate_live_if_no_active([row], now=now, immediate=True)
            await self._clear_overrides_for_ended([row])
            with self.store.db:
                self.store.db.execute("UPDATE live_schedules SET paused_operations=0 WHERE id=?", (schedule_id,))
        elif was_active and model.session_override is not None:
            if next_override:
                await self._apply_schedule_override(schedule_id, next_override)
            else:
                await self._clear_overrides_for_ended([row])
        if next_enabled and not was_active:
            await self.tick(now=now)
        self._wake.set()
        updated = self.store.one("SELECT * FROM live_schedules WHERE id=?", (schedule_id,))
        return self._serialize(updated, now=now)

    async def delete(self, schedule_id: str, *, now: float | None = None) -> dict:
        """Delete a live schedule and stop live / restore operations if it was active."""
        now = time.time() if now is None else float(now)
        row = self.store.one("SELECT * FROM live_schedules WHERE id=?", (schedule_id,))
        if row is None:
            raise ValueError("找不到指定的定时直播计划")
        was_active = row["status"] == "active"
        serialized = self._serialize(row, now=now)
        with self.store.db:
            self.store.db.execute("DELETE FROM live_schedules WHERE id=?", (schedule_id,))
        if was_active:
            await self._deactivate_live_if_no_active([row], now=now, immediate=True)
            await self._clear_overrides_for_ended([row])
        self._wake.set()
        return serialized

    def on_manual_stop(self, *, now: float | None = None) -> None:
        """Reconcile active schedules when the host manually stops the live session."""
        if self._stopping_from_schedule or self._closed:
            return
        now = time.time() if now is None else float(now)
        rows = self.store.all("SELECT * FROM live_schedules WHERE enabled=1 AND status='active'")
        if not rows:
            return
        reason = "已由人工停止提前结束"
        with self.store.db:
            for row in rows:
                if row["kind"] == "daily_window":
                    self.store.db.execute(
                        "UPDATE live_schedules SET status='scheduled', start_at=NULL, end_at=NULL, "
                        "last_error=?, updated_at=? WHERE id=?",
                        (reason, now, row["id"]),
                    )
                else:
                    self.store.db.execute(
                        "UPDATE live_schedules SET status='cancelled', enabled=0, "
                        "last_error=?, updated_at=? WHERE id=?",
                        (reason, now, row["id"]),
                    )
        self._wake.set()

    async def tick(self, *, now: float | None = None) -> dict:
        """Advance due/expired live schedules and sync OvertimeTheater extensions."""
        now = time.time() if now is None else float(now)
        expired_ids: list[str] = []
        ended_rows: list[dict] = []
        due_rows: list[tuple[dict, str, float, float]] = []

        async with self._tick_lock:
            ot = self.live.overtime_theater
            ot_cue = ot.tick(now=now) if ot.active else None
            ot_end = float(ot.scheduled_end_at) if ot.scheduled_end_at is not None else None

            rows = self.store.all("SELECT * FROM live_schedules WHERE enabled=1 ORDER BY created_at ASC")
            with self.store.db:
                for row in rows:
                    if row["kind"] in {"duration", "once_window"}:
                        start_at = float(row["start_at"] or 0.0)
                        end_at = float(row["end_at"] or 0.0)
                        if row["status"] == "active" and ot_end is not None and ot_end > end_at:
                            end_at = ot_end
                            self.store.db.execute(
                                "UPDATE live_schedules SET end_at=?, updated_at=? WHERE id=?",
                                (end_at, now, row["id"]),
                            )
                            row = dict(row, end_at=end_at)
                        if end_at <= now:
                            self.store.db.execute(
                                "UPDATE live_schedules SET status='completed', enabled=0, "
                                "last_error=NULL, updated_at=? WHERE id=?",
                                (now, row["id"]),
                            )
                            if row["status"] == "active":
                                expired_ids.append(row["id"])
                                ended_rows.append(row)
                            continue
                        if start_at <= now < end_at:
                            due_rows.append((row, "", start_at, end_at))
                    elif row["kind"] == "daily_window" and row["start_time"] and row["end_time"]:
                        weekdays = json.loads(row["weekdays"] or "[]")
                        if row["status"] == "active":
                            row_end = float(row["end_at"] or 0.0)
                            if ot_end is not None and ot_end > row_end:
                                row_end = ot_end
                                self.store.db.execute(
                                    "UPDATE live_schedules SET end_at=?, updated_at=? WHERE id=?",
                                    (row_end, now, row["id"]),
                                )
                                row = dict(row, end_at=row_end)
                            if row["end_at"] is not None and row_end <= now:
                                self.store.db.execute(
                                    "UPDATE live_schedules SET status='scheduled', start_at=NULL, end_at=NULL, "
                                    "last_error=NULL, updated_at=? WHERE id=?",
                                    (now, row["id"]),
                                )
                                expired_ids.append(row["id"])
                                ended_rows.append(row)
                                row = dict(row, status="scheduled", start_at=None, end_at=None)
                        active_key, act_s, act_e, _, _ = daily_window_bounds(
                            now, row["start_time"], row["end_time"], row["timezone"], weekdays
                        )
                        if row["status"] == "active":
                            due_rows.append(
                                (row, row.get("last_run_key") or active_key or "", float(row["start_at"]), float(row["end_at"]))
                            )
                        elif active_key and act_s is not None and act_e is not None and row["last_run_key"] != active_key:
                            due_rows.append((row, active_key, act_s, act_e))

            if expired_ids:
                restore_error = await self._deactivate_live_if_no_active(ended_rows, now=now, immediate=False)
                if self.live.state != "winding_down":
                    await self._clear_overrides_for_ended(ended_rows)
                    with self.store.db:
                        for row in ended_rows:
                            self.store.db.execute(
                                "UPDATE live_schedules SET paused_operations=0, last_error=COALESCE(?, last_error) WHERE id=?",
                                (restore_error, row["id"]),
                            )

            for row, run_key, win_start, win_end in due_rows:
                need_start = row["status"] != "active" or self.live.state != "live"
                if not need_start or self.live.state in {"paused", "winding_down"}:
                    continue
                if row.get("last_error") and now < float(row["updated_at"]) + 15.0:
                    continue
                if not self.live_enabled():
                    with self.store.db:
                        self.store.db.execute(
                            "UPDATE live_schedules SET last_error=?, updated_at=? WHERE id=?",
                            ("直播功能未启用（features.live_enabled=false）", now, row["id"]),
                        )
                    continue
                try:
                    paused_ops, snapshot = await self._activate_live_window(
                        win_start=win_start,
                        win_end=win_end,
                        base_duration_minutes=int(row.get("base_duration_minutes") or 60),
                        max_overtime_minutes=int(row.get("max_overtime_minutes") or 120),
                        extension_step_minutes=int(row.get("extension_step_minutes") or 15),
                        auto_pause_operations=bool(row.get("auto_pause_operations", 1)),
                        now=now,
                        schedule_id=row["id"],
                        session_override=self._parse_override(row.get("session_override")),
                    )
                except Exception as error:
                    with self.store.db:
                        self.store.db.execute(
                            "UPDATE live_schedules SET last_error=?, updated_at=? WHERE id=?",
                            (public_error(error), now, row["id"]),
                        )
                else:
                    already_paused = bool(row.get("paused_operations"))
                    eff_paused = already_paused or paused_ops
                    eff_snapshot = row.get("paused_ops_snapshot") if already_paused else dump(snapshot)
                    with self.store.db:
                        self.store.db.execute(
                            "UPDATE live_schedules SET status='active', start_at=?, end_at=?, "
                            "last_run_key=?, paused_operations=?, paused_ops_snapshot=?, "
                            "last_error=NULL, updated_at=? WHERE id=?",
                            (
                                win_start,
                                win_end,
                                run_key or row["last_run_key"],
                                int(eff_paused),
                                eff_snapshot,
                                now,
                                row["id"],
                            ),
                        )
                    self._wake.set()

        return {
            "expired": expired_ids,
            "active_schedule": self.active(now=now),
            "overtime_cue": ot_cue,
        }
