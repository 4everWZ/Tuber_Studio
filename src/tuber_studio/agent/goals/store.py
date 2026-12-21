"""SQLite persistence and safe activity projections for Always-On Background Goals."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext
from typing import Any
from uuid import uuid4

from ...core.store import dump
from .models import (
    AlwaysOnGoal,
    GoalCheckpoint,
    GoalCreate,
    GoalDomain,
    GoalPatch,
    GoalScope,
    GoalStatus,
    GoalStepRecord,
    GoalTrigger,
)

_SENSITIVE_ERROR_RE = re.compile(
    r"(?:Traceback \(most recent call last\)|File \"[^\"]+\"|line \d+|"
    r"SESSDATA=[^;\s]+|bili_jct=[^;\s]+|sk-[A-Za-z0-9_-]{8,}|Bearer\s+[^\s]+)",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_OPEN_GOAL_STATUSES: tuple[GoalStatus, ...] = ("active", "waiting_approval", "paused")


def sanitize_goal_text(text: str | None, *, max_len: int = 160) -> str | None:
    """Strip tracebacks, credentials, and raw URLs before surfacing goal text."""
    raw = str(text or "").strip()
    if not raw:
        return None
    if _SENSITIVE_ERROR_RE.search(raw):
        safe_lines = [line.strip() for line in raw.splitlines() if line.strip() and not _SENSITIVE_ERROR_RE.search(line)]
        raw = " ".join(safe_lines) or "执行遇到异常，请查看任务详情"
    raw = _URL_RE.sub("[link]", raw)
    cleaned = " ".join(raw.split())
    return cleaned[:max_len] if cleaned else None


def _loads_dict(raw: str | None, default: dict[str, Any] | None = None) -> dict[str, Any]:
    if not raw:
        return dict(default or {})
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return dict(default or {})
    return parsed if isinstance(parsed, dict) else dict(default or {})


def _loads_optional_dict(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


class AlwaysOnGoalStore:
    """Transactional SQLite store for `always_on_goals` and `always_on_goal_steps`."""

    def __init__(self, store: Any) -> None:
        self.store = store
        self._db: sqlite3.Connection = store.db if hasattr(store, "db") else store
        self._lock = getattr(store, "_lock", None)
        self._install_storage()

    @contextmanager
    def _tx(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        lock_ctx = self._lock if self._lock is not None else nullcontext()
        with lock_ctx, self._db:
            if immediate:
                self._db.execute("BEGIN IMMEDIATE")
            yield self._db

    def _query_one(self, sql: str, args: Sequence[Any] = ()) -> dict[str, Any] | None:
        lock_ctx = self._lock if self._lock is not None else nullcontext()
        with lock_ctx:
            row = self._db.execute(sql, tuple(args)).fetchone()
            return dict(row) if row is not None else None

    def _query_all(self, sql: str, args: Sequence[Any] = ()) -> list[dict[str, Any]]:
        lock_ctx = self._lock if self._lock is not None else nullcontext()
        with lock_ctx:
            rows = self._db.execute(sql, tuple(args)).fetchall()
            return [dict(row) for row in rows]

    def _install_storage(self) -> None:
        with self._tx():
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS always_on_goals(
                    id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL DEFAULT '',
                    character_id TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT 'owner',
                    domain TEXT NOT NULL DEFAULT 'general',
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    trigger_kind TEXT NOT NULL DEFAULT 'manual',
                    trigger_config TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'active',
                    priority INTEGER NOT NULL DEFAULT 50,
                    risk_tier TEXT NOT NULL DEFAULT 'T0',
                    requires_approval INTEGER NOT NULL DEFAULT 0,
                    max_retries INTEGER NOT NULL DEFAULT 3,
                    backoff_base_seconds REAL NOT NULL DEFAULT 30.0,
                    backoff_max_seconds REAL NOT NULL DEFAULT 3600.0,
                    next_run_at REAL,
                    last_run_at REAL,
                    last_error TEXT,
                    checkpoint_json TEXT NOT NULL DEFAULT '{}',
                    approval_payload TEXT,
                    pending_task_control TEXT,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    dedup_key TEXT,
                    created_at REAL NOT NULL DEFAULT 0.0,
                    updated_at REAL NOT NULL DEFAULT 0.0
                );
                CREATE INDEX IF NOT EXISTS idx_always_on_goals_scope_status_due
                    ON always_on_goals(account_id, character_id, status, next_run_at);
                CREATE INDEX IF NOT EXISTS idx_always_on_goals_dedup
                    ON always_on_goals(account_id, character_id, dedup_key)
                    WHERE dedup_key IS NOT NULL;
                CREATE TABLE IF NOT EXISTS always_on_goal_steps(
                    id TEXT PRIMARY KEY,
                    goal_id TEXT NOT NULL REFERENCES always_on_goals(id) ON DELETE CASCADE,
                    step_index INTEGER NOT NULL DEFAULT 0,
                    action TEXT NOT NULL DEFAULT 'execute',
                    status TEXT NOT NULL,
                    risk_tier TEXT NOT NULL DEFAULT 'T0',
                    input_json TEXT NOT NULL DEFAULT '{}',
                    output_json TEXT NOT NULL DEFAULT '{}',
                    approval_payload TEXT,
                    approval_receipt TEXT,
                    error TEXT,
                    created_at REAL NOT NULL DEFAULT 0.0,
                    updated_at REAL NOT NULL DEFAULT 0.0
                );
                CREATE INDEX IF NOT EXISTS idx_always_on_goal_steps_goal
                    ON always_on_goal_steps(goal_id, step_index, created_at);
                """
            )
            columns = {column[1] for column in self._db.execute("PRAGMA table_info(always_on_goals)")}
            if "pending_task_control" not in columns:
                self._db.execute("ALTER TABLE always_on_goals ADD COLUMN pending_task_control TEXT")

    @staticmethod
    def _decode_goal(row: dict[str, Any]) -> AlwaysOnGoal:
        checkpoint_raw = _loads_dict(row.get("checkpoint_json"))
        return AlwaysOnGoal(
            id=str(row["id"]),
            account_id=str(row.get("account_id") or ""),
            character_id=str(row.get("character_id") or ""),
            scope=str(row.get("scope") or "owner"),  # type: ignore[arg-type]
            domain=str(row.get("domain") or "general"),  # type: ignore[arg-type]
            title=str(row["title"]),
            description=str(row.get("description") or ""),
            trigger=str(row.get("trigger_kind") or "manual"),  # type: ignore[arg-type]
            trigger_config=_loads_dict(row.get("trigger_config")),
            status=str(row.get("status") or "active"),  # type: ignore[arg-type]
            priority=int(row.get("priority") if row.get("priority") is not None else 50),
            risk_tier=str(row.get("risk_tier") or "T0"),  # type: ignore[arg-type]
            requires_approval=bool(row.get("requires_approval")),
            max_retries=int(row.get("max_retries") if row.get("max_retries") is not None else 3),
            backoff_base_seconds=float(
                row.get("backoff_base_seconds") if row.get("backoff_base_seconds") is not None else 30.0
            ),
            backoff_max_seconds=float(
                row.get("backoff_max_seconds") if row.get("backoff_max_seconds") is not None else 3600.0
            ),
            next_run_at=float(row["next_run_at"]) if row.get("next_run_at") is not None else None,
            last_run_at=float(row["last_run_at"]) if row.get("last_run_at") is not None else None,
            last_error=row.get("last_error"),
            checkpoint=GoalCheckpoint.model_validate(checkpoint_raw),
            approval_payload=_loads_optional_dict(row.get("approval_payload")),
            pending_task_control=row.get("pending_task_control"),
            metadata=_loads_dict(row.get("metadata_json")),
            dedup_key=row.get("dedup_key"),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    @staticmethod
    def _decode_step(row: dict[str, Any]) -> GoalStepRecord:
        return GoalStepRecord(
            id=str(row["id"]),
            goal_id=str(row["goal_id"]),
            step_index=int(row.get("step_index") or 0),
            action=str(row.get("action") or "execute"),
            status=str(row["status"]),  # type: ignore[arg-type]
            risk_tier=str(row.get("risk_tier") or "T0"),  # type: ignore[arg-type]
            input_payload=_loads_dict(row.get("input_json")),
            output_payload=_loads_dict(row.get("output_json")),
            approval_payload=_loads_optional_dict(row.get("approval_payload")),
            approval_receipt=_loads_optional_dict(row.get("approval_receipt")),
            error=row.get("error"),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def create_goal(self, data: GoalCreate | dict[str, Any], *, now: float | None = None) -> AlwaysOnGoal:
        """Persist a new goal transactionally, returning an open duplicate if `dedup_key` matches."""
        payload = data if isinstance(data, GoalCreate) else GoalCreate.model_validate(data)
        current_now = time.time() if now is None else float(now)
        goal_id = payload.goal_id or uuid4().hex

        next_run_at = payload.next_run_at
        if next_run_at is None and payload.trigger in {"manual", "schedule"}:
            if payload.trigger == "schedule" and payload.trigger_config.get("start_immediately") is False:
                interval = float(payload.trigger_config.get("interval_seconds") or 0.0)
                next_run_at = current_now + max(0.0, interval)
            else:
                next_run_at = current_now

        with self._tx(immediate=True) as db:
            if payload.dedup_key:
                placeholders = ",".join("?" for _ in _OPEN_GOAL_STATUSES)
                existing = db.execute(
                    f"SELECT * FROM always_on_goals "
                    f"WHERE account_id=? AND character_id=? AND dedup_key=? AND status IN ({placeholders}) "
                    "ORDER BY created_at DESC LIMIT 1",
                    (payload.account_id, payload.character_id, payload.dedup_key, *_OPEN_GOAL_STATUSES),
                ).fetchone()
                if existing is not None:
                    return self._decode_goal(dict(existing))

            if db.execute("SELECT 1 FROM always_on_goals WHERE id=?", (goal_id,)).fetchone() is not None:
                raise ValueError(f"目标已存在: {goal_id}")

            db.execute(
                """
                INSERT INTO always_on_goals(
                    id, account_id, character_id, scope, domain, title, description,
                    trigger_kind, trigger_config, status, priority, risk_tier, requires_approval,
                    max_retries, backoff_base_seconds, backoff_max_seconds,
                    next_run_at, last_run_at, last_error, checkpoint_json, approval_payload,
                    metadata_json, dedup_key, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    goal_id,
                    payload.account_id,
                    payload.character_id,
                    payload.scope,
                    payload.domain,
                    payload.title,
                    payload.description,
                    payload.trigger,
                    dump(payload.trigger_config),
                    "active",
                    payload.priority,
                    payload.risk_tier,
                    int(payload.requires_approval),
                    payload.max_retries,
                    payload.backoff_base_seconds,
                    payload.backoff_max_seconds,
                    next_run_at,
                    None,
                    None,
                    payload.checkpoint.model_dump_json(),
                    None,
                    dump(payload.metadata),
                    payload.dedup_key,
                    current_now,
                    current_now,
                ),
            )
            row = db.execute("SELECT * FROM always_on_goals WHERE id=?", (goal_id,)).fetchone()
            assert row is not None
            return self._decode_goal(dict(row))

    def get_goal(
        self,
        goal_id: str,
        *,
        account_id: str | None = None,
        character_id: str | None = None,
    ) -> AlwaysOnGoal | None:
        """Fetch a single goal, optionally enforcing account/character scope."""
        clauses = ["id=?"]
        args: list[Any] = [goal_id]
        if account_id is not None:
            clauses.append("account_id=?")
            args.append(account_id)
        if character_id is not None:
            clauses.append("character_id=?")
            args.append(character_id)
        row = self._query_one(f"SELECT * FROM always_on_goals WHERE {' AND '.join(clauses)}", args)
        return self._decode_goal(row) if row is not None else None

    def list_goals(
        self,
        *,
        account_id: str | None = None,
        character_id: str | None = None,
        scope: GoalScope | None = None,
        domain: GoalDomain | None = None,
        statuses: Sequence[GoalStatus] | None = None,
        trigger: GoalTrigger | None = None,
        limit: int = 50,
    ) -> list[AlwaysOnGoal]:
        """List persisted goals filtered by scope, domain, status, and trigger."""
        clauses: list[str] = []
        args: list[Any] = []
        if account_id is not None:
            clauses.append("account_id=?")
            args.append(account_id)
        if character_id is not None:
            clauses.append("character_id=?")
            args.append(character_id)
        if scope is not None:
            clauses.append("scope=?")
            args.append(scope)
        if domain is not None:
            clauses.append("domain=?")
            args.append(domain)
        if trigger is not None:
            clauses.append("trigger_kind=?")
            args.append(trigger)
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            args.extend(statuses)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        bounded_limit = max(1, min(int(limit), 200))
        rows = self._query_all(
            f"SELECT * FROM always_on_goals {where} "
            "ORDER BY priority DESC, COALESCE(next_run_at, updated_at) ASC, created_at ASC LIMIT ?",
            (*args, bounded_limit),
        )
        return [self._decode_goal(row) for row in rows]

    def list_due_goals(
        self,
        now: float,
        *,
        account_id: str | None = None,
        character_id: str | None = None,
        limit: int = 10,
    ) -> list[AlwaysOnGoal]:
        """Return active goals whose `next_run_at <= now`, prioritized deterministically."""
        clauses = ["status='active'", "pending_task_control IS NULL", "next_run_at IS NOT NULL", "next_run_at <= ?"]
        args: list[Any] = [float(now)]
        if account_id is not None:
            clauses.append("account_id=?")
            args.append(account_id)
        if character_id is not None:
            clauses.append("character_id=?")
            args.append(character_id)
        bounded_limit = max(1, min(int(limit), 100))
        rows = self._query_all(
            f"SELECT * FROM always_on_goals WHERE {' AND '.join(clauses)} "
            "ORDER BY priority DESC, next_run_at ASC, created_at ASC LIMIT ?",
            (*args, bounded_limit),
        )
        return [self._decode_goal(row) for row in rows]

    def pending_task_controls(self, account_id: str, character_id: str) -> list[AlwaysOnGoal]:
        rows = self._query_all(
            "SELECT * FROM always_on_goals WHERE account_id=? AND character_id=? AND pending_task_control IS NOT NULL "
            "ORDER BY updated_at,id",
            (account_id, character_id),
        )
        return [self._decode_goal(row) for row in rows]

    def patch_goal(
        self,
        goal_id: str,
        patch: GoalPatch | dict[str, Any],
        *,
        account_id: str | None = None,
        character_id: str | None = None,
        now: float | None = None,
        expected_statuses: Sequence[GoalStatus] | None = None,
    ) -> AlwaysOnGoal:
        """Atomically update a goal inside an IMMEDIATE transaction."""
        data = patch if isinstance(patch, GoalPatch) else GoalPatch.model_validate(patch)
        current_now = time.time() if now is None else float(now)

        with self._tx(immediate=True) as db:
            clauses = ["id=?"]
            args: list[Any] = [goal_id]
            if account_id is not None:
                clauses.append("account_id=?")
                args.append(account_id)
            if character_id is not None:
                clauses.append("character_id=?")
                args.append(character_id)
            row = db.execute(
                f"SELECT * FROM always_on_goals WHERE {' AND '.join(clauses)}", tuple(args)
            ).fetchone()
            if row is None:
                raise LookupError(f"找不到目标: {goal_id}")
            current = self._decode_goal(dict(row))
            if expected_statuses is not None and current.status not in expected_statuses:
                raise ValueError(f"目标状态不允许此操作: {current.status}")

            assignments: list[str] = ["updated_at=?"]
            values: list[Any] = [current_now]

            if data.title is not None:
                assignments.append("title=?")
                values.append(data.title)
            if data.description is not None:
                assignments.append("description=?")
                values.append(data.description)
            if data.status is not None:
                assignments.append("status=?")
                values.append(data.status)
            if data.trigger is not None:
                assignments.append("trigger_kind=?")
                values.append(data.trigger)
            if data.trigger_config is not None:
                assignments.append("trigger_config=?")
                values.append(dump(data.trigger_config))
            if data.priority is not None:
                assignments.append("priority=?")
                values.append(data.priority)
            if data.risk_tier is not None:
                assignments.append("risk_tier=?")
                values.append(data.risk_tier)
            if data.requires_approval is not None:
                assignments.append("requires_approval=?")
                values.append(int(data.requires_approval))
            if data.max_retries is not None:
                assignments.append("max_retries=?")
                values.append(data.max_retries)
            if data.backoff_base_seconds is not None:
                assignments.append("backoff_base_seconds=?")
                values.append(data.backoff_base_seconds)
            if data.backoff_max_seconds is not None:
                assignments.append("backoff_max_seconds=?")
                values.append(data.backoff_max_seconds)
            if data.clear_next_run_at:
                assignments.append("next_run_at=NULL")
            elif data.next_run_at is not None:
                assignments.append("next_run_at=?")
                values.append(data.next_run_at)
            if data.last_run_at is not None:
                assignments.append("last_run_at=?")
                values.append(data.last_run_at)
            if data.clear_last_error:
                assignments.append("last_error=NULL")
            elif data.last_error is not None:
                assignments.append("last_error=?")
                values.append(data.last_error)
            if data.checkpoint is not None:
                assignments.append("checkpoint_json=?")
                values.append(data.checkpoint.model_dump_json())
            if data.clear_approval_payload:
                assignments.append("approval_payload=NULL")
            elif data.approval_payload is not None:
                assignments.append("approval_payload=?")
                values.append(dump(data.approval_payload))
            if data.clear_pending_task_control:
                assignments.append("pending_task_control=NULL")
            elif data.pending_task_control is not None:
                assignments.append("pending_task_control=?")
                values.append(data.pending_task_control)
            if data.metadata is not None:
                assignments.append("metadata_json=?")
                values.append(dump(data.metadata))

            db.execute(
                f"UPDATE always_on_goals SET {', '.join(assignments)} WHERE id=?",
                (*values, goal_id),
            )
            updated = db.execute("SELECT * FROM always_on_goals WHERE id=?", (goal_id,)).fetchone()
            assert updated is not None
            return self._decode_goal(dict(updated))

    def update_checkpoint(
        self,
        goal_id: str,
        checkpoint: GoalCheckpoint | dict[str, Any],
        *,
        account_id: str | None = None,
        character_id: str | None = None,
        now: float | None = None,
    ) -> AlwaysOnGoal:
        """Persist an updated checkpoint onto an existing goal."""
        model = checkpoint if isinstance(checkpoint, GoalCheckpoint) else GoalCheckpoint.model_validate(checkpoint)
        return self.patch_goal(
            goal_id,
            GoalPatch(checkpoint=model),
            account_id=account_id,
            character_id=character_id,
            now=now,
        )

    def record_step(self, step: GoalStepRecord | dict[str, Any]) -> GoalStepRecord:
        """Insert or update a step record in `always_on_goal_steps`."""
        record = step if isinstance(step, GoalStepRecord) else GoalStepRecord.model_validate(step)
        with self._tx(immediate=True) as db:
            db.execute(
                """
                INSERT INTO always_on_goal_steps(
                    id, goal_id, step_index, action, status, risk_tier,
                    input_json, output_json, approval_payload, approval_receipt,
                    error, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                    status=excluded.status,
                    risk_tier=excluded.risk_tier,
                    output_json=excluded.output_json,
                    approval_payload=excluded.approval_payload,
                    approval_receipt=excluded.approval_receipt,
                    error=excluded.error,
                    updated_at=excluded.updated_at
                """,
                (
                    record.id,
                    record.goal_id,
                    record.step_index,
                    record.action,
                    record.status,
                    record.risk_tier,
                    dump(record.input_payload),
                    dump(record.output_payload),
                    dump(record.approval_payload) if record.approval_payload is not None else None,
                    dump(record.approval_receipt) if record.approval_receipt is not None else None,
                    record.error,
                    record.created_at,
                    record.updated_at,
                ),
            )
            row = db.execute("SELECT * FROM always_on_goal_steps WHERE id=?", (record.id,)).fetchone()
            assert row is not None
            return self._decode_step(dict(row))

    def list_steps(self, goal_id: str, *, limit: int = 50) -> list[GoalStepRecord]:
        """List step history for a goal ordered chronologically."""
        bounded_limit = max(1, min(int(limit), 200))
        rows = self._query_all(
            "SELECT * FROM always_on_goal_steps WHERE goal_id=? ORDER BY step_index ASC, created_at ASC LIMIT ?",
            (goal_id, bounded_limit),
        )
        return [self._decode_step(row) for row in rows]

    def active_summary_for_activity(
        self,
        *,
        account_id: str | None = None,
        character_id: str | None = None,
        scope: GoalScope = "owner",
        statuses: Sequence[GoalStatus] | None = None,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        """Project open goals into bounded, sanitized dicts safe for activity panels & prompts."""
        target_statuses = tuple(statuses) if statuses else ("active", "waiting_approval")
        bounded_limit = max(1, min(int(limit), 20))
        goals = self.list_goals(
            account_id=account_id,
            character_id=character_id,
            scope=scope,
            statuses=target_statuses,
            limit=bounded_limit,
        )
        projections: list[dict[str, Any]] = []
        for goal in goals:
            approval_summary: str | None = None
            if goal.status == "waiting_approval" and isinstance(goal.approval_payload, dict):
                raw_summary = (
                    goal.approval_payload.get("summary")
                    or goal.approval_payload.get("reason")
                    or goal.approval_payload.get("action")
                )
                approval_summary = sanitize_goal_text(
                    str(raw_summary) if raw_summary is not None else None, max_len=160
                )

            projections.append(
                {
                    "id": goal.id,
                    "domain": goal.domain,
                    "title": (sanitize_goal_text(goal.title, max_len=120) or goal.title[:120]),
                    "status": goal.status,
                    "trigger": goal.trigger,
                    "priority": goal.priority,
                    "risk_tier": goal.risk_tier,
                    "step_index": goal.checkpoint.step_index,
                    "completed_step_count": len(goal.checkpoint.completed_steps),
                    "cursor": sanitize_goal_text(goal.checkpoint.cursor, max_len=120),
                    "next_run_at": goal.next_run_at,
                    "last_run_at": goal.last_run_at,
                    "updated_at": goal.updated_at,
                    "needs_approval": goal.status == "waiting_approval",
                    "approval_summary": approval_summary,
                    "last_error": sanitize_goal_text(goal.last_error, max_len=140),
                    "origin_channel": str(goal.metadata.get("origin_channel") or "chat"),
                    "commitment_id": goal.metadata.get("commitment_id"),
                }
            )
        return projections

    @staticmethod
    def goal_task_origin(goal: AlwaysOnGoal, *, owner_id: str = "") -> dict[str, Any]:
        """Extract a cross-channel safe task-origin scope dict from a persisted Always-On goal."""
        meta = goal.metadata if isinstance(goal.metadata, dict) else {}
        return {
            "goal_id": goal.id,
            "task_id": str(goal.checkpoint.state.get("task_id") or meta.get("task_id") or ""),
            "account_id": goal.account_id,
            "character_id": goal.character_id,
            "owner_id": str(owner_id or meta.get("owner_id") or ""),
            "origin_channel": str(meta.get("origin_channel") or "chat"),
            "origin_session_id": str(meta.get("origin_session_id") or ""),
            "owner_binding": str(meta.get("owner_binding") or ""),
            "authority_epoch": str(meta.get("authority_epoch") or ""),
            "approved_summary": sanitize_goal_text(goal.title, max_len=240) or goal.title[:240],
            "progress_status": goal.status,
        }

    def list_goals_by_commitment(
        self,
        commitment_id: str,
        *,
        account_id: str | None = None,
        character_id: str | None = None,
        limit: int = 20,
    ) -> list[AlwaysOnGoal]:
        """Find persisted goals linked to a specific owner commitment ID."""
        clauses = ["json_extract(metadata_json, '$.commitment_id') = ?"]
        args: list[Any] = [str(commitment_id)]
        if account_id is not None:
            clauses.append("account_id=?")
            args.append(account_id)
        if character_id is not None:
            clauses.append("character_id=?")
            args.append(character_id)
        rows = self._query_all(
            f"SELECT * FROM always_on_goals WHERE {' AND '.join(clauses)} ORDER BY created_at ASC LIMIT ?",
            (*args, max(1, min(int(limit), 100))),
        )
        return [self._decode_goal(row) for row in rows]
