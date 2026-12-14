"""SQLite persistence and state-delta models for cognitive game planning."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from copy import deepcopy
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import Field

from ...core.models import StrictModel
from ...core.store import dump

PLANNER_TOOL_NAMES = (
    "propose_game_goal",
    "enqueue_game_actions",
    "request_screen_roi",
    "pause_for_owner_help",
    "record_game_milestone",
)


class GameDirective(StrictModel):
    """Single planned game action bound to an idempotent action_id, epoch, and preconditions."""

    action_id: str = Field(default_factory=lambda: uuid4().hex, min_length=1, max_length=120)
    game_id: str = Field(min_length=1, max_length=64)
    action: str = Field(min_length=1, max_length=80)
    params: dict[str, Any] = Field(default_factory=dict)
    epoch: int | None = Field(default=None, ge=0)
    target: str | None = Field(default=None, max_length=160)
    item: str | None = Field(default=None, max_length=160)
    preconditions: dict[str, Any] = Field(default_factory=dict)
    priority: int = 0
    reason: str = Field(default="", max_length=300)
    requested_by: str | None = Field(default=None, max_length=80)
    gift_name: str | None = Field(default=None, max_length=80)


class GamePlanSnapshot(StrictModel):
    """Structured slow-brain plan snapshot projected into world state and executor queues."""

    game_id: str = Field(min_length=1, max_length=64)
    active_goal: str = Field(default="", max_length=400)
    plan_steps: list[str] = Field(default_factory=list)
    game_directives: list[GameDirective] = Field(default_factory=list)
    status_delta: dict[str, Any] = Field(default_factory=dict)
    proactive_cue: str | None = Field(default=None, max_length=400)
    roi_requested: dict[str, Any] | None = None
    paused_for_owner: bool = False
    pause_reason: str | None = Field(default=None, max_length=300)
    epoch: int = Field(default=0, ge=0)
    source: Literal["llm", "fallback", "resumed"] = "llm"
    updated_at: float = Field(default_factory=time.time)


class GameDeltaEvent(StrictModel):
    """Structured state delta / milestone event emitted for Fast Brain commentary & Layer 2."""

    event_id: str = Field(default_factory=lambda: uuid4().hex, min_length=1, max_length=120)
    game_id: str = Field(min_length=1, max_length=64)
    kind: str = Field(min_length=1, max_length=64)
    summary: str = Field(default="", max_length=400)
    urgency: Literal["low", "normal", "high", "critical"] = "normal"
    milestone: bool = False
    action_id: str | None = Field(default=None, max_length=120)
    epoch: int = Field(default=0, ge=0)
    delta: dict[str, Any] = Field(default_factory=dict)
    proactive_cue: str | None = Field(default=None, max_length=400)
    created_at: float = Field(default_factory=time.time)


class GameMilestoneStore:
    """SQLite persistence for active game goals, action attempt logs, and multi-day/wave milestones."""

    GOAL_MILESTONE_KEY = "__active_goal__"

    def __init__(self, store: Any = None, *, db_path: str | Path | None = None) -> None:
        self._owns_db = store is None
        if store is not None:
            self.db = store.db
            self._lock = getattr(store, "_lock", None) or threading.RLock()
        else:
            target = str(db_path) if db_path is not None else ":memory:"
            self.db = sqlite3.connect(target, check_same_thread=False)
            self.db.row_factory = sqlite3.Row
            self._lock = threading.RLock()
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        with self._lock, self.db:
            self.db.executescript(
                """
                CREATE TABLE IF NOT EXISTS game_session_logs(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    game_id TEXT NOT NULL, session_id TEXT NOT NULL DEFAULT '',
                    action_id TEXT NOT NULL, epoch INTEGER NOT NULL DEFAULT 0,
                    action TEXT NOT NULL, params_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL, result_json TEXT NOT NULL DEFAULT '{}',
                    error TEXT NOT NULL DEFAULT '', owner TEXT NOT NULL DEFAULT 'studio',
                    requested_by TEXT, gift_name TEXT,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL,
                    UNIQUE(game_id, action_id)
                );
                CREATE INDEX IF NOT EXISTS idx_game_session_logs_lookup
                    ON game_session_logs(game_id, status, updated_at);
                CREATE TABLE IF NOT EXISTS game_milestones(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    game_id TEXT NOT NULL, save_key TEXT NOT NULL DEFAULT 'default',
                    milestone_key TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'milestone',
                    day INTEGER, season TEXT, wave INTEGER, round_num INTEGER,
                    active_goal TEXT NOT NULL DEFAULT '', plan_steps_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'active', summary TEXT NOT NULL DEFAULT '',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL, updated_at REAL NOT NULL,
                    UNIQUE(game_id, save_key, milestone_key)
                );
                CREATE INDEX IF NOT EXISTS idx_game_milestones_lookup
                    ON game_milestones(game_id, save_key, kind, updated_at);
                """
            )
            cols = {
                str(row[1]): str(row[2] or "").upper()
                for row in self.db.execute("PRAGMA table_info(game_milestones)").fetchall()
            }
            extra_columns: tuple[tuple[str, str], ...] = (
                ("save_key", "TEXT NOT NULL DEFAULT 'default'"),
                ("milestone_key", "TEXT NOT NULL DEFAULT ''"),
                ("kind", "TEXT NOT NULL DEFAULT 'milestone'"),
                ("day", "INTEGER"),
                ("season", "TEXT"),
                ("wave", "INTEGER"),
                ("round_num", "INTEGER"),
                ("active_goal", "TEXT NOT NULL DEFAULT ''"),
                ("plan_steps_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("updated_at", "REAL NOT NULL DEFAULT 0.0"),
                ("account_id", "TEXT NOT NULL DEFAULT ''"),
                ("character_id", "TEXT NOT NULL DEFAULT ''"),
                ("session_id", "TEXT NOT NULL DEFAULT ''"),
                ("scope", "TEXT NOT NULL DEFAULT 'public'"),
                ("milestone_kind", "TEXT NOT NULL DEFAULT 'milestone'"),
                ("title", "TEXT NOT NULL DEFAULT ''"),
                ("occurred_at", "REAL NOT NULL DEFAULT 0.0"),
            )
            for col_name, col_def in extra_columns:
                if col_name not in cols:
                    self.db.execute(f"ALTER TABLE game_milestones ADD COLUMN {col_name} {col_def}")
            self._id_is_text = "INT" not in cols.get("id", "INTEGER")
            self.db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_game_milestones_unique_key "
                "ON game_milestones(game_id, save_key, milestone_key)"
            )

    def close(self) -> None:
        if self._owns_db:
            with self._lock:
                self.db.close()

    @staticmethod
    def _decode_json(raw: str | None, default: Any) -> Any:
        if not raw:
            return deepcopy(default)
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return deepcopy(default)

    def _decode_log_row(self, row: sqlite3.Row | dict[str, Any] | None) -> dict[str, Any] | None:
        if not row:
            return None
        data = dict(row)
        data["params"] = self._decode_json(data.pop("params_json", "{}"), {})
        data["result"] = self._decode_json(data.pop("result_json", "{}"), {})
        return data

    def _decode_milestone_row(self, row: sqlite3.Row | dict[str, Any] | None) -> dict[str, Any] | None:
        if not row:
            return None
        data = dict(row)
        data["plan_steps"] = self._decode_json(data.pop("plan_steps_json", "[]"), [])
        data["metadata"] = self._decode_json(data.pop("metadata_json", "{}"), {})
        return data

    def _upsert_milestone_row(
        self,
        *,
        game_id: str,
        save_key: str,
        milestone_key: str,
        kind: str,
        day: int | None,
        season: str | None,
        wave: int | None,
        round_num: int | None,
        active_goal: str,
        plan_steps: list[str],
        status: str,
        summary: str,
        metadata: dict[str, Any],
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock, self.db:
            existing = self.db.execute(
                "SELECT created_at FROM game_milestones WHERE game_id=? AND save_key=? AND milestone_key=?",
                (game_id, save_key, milestone_key),
            ).fetchone()
            created_at = float(existing["created_at"]) if existing else now
            if getattr(self, "_id_is_text", False):
                row_id = f"{game_id}:{save_key}:{milestone_key}"
                self.db.execute(
                    """
                    INSERT INTO game_milestones(
                        id, game_id, save_key, milestone_key, kind, milestone_kind, day, season, wave, round_num,
                        active_goal, plan_steps_json, status, summary, metadata_json, occurred_at, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(game_id, save_key, milestone_key) DO UPDATE SET
                        kind=excluded.kind,
                        milestone_kind=excluded.milestone_kind,
                        day=excluded.day,
                        season=excluded.season,
                        wave=excluded.wave,
                        round_num=excluded.round_num,
                        active_goal=excluded.active_goal,
                        plan_steps_json=excluded.plan_steps_json,
                        status=excluded.status,
                        summary=excluded.summary,
                        metadata_json=excluded.metadata_json,
                        occurred_at=excluded.occurred_at,
                        updated_at=excluded.updated_at
                    """,
                    (
                        row_id, game_id, save_key, milestone_key, kind, kind, day, season, wave, round_num,
                        active_goal, dump(plan_steps), status, summary, dump(metadata), now, created_at, now,
                    ),
                )
            else:
                self.db.execute(
                    """
                    INSERT OR REPLACE INTO game_milestones(
                        game_id, save_key, milestone_key, kind, milestone_kind, day, season, wave, round_num,
                        active_goal, plan_steps_json, status, summary, metadata_json, occurred_at, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        game_id, save_key, milestone_key, kind, kind, day, season, wave, round_num,
                        active_goal, dump(plan_steps), status, summary, dump(metadata), now, created_at, now,
                    ),
                )
            row = self.db.execute(
                "SELECT * FROM game_milestones WHERE game_id=? AND save_key=? AND milestone_key=?",
                (game_id, save_key, milestone_key),
            ).fetchone()
        return self._decode_milestone_row(row) or {}

    def save_active_goal(
        self,
        game_id: str,
        goal: str,
        *,
        plan_steps: list[str] | None = None,
        save_key: str = "default",
        day: int | None = None,
        season: str | None = None,
        wave: int | None = None,
        round_num: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        steps = [str(s) for s in (plan_steps or []) if str(s).strip()]
        return self._upsert_milestone_row(
            game_id=game_id, save_key=save_key, milestone_key=self.GOAL_MILESTONE_KEY,
            kind="goal", day=day, season=season, wave=wave, round_num=round_num,
            active_goal=goal, plan_steps=steps, status="active", summary=goal,
            metadata=dict(metadata or {}),
        )

    def get_active_goal(self, game_id: str, *, save_key: str = "default") -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM game_milestones WHERE game_id=? AND save_key=? AND milestone_key=?",
                (game_id, save_key, self.GOAL_MILESTONE_KEY),
            ).fetchone()
        return self._decode_milestone_row(row)

    def record_milestone(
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
        status: str = "achieved",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_key = str(milestone_key or f"ms-{int(time.time() * 1000)}").strip()
        return self._upsert_milestone_row(
            game_id=game_id, save_key=save_key, milestone_key=clean_key,
            kind=kind, day=day, season=season, wave=wave, round_num=round_num,
            active_goal="", plan_steps=[], status=status, summary=summary,
            metadata=dict(metadata or {}),
        )

    def list_milestones(
        self,
        game_id: str,
        *,
        save_key: str | None = None,
        include_goal: bool = False,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        clauses = ["game_id=?"]
        args: list[Any] = [game_id]
        if save_key is not None:
            clauses.append("save_key=?")
            args.append(save_key)
        if not include_goal:
            clauses.append("milestone_key!=?")
            args.append(self.GOAL_MILESTONE_KEY)
        args.append(max(1, int(limit)))
        sql = f"SELECT * FROM game_milestones WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC, id DESC LIMIT ?"
        with self._lock:
            rows = self.db.execute(sql, args).fetchall()
        return [item for row in rows if (item := self._decode_milestone_row(row)) is not None]

    def get_action_attempt(self, game_id: str, action_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM game_session_logs WHERE game_id=? AND action_id=?",
                (game_id, action_id),
            ).fetchone()
        return self._decode_log_row(row)

    def record_action_attempt(
        self,
        game_id: str,
        action_id: str,
        *,
        epoch: int = 0,
        action: str,
        params: dict[str, Any] | None = None,
        status: str = "pending",
        session_id: str = "",
        owner: str = "studio",
        requested_by: str | None = None,
        gift_name: str | None = None,
        result: dict[str, Any] | None = None,
        error: str = "",
    ) -> dict[str, Any]:
        norm_params = dict(params or {})
        now = time.time()
        with self._lock, self.db:
            existing = self.db.execute(
                "SELECT * FROM game_session_logs WHERE game_id=? AND action_id=?",
                (game_id, action_id),
            ).fetchone()
            if existing:
                decoded = self._decode_log_row(existing)
                assert decoded is not None
                if decoded["action"] != action or decoded["params"] != norm_params:
                    raise ValueError(f"动作编号 {action_id} 已绑定其他请求")
                return decoded | {"deduplicated": True}
            self.db.execute(
                """
                INSERT INTO game_session_logs(
                    game_id, session_id, action_id, epoch, action, params_json,
                    status, result_json, error, owner, requested_by, gift_name, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    game_id, session_id, action_id, int(epoch), action, dump(norm_params),
                    status, dump(result or {}), error, owner, requested_by, gift_name, now, now,
                ),
            )
            row = self.db.execute(
                "SELECT * FROM game_session_logs WHERE game_id=? AND action_id=?",
                (game_id, action_id),
            ).fetchone()
        decoded = self._decode_log_row(row)
        assert decoded is not None
        return decoded | {"deduplicated": False}

    def update_action_status(
        self,
        game_id: str,
        action_id: str,
        *,
        status: str,
        result: dict[str, Any] | None = None,
        error: str = "",
        epoch: int | None = None,
        owner: str | None = None,
    ) -> dict[str, Any] | None:
        now = time.time()
        with self._lock, self.db:
            existing = self.db.execute(
                "SELECT * FROM game_session_logs WHERE game_id=? AND action_id=?",
                (game_id, action_id),
            ).fetchone()
            if not existing:
                return None
            new_epoch = int(existing["epoch"]) if epoch is None else int(epoch)
            new_owner = existing["owner"] if owner is None else owner
            new_result = dump(result) if result is not None else existing["result_json"]
            self.db.execute(
                """
                UPDATE game_session_logs
                SET status=?, result_json=?, error=?, epoch=?, owner=?, updated_at=?
                WHERE game_id=? AND action_id=?
                """,
                (status, new_result, error, new_epoch, new_owner, now, game_id, action_id),
            )
            row = self.db.execute(
                "SELECT * FROM game_session_logs WHERE game_id=? AND action_id=?",
                (game_id, action_id),
            ).fetchone()
        return self._decode_log_row(row)

    def list_action_logs(
        self, game_id: str, *, status: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        clauses = ["game_id=?"]
        args: list[Any] = [game_id]
        if status is not None:
            clauses.append("status=?")
            args.append(status)
        args.append(max(1, int(limit)))
        sql = f"SELECT * FROM game_session_logs WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT ?"
        with self._lock:
            rows = self.db.execute(sql, args).fetchall()
        return [item for row in rows if (item := self._decode_log_row(row)) is not None]

    def invalidate_pending_actions(
        self, game_id: str, *, reason: str = "invalidated", min_epoch: int | None = None
    ) -> int:
        now = time.time()
        clauses = ["game_id=?", "status IN ('pending', 'executing')"]
        args: list[Any] = [reason, now, game_id]
        if min_epoch is not None:
            clauses.append("epoch < ?")
            args.append(int(min_epoch))
        with self._lock, self.db:
            cursor = self.db.execute(
                f"UPDATE game_session_logs SET status='invalidated', error=?, updated_at=? WHERE {' AND '.join(clauses)}",
                args,
            )
            return int(cursor.rowcount)

    def resume_state(self, game_id: str, *, save_key: str = "default") -> dict[str, Any]:
        goal_row = self.get_active_goal(game_id, save_key=save_key)
        return {
            "game_id": game_id,
            "save_key": save_key,
            "active_goal": goal_row["active_goal"] if goal_row else "",
            "plan_steps": goal_row["plan_steps"] if goal_row else [],
            "goal_metadata": goal_row["metadata"] if goal_row else {},
            "milestones": self.list_milestones(game_id, save_key=save_key, limit=20),
            "recent_actions": self.list_action_logs(game_id, limit=20),
            "pending_actions": self.list_action_logs(game_id, status="pending", limit=20),
        }


def detect_game_state_deltas(
    game_id: str,
    prev_status: dict[str, Any] | None,
    curr_status: dict[str, Any],
    *,
    epoch: int = 0,
) -> tuple[dict[str, Any], list[GameDeltaEvent]]:
    """Compare previous and current game status snapshots to detect delta & emergency events."""
    events: list[GameDeltaEvent] = []
    delta: dict[str, Any] = {}
    prev = prev_status or {}

    if game_id == "stardew_valley":
        curr_day, prev_day = curr_status.get("day"), prev.get("day")
        curr_season, prev_season = curr_status.get("season"), prev.get("season")
        if curr_day is not None and prev_day is not None and (curr_day != prev_day or curr_season != prev_season):
            delta["day"] = {"from": prev_day, "to": curr_day}
            events.append(GameDeltaEvent(
                game_id=game_id, kind="day_changed", milestone=True, urgency="normal", epoch=epoch,
                summary=f"进入{curr_season or ''}第{curr_day}天",
                delta={"prev_day": prev_day, "day": curr_day, "season": curr_season},
                proactive_cue=f"新的一天开始了，现在是{curr_season or ''}第{curr_day}天。",
            ))
        curr_stamina, prev_stamina = curr_status.get("stamina"), prev.get("stamina")
        if curr_stamina is not None and prev_stamina is not None and curr_stamina != prev_stamina:
            delta["stamina"] = {"from": prev_stamina, "to": curr_stamina}
            if curr_stamina <= 15 and prev_stamina > 15:
                events.append(GameDeltaEvent(
                    game_id=game_id, kind="low_stamina", urgency="high", epoch=epoch,
                    summary=f"体力偏低（{curr_stamina}）", delta={"stamina": curr_stamina},
                    proactive_cue=f"体力只剩{curr_stamina}点了，准备吃点心或休息。",
                ))
        curr_ready, prev_ready = curr_status.get("ready_harvest"), prev.get("ready_harvest")
        if curr_ready is not None and prev_ready is not None and curr_ready > prev_ready:
            delta["ready_harvest"] = {"from": prev_ready, "to": curr_ready}
            events.append(GameDeltaEvent(
                game_id=game_id, kind="crops_ready", urgency="normal", epoch=epoch,
                summary=f"有{curr_ready}块农作物可收获", delta={"ready_harvest": curr_ready},
                proactive_cue=f"地里有{curr_ready}块作物成熟可以收割啦。",
            ))
    elif game_id == "pvz":
        curr_wave, prev_wave = curr_status.get("wave"), prev.get("wave")
        if curr_wave is not None and prev_wave is not None and curr_wave != prev_wave:
            delta["wave"] = {"from": prev_wave, "to": curr_wave}
            events.append(GameDeltaEvent(
                game_id=game_id, kind="wave_changed", milestone=True, urgency="normal", epoch=epoch,
                summary=f"僵尸波次推进至 {curr_wave}/{curr_status.get('total_waves', '?')}",
                delta={"prev_wave": prev_wave, "wave": curr_wave, "total_waves": curr_status.get("total_waves")},
                proactive_cue=f"第{curr_wave}波僵尸来袭，注意防线配置。",
            ))
        zombies = list(curr_status.get("zombies") or [])
        prev_zombies = list(prev.get("zombies") or [])
        min_col = min((float(z.get("col", 9.0)) for z in zombies), default=9.0)
        prev_min_col = min((float(z.get("col", 9.0)) for z in prev_zombies), default=9.0)
        zombie_spike = len(zombies) >= max(3, len(prev_zombies) + 2)
        breaching = bool(zombies) and (min_col < 2.5 or (min_col <= 3.5 and prev_min_col > 3.5))
        if breaching or zombie_spike:
            delta["emergency_wave"] = {
                "zombies_count": len(zombies), "min_col": min_col,
                "breaching": breaching, "zombie_spike": zombie_spike,
            }
            events.append(GameDeltaEvent(
                game_id=game_id, kind="emergency_wave", urgency="critical", epoch=epoch,
                summary=f"紧急波次告警：前线{len(zombies)}只僵尸（最近列 {min_col:.1f}）",
                delta=delta["emergency_wave"],
                proactive_cue="前线僵尸快冲到家门口了！需要紧急补防或樱桃炸弹清场！",
            ))
        curr_sun, prev_sun = curr_status.get("sun"), prev.get("sun")
        if curr_sun is not None and prev_sun is not None and curr_sun != prev_sun:
            delta["sun"] = {"from": prev_sun, "to": curr_sun}
            if curr_sun < 50 and zombies and prev_sun >= 50:
                events.append(GameDeltaEvent(
                    game_id=game_id, kind="low_sun", urgency="high", epoch=epoch,
                    summary=f"阳光不足（{curr_sun}）", delta={"sun": curr_sun},
                    proactive_cue="阳光暂时不太够了，先稳住向日葵产能。",
                ))
    return delta, events
