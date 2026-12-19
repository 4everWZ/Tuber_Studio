"""Persistent session/schedule override layer and deterministic live session presets."""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from typing import Any

from ...core.control_plane import flatten_dotted_dict, merge_effective_dict
from ...core.store import dump
from ..override_rules import (
    ALLOWED_SESSION_OVERRIDE_KEYS as ALLOWED_SESSION_OVERRIDE_KEYS,
)
from ..override_rules import (
    LIVE_SESSION_PRESETS as LIVE_SESSION_PRESETS,
)
from ..override_rules import (
    SESSION_RUNDOWN_PRESET_DEFS as SESSION_RUNDOWN_PRESET_DEFS,
)
from ..override_rules import (
    preset_patch,
    validate_session_override,
)


class LiveOverrideLayer:
    """SQLite-backed active and staged live session overrides that survive restarts."""

    ACTIVE_ROW_ID = "active"
    STAGED_ROW_ID = "staged"

    def __init__(self, store) -> None:
        self.store = store
        self.store.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS live_session_overrides(
                id TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                schedule_id TEXT,
                preset_id TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                override_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS live_session_overrides_active_idx
                ON live_session_overrides(active, updated_at);
            """
        )
        self._active_row: dict[str, Any] | None = None
        self._pending_schedule_patch: ContextVar[dict[str, Any] | None] = ContextVar("live_schedule_patch", default=None)
        self.reload()

    @staticmethod
    def _decode_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
        if not row:
            return None
        try:
            raw_overrides = json.loads(row.get("override_json") or "{}")
            overrides = raw_overrides if isinstance(raw_overrides, dict) else {}
        except (TypeError, ValueError):
            overrides = {}
        return {
            "id": row["id"],
            "scope": row["scope"],
            "schedule_id": row.get("schedule_id"),
            "preset_id": row.get("preset_id"),
            "active": bool(row.get("active")),
            "overrides": overrides,
            "flat_overrides": flatten_dotted_dict(overrides),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }

    def reload(self) -> dict[str, Any] | None:
        """Reload the currently active override row from SQLite."""
        row = self.store.one(
            "SELECT * FROM live_session_overrides WHERE active=1 ORDER BY updated_at DESC LIMIT 1"
        )
        self._active_row = self._decode_row(row)
        return self.active()

    def active(self) -> dict[str, Any] | None:
        """Return the currently active override record, or None when running on Base."""
        if self._active_row is None:
            return None
        return deepcopy(self._active_row)

    def staged(self) -> dict[str, Any] | None:
        """Return the staged override queued for the next session start, if any."""
        row = self.store.one(
            "SELECT * FROM live_session_overrides WHERE id=? AND active=0 LIMIT 1",
            (self.STAGED_ROW_ID,),
        )
        return self._decode_row(row)

    def effective_dict(self) -> dict[str, Any]:
        """Return the nested dictionary of currently active overrides."""
        if self._active_row is None:
            return {}
        return deepcopy(self._active_row["overrides"])

    def flat_overrides(self) -> dict[str, Any]:
        """Return active overrides flattened to dotted target paths."""
        if self._active_row is None:
            return {}
        return deepcopy(self._active_row["flat_overrides"])

    def summary(self) -> dict[str, Any]:
        """Return a UI/API-friendly summary of the active override state."""
        row = self._active_row
        if row is None:
            return {
                "active": False,
                "scope": None,
                "preset_id": None,
                "schedule_id": None,
                "overrides": {},
                "flat_overrides": {},
                "count": 0,
                "created_at": None,
                "updated_at": None,
            }
        flat = row["flat_overrides"]
        return {
            "active": True,
            "scope": row["scope"],
            "preset_id": row.get("preset_id"),
            "schedule_id": row.get("schedule_id"),
            "overrides": deepcopy(row["overrides"]),
            "flat_overrides": deepcopy(flat),
            "count": len(flat),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def apply_session_patch(
        self,
        patch: dict[str, Any],
        *,
        preset_id: str | None = None,
        schedule_id: str | None = None,
        replace: bool = False,
    ) -> dict[str, Any]:
        """Merge or set an active session/schedule override and persist it to SQLite."""
        if not isinstance(patch, dict):
            raise ValueError("临时覆盖载荷须为字典")
        now = time.time()
        existing = self._active_row
        base = {} if (replace or existing is None) else existing["overrides"]
        merged = merge_effective_dict(base, patch)
        eff_preset = preset_id if preset_id is not None else (existing.get("preset_id") if existing else None)
        if eff_preset == "":
            eff_preset = None
        eff_schedule = (
            schedule_id if schedule_id is not None else (existing.get("schedule_id") if existing else None)
        )
        eff_scope = "schedule" if eff_schedule else "session"
        created_at = existing["created_at"] if existing else now

        with self.store.db:
            self.store.db.execute(
                """
                INSERT OR REPLACE INTO live_session_overrides(
                    id, scope, schedule_id, preset_id, active, override_json, created_at, updated_at
                ) VALUES(?,?,?,?,1,?,?,?)
                """,
                (
                    self.ACTIVE_ROW_ID,
                    eff_scope,
                    eff_schedule,
                    eff_preset,
                    dump(merged),
                    created_at,
                    now,
                ),
            )
        return self.reload() or {}

    def stage_for_next_session(
        self,
        patch: dict[str, Any],
        *,
        preset_id: str | None = None,
        replace: bool = False,
    ) -> dict[str, Any]:
        """Stage a session override patch to be activated on the next session start."""
        if not isinstance(patch, dict):
            raise ValueError("临时覆盖载荷须为字典")
        now = time.time()
        existing = self.staged()
        base = {} if (replace or existing is None) else existing["overrides"]
        merged = merge_effective_dict(base, patch)
        eff_preset = preset_id if preset_id is not None else (existing.get("preset_id") if existing else None)
        if eff_preset == "":
            eff_preset = None
        created_at = existing["created_at"] if existing else now

        with self.store.db:
            self.store.db.execute(
                """
                INSERT OR REPLACE INTO live_session_overrides(
                    id, scope, schedule_id, preset_id, active, override_json, created_at, updated_at
                ) VALUES(?,?,NULL,?,0,?,?,?)
                """,
                (
                    self.STAGED_ROW_ID,
                    "session",
                    eff_preset,
                    dump(merged),
                    created_at,
                    now,
                ),
            )
        return self.staged() or {}

    def activate_staged(self) -> dict[str, Any] | None:
        """Promote any staged override into active state when a live session starts."""
        staged_row = self.staged()
        if staged_row is None:
            return self.active()
        with self.store.db:
            self.store.db.execute(
                "DELETE FROM live_session_overrides WHERE id=? AND active=0",
                (self.STAGED_ROW_ID,),
            )
        return self.apply_session_patch(
            staged_row["overrides"],
            preset_id=staged_row.get("preset_id"),
            replace=False,
        )

    @contextmanager
    def schedule_batch(self):
        token = self._pending_schedule_patch.set(None)
        try:
            yield
        finally:
            self._pending_schedule_patch.reset(token)

    def stage_schedule_patch(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Accumulate field overrides for a pending schedule.create op in the same batch."""
        staged = validate_session_override(merge_effective_dict(self._pending_schedule_patch.get() or {}, patch))
        self._pending_schedule_patch.set(staged)
        return deepcopy(staged)

    def pop_staged_schedule_patch(self) -> dict[str, Any]:
        """Consume and return any accumulated schedule-creation override patch."""
        patch = self._pending_schedule_patch.get() or {}
        self.clear_staged_schedule_patch()
        return patch

    def clear_staged_schedule_patch(self) -> None:
        """Discard any pending schedule-creation override patch."""
        self._pending_schedule_patch.set(None)

    @staticmethod
    def preset_patch(preset_id: str) -> dict[str, Any]:
        """Return dotted override patch for a known session preset."""
        return preset_patch(preset_id)

    @staticmethod
    def validate_override(raw: dict[str, Any] | None) -> dict[str, Any]:
        """Validate and normalize a session/schedule override dictionary."""
        return validate_session_override(raw)

    def clear(self, *, include_staged: bool = False) -> dict[str, Any]:
        """Clear all active overrides (and optionally staged ones) so Base settings apply."""
        with self.store.db:
            self.store.db.execute("DELETE FROM live_session_overrides WHERE active=1")
            if include_staged:
                self.store.db.execute(
                    "DELETE FROM live_session_overrides WHERE id=? AND active=0",
                    (self.STAGED_ROW_ID,),
                )
        self._active_row = None
        self.clear_staged_schedule_patch()
        return self.summary()
