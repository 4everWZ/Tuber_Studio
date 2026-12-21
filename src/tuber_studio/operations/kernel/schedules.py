"""Durable timed and time-window autonomous operation schedules."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from uuid import uuid4

from ...core.control_plane import merge_effective_dict
from ...core.store import dump
from ...core.time import WEEKDAY_LABELS, daily_window_bounds, format_local_datetime
from ...infra.inference.providers import public_error
from .closeouts import OperationCloseouts
from .overrides import restore_operation_override
from .schedule_rules import (
    OperationScheduleCreate,
    OperationScheduleUpdate,
    merge_rule,
    resolve_window,
)
from .schedule_rules import (
    OperationScheduleOptions as OperationScheduleOptions,
)


class OperationSchedules:
    """Persistent scheduler managing timed runs and recurring time windows for OperationsService."""

    def __init__(self, service):
        self.service = service
        self.store = service.store
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._tick_lock = asyncio.Lock()
        self._stopping_from_schedule = False
        self._window_open = None
        self.register_review = None
        self.review_ready = None
        self._review_admitted = False
        self.store.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS operation_schedules(
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                label TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                scope_discovery INTEGER NOT NULL DEFAULT 1,
                scope_inbox INTEGER NOT NULL DEFAULT 1,
                start_at REAL,
                end_at REAL,
                duration_minutes INTEGER,
                start_time TEXT,
                end_time TEXT,
                weekdays TEXT NOT NULL DEFAULT '[]',
                timezone TEXT NOT NULL DEFAULT 'Asia/Taipei',
                account_id TEXT NOT NULL DEFAULT '',
                character_id TEXT NOT NULL DEFAULT '',
                character_version INTEGER NOT NULL DEFAULT 0,
                last_run_key TEXT NOT NULL DEFAULT '',
                last_error TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS operation_schedules_status_idx
                ON operation_schedules(enabled, status, start_at, end_at);
            """
        )
        cols = {row[1] for row in self.store.db.execute("PRAGMA table_info(operation_schedules)")}
        if "closeout" not in cols:
            self.store.execute("ALTER TABLE operation_schedules ADD COLUMN closeout TEXT NOT NULL DEFAULT '{}'")
        if "session_override" not in cols:
            self.store.execute("ALTER TABLE operation_schedules ADD COLUMN session_override TEXT NOT NULL DEFAULT '{}'")
        if "stop_on_end" not in cols:
            self.store.execute("ALTER TABLE operation_schedules ADD COLUMN stop_on_end INTEGER NOT NULL DEFAULT 1")
        self.closeouts = OperationCloseouts(service, daily_window_bounds)

    def _default_timezone(self) -> str:
        return str(self.service.policy().get("business_timezone") or "Asia/Taipei")

    def _scope_snapshot(self) -> tuple[str, str, int]:
        control = self.service.operations.policy()
        account_id = str(self.service.account or control.get("account_id") or "")
        character = self.service.runtime.character or {}
        return account_id, str(character.get("id") or ""), int(character.get("version") or 0)

    def start(self) -> None:
        """Start the background scheduler loop if not already running."""
        if (agenda := getattr(self.service.runtime, "agenda", None)) is not None:
            agenda.start(self)
            return
        if self._task is not None and not self._task.done():
            self._wake.set()
            return
        self._wake.clear()
        self._task = asyncio.create_task(self._loop())

    async def close(self) -> None:
        """Stop the background scheduler loop cleanly."""
        if (agenda := getattr(self.service.runtime, "agenda", None)) is not None:
            agenda.detach(self)
        self._wake.set()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self.closeouts.close()

    def _next_wake_seconds(self, *, now: float | None = None) -> float | None:
        now = time.time() if now is None else float(now)
        rows = self.store.all("SELECT * FROM operation_schedules WHERE enabled=1")
        nearest = self.closeouts.next_delay(now)
        transition = self.service.operations.autonomous_window_status(now=now)["next_transition_at"]
        if transition is not None:
            seconds = max(0.0, transition - now)
            nearest = seconds if nearest is None else min(nearest, seconds)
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
                if active_key and active_end is not None:
                    if row["status"] == "active" or row["last_run_key"] != active_key:
                        candidates.append(now if row["status"] != "active" else active_end)
                    elif next_start is not None:
                        candidates.append(next_start)
                elif next_start is not None:
                    candidates.append(next_start)
            for target in candidates:
                delay = max(0.0, target - now)
                if not delay and row.get("last_error") and row["status"] == "scheduled":
                    # Failed activation is still due. Retry at the normal scheduler
                    # heartbeat instead of spinning on the overdue start timestamp.
                    delay = max(0.0, float(row["updated_at"]) + 15.0 - now)
                if nearest is None or delay < nearest:
                    nearest = delay
        return nearest

    async def _loop(self) -> None:
        try:
            await self.tick()
        except asyncio.CancelledError:
            return
        except Exception:
            pass
        while not self.service.closed:
            try:
                self._wake.clear()
                delay = self._next_wake_seconds()
                wait_seconds = 15.0 if delay is None else min(delay, 15.0)
                if wait_seconds > 0 and not self._wake.is_set():
                    try:
                        await asyncio.wait_for(self._wake.wait(), timeout=wait_seconds)
                    except TimeoutError:
                        pass
                if self.service.closed:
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
        next_start_at = start_at if row["status"] == "scheduled" and start_at is not None else None
        next_end_at = end_at if end_at is not None and row["status"] in {"scheduled", "active"} else None

        if row["kind"] == "daily_window" and row.get("start_time") and row.get("end_time"):
            active_key, act_s, act_e, nxt_s, nxt_e = daily_window_bounds(
                now, row["start_time"], row["end_time"], tz, weekdays
            )
            if row["status"] == "active" and act_e is not None:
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
            f"限时自主运营 {row['duration_minutes']} 分钟"
            if row["kind"] == "duration" and row.get("duration_minutes")
            else (
                f"每日 {row['start_time']}–{row['end_time']}"
                if row["kind"] == "daily_window"
                else "定时时间段运营"
            )
        )
        end_behavior = "stop_all"
        if not row.get("stop_on_end", 1):
            base = self.service.base_policy() if hasattr(self.service, "base_policy") else self.service.policy()
            end_behavior = "inbox_only" if base.get("inbox_enabled") and not base.get("discovery_enabled") else "restore_base"
        return {
            "id": row["id"],
            "end_behavior": end_behavior,
            "kind": row["kind"],
            "label": row["label"] or default_label,
            "status": row["status"],
            "enabled": bool(row["enabled"]),
            "scope_discovery": bool(row["scope_discovery"]),
            "scope_inbox": bool(row["scope_inbox"]),
            "stop_on_end": bool(row.get("stop_on_end", 1)),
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
            "remaining_seconds": remaining,
            "last_error": row.get("last_error"),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
            "session_override": restore_operation_override(row.get("session_override")),
            "closeout": self.closeouts.config(row).model_dump(),
            "closeout_runs": self.closeouts.list(row["id"]),
        }

    def notify_admission_change(self) -> None:
        if hasattr(self.service, "sync_comment_transport"):
            self.service.sync_comment_transport()
        for attr in ("changed", "interactions_changed", "notification_schedule"):
            ev = getattr(self.service, attr, None)
            if ev is not None:
                ev.set()
        sends = getattr(self.service, "sends", None)
        if sends is not None and getattr(sends, "changed", None) is not None:
            sends.changed.set()
        for channel in ("messages", "dynamics"):
            service = getattr(self.service, channel, None)
            if service is not None and getattr(service, "changed", None) is not None:
                service.changed.set()

    def _build_schedule_patch(
        self,
        *,
        session_override: dict[str, Any] | None,
        scope_discovery: bool,
        scope_inbox: bool,
    ) -> dict[str, Any]:
        patch = dict(session_override or {})
        base = self.service.base_policy() if hasattr(self.service, "base_policy") else self.service.policy()
        pipe_ov = dict(patch.get("pipelines") or {}) if isinstance(patch.get("pipelines"), dict) else {}
        if bool(base.get("discovery_enabled")) != bool(scope_discovery) or "discovery_enabled" in pipe_ov:
            pipe_ov.setdefault("discovery_enabled", bool(scope_discovery))
        if bool(base.get("inbox_enabled")) != bool(scope_inbox) or "inbox_enabled" in pipe_ov:
            pipe_ov.setdefault("inbox_enabled", bool(scope_inbox))
        if pipe_ov:
            patch["pipelines"] = pipe_ov
        return patch

    def _apply_schedule_override(
        self,
        schedule_id: str,
        session_override: dict[str, Any] | None,
        *,
        scope_discovery: bool,
        scope_inbox: bool,
    ) -> None:
        layer = getattr(self.service, "overrides", None)
        if layer is None:
            return
        patch = self._build_schedule_patch(
            session_override=session_override,
            scope_discovery=scope_discovery,
            scope_inbox=scope_inbox,
        )
        if patch:
            layer.apply_session_patch(patch, scope="schedule", schedule_id=schedule_id, replace=True)
            self.notify_admission_change()
        elif (layer.active() or {}).get("schedule_id") == schedule_id:
            layer.clear()
            self.notify_admission_change()

    def _clear_overrides_for_ended(self, ended_rows: list[dict]) -> None:
        layer = getattr(self.service, "overrides", None)
        if layer is None:
            return
        active = layer.active()
        ended_ids = {row["id"] for row in ended_rows if row.get("id")}
        if active is None or active.get("schedule_id") not in ended_ids:
            return
        other = self.store.one(
            "SELECT id, scope_discovery, scope_inbox, session_override FROM operation_schedules "
            "WHERE enabled=1 AND status='active' ORDER BY COALESCE(end_at, 9999999999) ASC, updated_at DESC LIMIT 1"
        )
        if other:
            other_ov = restore_operation_override(other.get("session_override"))
            other_patch = self._build_schedule_patch(
                session_override=other_ov,
                scope_discovery=bool(other.get("scope_discovery", 1)),
                scope_inbox=bool(other.get("scope_inbox", 1)),
            )
            if other_patch:
                layer.apply_session_patch(
                    other_patch, scope="schedule", schedule_id=other["id"], replace=True
                )
                self.notify_admission_change()
                return
        layer.clear()
        self.notify_admission_change()

    def update_session_override(
        self, schedule_id: str, patch: dict[str, Any], *, replace: bool = False
    ) -> dict[str, Any]:
        """Update or merge validated session_override on an existing operation schedule."""
        row = self.store.one("SELECT * FROM operation_schedules WHERE id=?", (schedule_id,))
        if row is None:
            raise ValueError("找不到指定的定时运营计划")
        current = {} if replace else restore_operation_override(row.get("session_override"))
        candidate = merge_effective_dict(current, patch)
        rule = merge_rule(row, OperationScheduleUpdate(session_override=candidate), self.closeouts.config(row))
        validated = rule.session_override or {}
        now = time.time()
        next_disc, next_inbox = rule.scope_discovery, rule.scope_inbox
        with self.store.db:
            self.store.db.execute(
                "UPDATE operation_schedules SET session_override=?, scope_discovery=?, scope_inbox=?, updated_at=? WHERE id=?",
                (dump(validated), int(next_disc), int(next_inbox), now, schedule_id),
            )
        if row["status"] == "active":
            self._apply_schedule_override(
                schedule_id, validated, scope_discovery=next_disc, scope_inbox=next_inbox
            )
        updated = self.store.one("SELECT * FROM operation_schedules WHERE id=?", (schedule_id,))
        return self._serialize(updated, now=now)

    def list(self, *, now: float | None = None, include_finished: bool = True) -> list[dict]:
        """Return serialized operation schedules ordered active -> scheduled -> recent finished."""
        now = time.time() if now is None else float(now)
        active_rows = self.store.all(
            "SELECT * FROM operation_schedules WHERE status='active' ORDER BY end_at ASC, created_at ASC"
        )
        scheduled_rows = self.store.all(
            "SELECT * FROM operation_schedules WHERE status='scheduled' ORDER BY COALESCE(start_at, created_at) ASC"
        )
        paused_rows = self.store.all(
            "SELECT * FROM operation_schedules WHERE status='paused' ORDER BY updated_at DESC"
        )
        rows = [*active_rows, *scheduled_rows, *paused_rows]
        if include_finished:
            rows.extend(self.store.all(
                "SELECT * FROM operation_schedules WHERE status NOT IN ('active','scheduled','paused') "
                "ORDER BY updated_at DESC LIMIT 15"
            ))
        return [self._serialize(r, now=now) for r in rows]

    def revisions(self) -> dict[str, float]:
        """Guard pending chat confirmations against intervening UI edits and transitions."""
        return {
            row["id"]: row["updated_at"]
            for row in self.store.all(
                "SELECT id, updated_at FROM operation_schedules WHERE status IN ('active','paused','scheduled')"
            )
        }

    def active(self, *, now: float | None = None) -> dict | None:
        """Return the active timed/window schedule with nearest end timestamp, if any."""
        now = time.time() if now is None else float(now)
        row = self.store.one(
            "SELECT * FROM operation_schedules WHERE enabled=1 AND status='active' "
            "ORDER BY COALESCE(end_at, 9999999999) ASC, updated_at DESC LIMIT 1"
        )
        return self._serialize(row, now=now) if row else None

    async def _activate_service(
        self,
        *,
        scope_discovery: bool,
        scope_inbox: bool,
        schedule_id: str | None = None,
        session_override: dict[str, Any] | None = None,
    ) -> None:
        if self.service.operations.policy()["emergency"]:
            raise ValueError("紧急停止仍有效")
        if self.service.operations.draining:
            raise ValueError("当前动作正在收尾，请稍后再试")
        if self.service.operations.starting:
            raise ValueError("自主运营正在启动")
        layer = getattr(self.service, "overrides", None)
        prev_override = layer.active() if layer is not None else None
        if schedule_id is not None:
            self._apply_schedule_override(
                schedule_id,
                session_override,
                scope_discovery=scope_discovery,
                scope_inbox=scope_inbox,
            )
        if not self.service.operations.policy()["enabled"]:
            try:
                await self.service.set_enabled(True)
            except Exception:
                if layer is not None and schedule_id is not None:
                    if prev_override and prev_override.get("overrides"):
                        layer.apply_session_patch(
                            prev_override["overrides"],
                            scope=str(prev_override.get("scope") or "session"),
                            schedule_id=prev_override.get("schedule_id"),
                            replace=True,
                        )
                    else:
                        layer.clear()
                    self.notify_admission_change()
                raise

    def preview_create(self, payload: dict | OperationScheduleCreate, *, now: float | None = None):
        """The same model and window resolution used by workbench submission."""
        model = (
            payload
            if isinstance(payload, OperationScheduleCreate)
            else OperationScheduleCreate.model_validate(payload)
        )
        now = time.time() if now is None else float(now)
        tz = model.timezone or self._default_timezone()
        return model, tz, resolve_window(model, tz, now), now

    async def create(self, payload: dict | OperationScheduleCreate, *, now: float | None = None) -> dict:
        """Validate, persist, and immediately activate if the new schedule covers `now`."""
        model, tz, window, now = self.preview_create(payload, now=now)
        account_id, character_id, character_version = self._scope_snapshot()
        schedule_id = f"sch-{uuid4().hex[:12]}"

        start_at, end_at, duration_minutes = window.start, window.end, window.minutes
        start_time, end_time = model.start_time, model.end_time
        activate_now, last_run_key = window.active, window.key
        validated_override = model.session_override or {}
        if activate_now:
            await self._activate_service(
                scope_discovery=model.scope_discovery,
                scope_inbox=model.scope_inbox,
                schedule_id=schedule_id,
                session_override=validated_override,
            )
            account_id, character_id, character_version = self._scope_snapshot()

        status = "active" if activate_now else "scheduled"
        with self.store.db:
            self.store.db.execute(
                """
                INSERT INTO operation_schedules(
                    id, kind, label, status, enabled, scope_discovery, scope_inbox,
                    start_at, end_at, duration_minutes, start_time, end_time, weekdays,
                    timezone, account_id, character_id, character_version, last_run_key,
                    last_error, created_at, updated_at, closeout, session_override, stop_on_end
                ) VALUES(?,?,?,?,1,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?,?,?,?,?)
                """,
                (
                    schedule_id,
                    model.kind,
                    model.label,
                    status,
                    int(model.scope_discovery),
                    int(model.scope_inbox),
                    start_at,
                    end_at,
                    duration_minutes,
                    start_time,
                    end_time,
                    dump(model.weekdays),
                    tz,
                    account_id,
                    character_id,
                    character_version,
                    last_run_key,
                    now,
                    now,
                    model.closeout.model_dump_json(),
                    dump(validated_override),
                    int(model.stop_on_end),
                ),
            )
        self._wake.set()
        row = self.store.one("SELECT * FROM operation_schedules WHERE id=?", (schedule_id,))
        return self._serialize(row, now=now)

    async def _stop_service_if_no_active(self) -> None:
        remaining = self.store.one("SELECT 1 FROM operation_schedules WHERE enabled=1 AND status='active' LIMIT 1")
        if remaining is None and (
            self.service.operations.policy()["enabled"] or self.service.operations.starting
        ):
            self._stopping_from_schedule = True
            try:
                await self.service.stop(emergency=False)
            finally:
                self._stopping_from_schedule = False

    def preview_update(
        self, schedule_id: str, payload: dict | OperationScheduleUpdate, *, now: float | None = None,
    ):
        """Check a complete proposed rule before either confirmation or persistence."""
        row = self.store.one("SELECT * FROM operation_schedules WHERE id=?", (schedule_id,))
        if row is None:
            raise ValueError("找不到指定的定时运营计划")
        changes = OperationScheduleUpdate.model_validate(payload)
        rule = merge_rule(row, changes, self.closeouts.config(row))
        cancelling = changes.action == "cancel" or changes.enabled is False
        if changes.enabled is True and changes.action == "cancel":
            raise ValueError("不能同时启用与取消同一排班")
        enabled = not cancelling and (changes.enabled is True or bool(row["enabled"]))
        window = resolve_window(
            rule, rule.timezone or self._default_timezone(), time.time() if now is None else now,
            anchor=row["start_at"], require_future=enabled,
        )
        return row, rule, window, enabled, cancelling

    async def update(
        self,
        schedule_id: str,
        payload: dict | OperationScheduleUpdate,
        *,
        now: float | None = None,
    ) -> dict:
        """Edit the rule in place and release a moved or disabled active occurrence."""
        now = time.time() if now is None else float(now)
        changes = OperationScheduleUpdate.model_validate(payload)
        row, rule, window, enabled, cancelling = self.preview_update(schedule_id, changes, now=now)
        was_active = row["status"] == "active"
        daily = rule.kind == "daily_window"
        status = row["status"]
        run_key = row["last_run_key"]
        if cancelling:
            status = "paused" if daily and not changes.action else "cancelled"
        elif enabled:
            status = "active" if was_active and window.active else "scheduled"
            if daily and status == "active":
                run_key = window.key
            elif daily and row["status"] == "paused" and changes.enabled:
                run_key = ""
        # Keep the last occurrence key after a manual stop. Editing the rule
        # must not quietly undo that stop in the same occurrence.
        start, end = window.start, window.end
        if daily and status != "active":
            start = end = None
        with self.store.db:
            self.store.db.execute(
                "UPDATE operation_schedules SET label=?, enabled=?, status=?, scope_discovery=?, scope_inbox=?, "
                "start_at=?, end_at=?, duration_minutes=?, start_time=?, end_time=?, weekdays=?, timezone=?, "
                "last_run_key=?, last_error=NULL, updated_at=?, closeout=?, session_override=?, stop_on_end=? WHERE id=?",
                (
                    rule.label, int(enabled), status, int(rule.scope_discovery), int(rule.scope_inbox),
                    start, end, window.minutes, rule.start_time, rule.end_time, dump(rule.weekdays),
                    rule.timezone, run_key, now, rule.closeout.model_dump_json(),
                    dump(rule.session_override or {}), int(rule.stop_on_end), schedule_id,
                ),
            )
            if cancelling:
                self.closeouts.cancel(schedule_id)
        if was_active and status != "active":
            self._clear_overrides_for_ended([row])
            if rule.stop_on_end:
                await self._stop_service_if_no_active()
        elif was_active:
            self._apply_schedule_override(
                schedule_id, rule.session_override, scope_discovery=rule.scope_discovery, scope_inbox=rule.scope_inbox,
            )
        if enabled and not was_active:
            await self.tick(now=now)
        self._wake.set()
        updated = self.store.one("SELECT * FROM operation_schedules WHERE id=?", (schedule_id,))
        return self._serialize(updated, now=now)

    async def delete(self, schedule_id: str, *, now: float | None = None) -> dict:
        """Delete a schedule and stop autonomous operations if it was the last active schedule."""
        now = time.time() if now is None else float(now)
        row = self.store.one("SELECT * FROM operation_schedules WHERE id=?", (schedule_id,))
        if row is None:
            raise ValueError("找不到指定的定时运营计划")
        was_active = row["status"] == "active"
        serialized = self._serialize(row, now=now)
        with self.store.db:
            self.closeouts.cancel(schedule_id)
            self.store.db.execute("DELETE FROM operation_schedules WHERE id=?", (schedule_id,))
        if was_active:
            self._clear_overrides_for_ended([row])
            if bool(row.get("stop_on_end", 1)):
                await self._stop_service_if_no_active()
        self._wake.set()
        return serialized

    def on_manual_stop(self, *, emergency: bool = False, now: float | None = None) -> None:
        """Reconcile active schedules when the operator stops or emergency-halts automation manually."""
        if self._stopping_from_schedule or self.service.closed:
            return
        now = time.time() if now is None else float(now)
        rows = self.store.all("SELECT * FROM operation_schedules WHERE enabled=1 AND status='active'")
        if not rows:
            return
        reason = "紧急停止已中断" if emergency else "已由人工停止提前结束"
        with self.store.db:
            for row in rows:
                if row["kind"] == "daily_window":
                    self.store.db.execute(
                        "UPDATE operation_schedules SET status='scheduled', start_at=NULL, end_at=NULL, "
                        "last_error=?, updated_at=? WHERE id=?",
                        (reason, now, row["id"]),
                    )
                else:
                    self.store.db.execute(
                        "UPDATE operation_schedules SET status='cancelled', enabled=0, last_error=?, updated_at=? WHERE id=?",
                        (reason, now, row["id"]),
                    )
        self._wake.set()

    def private_review_material(self, row):
        from .closeout_material import public_period_brief

        summary = public_period_brief(self.store, {
            "character_id": row["character_id"], "character_version": row["version"],
            "account_id": row["account_id"], "period_timezone": row["zone"],
            "period_start_at": row["started_at"], "period_end_at": row["ended_at"],
        })
        moments = [
            {k: item[k] for k in ("kind", "title", "read_state", "status") if item.get(k)}
            for item in summary["editorial_items"]
            if row["started_at"] <= float(item.get("occurred_at") or 0) <= row["ended_at"]
        ][:6]
        pending = self.store.one(
            "SELECT COUNT(*) n FROM dm_actionable_drafts WHERE account_id=? AND character_id=? "
            "AND source_kind='message' AND status IN ('pending_review','queued','publishing','publish_uncertain')",
            (row["account_id"], row["character_id"]),
        )
        return {"moments": moments, "counts": summary["current_run"], "pending_replies": pending["n"]}

    async def tick(self, *, now: float | None = None) -> dict:
        """Advance expired and due schedules against wall-clock `now`."""
        now = time.time() if now is None else float(now)
        window_open = self.service.operations.autonomous_window_open(now=now)
        if self._window_open != window_open:
            self._window_open = window_open
            self.notify_admission_change()
        expired_ids: list[str] = []
        ended_rows: list[dict] = []
        due_rows: list[tuple[dict, str, float, float]] = []

        async with self._tick_lock:
            rows = self.store.all("SELECT * FROM operation_schedules WHERE enabled=1 ORDER BY created_at ASC")
            with self.store.db:
                for row in rows:
                    if row["kind"] in {"duration", "once_window"}:
                        start_at = float(row["start_at"] or 0.0)
                        end_at = float(row["end_at"] or 0.0)
                        if end_at <= now:
                            self.store.db.execute(
                                "UPDATE operation_schedules SET status='completed', enabled=0, "
                                "last_error=NULL, updated_at=? WHERE id=?",
                                (now, row["id"]),
                            )
                            if row["status"] == "active":
                                self.closeouts.enqueue(row, start_at, end_at)
                                expired_ids.append(row["id"])
                                ended_rows.append(row)
                            continue
                        if start_at <= now < end_at:
                            due_rows.append((row, "", start_at, end_at))
                    elif row["kind"] == "daily_window" and row["start_time"] and row["end_time"]:
                        weekdays = json.loads(row["weekdays"] or "[]")
                        if row["status"] == "active" and row["end_at"] is not None and float(row["end_at"]) <= now:
                            self.closeouts.enqueue(row, float(row["start_at"]), float(row["end_at"]))
                            self.store.db.execute(
                                "UPDATE operation_schedules SET status='scheduled', start_at=NULL, end_at=NULL, "
                                "last_error=NULL, updated_at=? WHERE id=?",
                                (now, row["id"]),
                            )
                            expired_ids.append(row["id"])
                            ended_rows.append(row)
                            row = dict(row, status="scheduled", start_at=None, end_at=None)
                        active_key, act_s, act_e, _, _ = daily_window_bounds(
                            now, row["start_time"], row["end_time"], row["timezone"], weekdays
                        )
                        if (
                            active_key
                            and act_s is not None
                            and act_e is not None
                            and (row["status"] == "active" or row["last_run_key"] != active_key)
                        ):
                            due_rows.append((row, active_key, act_s, act_e))

                if self.register_review:
                    for period in ended_rows:
                        self.register_review(period)

            if expired_ids:
                self._clear_overrides_for_ended(ended_rows)
                if any(bool(r.get("stop_on_end", 1)) for r in ended_rows):
                    await self._stop_service_if_no_active()

            for row, run_key, win_start, win_end in due_rows:
                need_start = row["status"] != "active" or not self.service.operations.policy()["enabled"]
                if not need_start:
                    continue
                if self.service.operations.policy()["emergency"]:
                    with self.store.db:
                        self.store.db.execute(
                            "UPDATE operation_schedules SET last_error=?, updated_at=? WHERE id=?",
                            ("紧急停止仍有效，未自动启动", now, row["id"]),
                        )
                    continue
                try:
                    await self._activate_service(
                        scope_discovery=bool(row["scope_discovery"]),
                        scope_inbox=bool(row["scope_inbox"]),
                        schedule_id=row["id"],
                        session_override=restore_operation_override(row.get("session_override")),
                    )
                except Exception as error:
                    with self.store.db:
                        self.store.db.execute(
                            "UPDATE operation_schedules SET last_error=?, updated_at=? WHERE id=?",
                            (public_error(error), now, row["id"]),
                        )
                else:
                    account_id, character_id, character_version = self._scope_snapshot()
                    with self.store.db:
                        self.store.db.execute(
                            "UPDATE operation_schedules SET status='active', start_at=?, end_at=?, "
                            "last_run_key=?, last_error=NULL, updated_at=?, account_id=?, character_id=?, "
                            "character_version=? WHERE id=?",
                            (win_start, win_end, run_key or row["last_run_key"], now, account_id,
                             character_id, character_version, row["id"]),
                        )
                    self._wake.set()

        # A completed period may register work while autonomous operations are
        # stopped. Wake only for new reviews or when admission reopens.
        operations = self.service.operations
        window_open = getattr(operations, "autonomous_window_open", None)
        admitted = operations.accepting_work and not operations.policy()["emergency"] and (
            window_open is None or window_open(now=now)
        )
        if admitted and (expired_ids or not self._review_admitted) and self.review_ready:
            self.review_ready()
        self._review_admitted = admitted
        self.closeouts.kick(now)
        return {
            "expired": expired_ids,
            "active_schedule": self.active(now=now),
        }
