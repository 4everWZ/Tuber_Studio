"""Real always-on activity state snapshots built strictly from verified SQLite records."""

from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Any

from ...core.agent_types import parse_memory_scope
from ...core.time import coarse_period_for_hour, format_relative_elapsed, safe_zone
from .live_receipts import public_playback_sql


def _has_table(store: Any, table: str) -> bool:
    if store is None:
        return False
    try:
        return store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)) is not None
    except Exception:
        return False


def _table_columns(store: Any, table: str) -> set[str]:
    if store is None:
        return set()
    try:
        rows = store.all(f"PRAGMA table_info({table})")
    except Exception:
        return set()
    cols: set[str] = set()
    for row in rows:
        name = row["name"] if isinstance(row, dict) or hasattr(row, "keys") else row[1]
        if name:
            cols.add(str(name))
    return cols


def _row_val(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(key, default)
    if hasattr(row, "keys"):
        return row[key] if key in row.keys() else default
    return default


def _snippet(text: Any, limit: int = 80) -> str:
    cleaned = " ".join(str(text or "").split()).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def _as_of(clauses, params, timestamp, now):
    if timestamp != "rowid":
        clauses.append(f"{timestamp} <= ?")
        params.append(now)
    return f"WHERE {' AND '.join(clauses)} " if clauses else ""


class AlwaysOnActivityService:
    """Builds factual, scope-isolated activity snapshots and concise prompt summaries from SQLite."""

    def __init__(self, store: Any) -> None:
        self.store = store

    def _recent_watches(
        self,
        character_id: str,
        *,
        account_id: str,
        tz_name: str,
        now_ts: float,
        limit: int,
    ) -> list[dict[str, Any]]:
        if not _has_table(self.store, "browsing_video_progress"):
            return []
        cols = _table_columns(self.store, "browsing_video_progress")
        clauses: list[str] = []
        params: list[Any] = []
        if "read_state" in cols:
            clauses.append("read_state = 'complete'")
        if character_id and "character_id" in cols:
            clauses.append("character_id = ?")
            params.append(character_id)
        if "account_id" in cols:
            clauses.append("account_id = ?")
            params.append(account_id)
        order_col = "updated_at" if "updated_at" in cols else "rowid"
        where = _as_of(clauses, params, order_col, now_ts)
        rows = self.store.all(
            f"SELECT * FROM browsing_video_progress {where}ORDER BY {order_col} DESC LIMIT ?",
            (*params, max(1, int(limit))),
        )
        items: list[dict[str, Any]] = []
        for row in rows:
            bvid = str(_row_val(row, "bvid", "") or "").strip()
            raw_mat = _row_val(row, "material", "")
            meta: dict[str, Any] = {}
            if isinstance(raw_mat, str) and raw_mat.strip():
                try:
                    parsed = json.loads(raw_mat)
                    if isinstance(parsed, dict) and isinstance(parsed.get("metadata"), dict):
                        meta = parsed["metadata"]
                except (TypeError, ValueError):
                    meta = {}
            elif isinstance(raw_mat, dict) and isinstance(raw_mat.get("metadata"), dict):
                meta = raw_mat["metadata"]
            title = _snippet(meta.get("title") or bvid or "视频", limit=60)
            owner = _snippet(meta.get("owner") or "", limit=32)
            updated_at = float(_row_val(row, "updated_at", 0.0) or 0.0)
            items.append(
                {
                    "bvid": str(meta.get("bvid") or bvid),
                    "title": title,
                    "owner": owner,
                    "updated_at": updated_at,
                    "elapsed": format_relative_elapsed(updated_at, now=now_ts, tz_name=tz_name, include_hm=False),
                }
            )
        return items

    def _recent_dynamics(
        self,
        character_id: str,
        *,
        account_id: str,
        tz_name: str,
        now_ts: float,
        limit: int,
    ) -> list[dict[str, Any]]:
        if not _has_table(self.store, "dynamic_posts"):
            return []
        cols = _table_columns(self.store, "dynamic_posts")
        clauses = ["status = 'published'"]
        if "receipt" in cols:
            clauses.append("json_extract(receipt, '$.dynamic_id') IS NOT NULL")
        params: list[Any] = []
        if character_id and "character_id" in cols:
            clauses.append("character_id = ?")
            params.append(character_id)
        if "account_id" in cols:
            clauses.append("account_id = ?")
            params.append(account_id)
        ts_expr = "COALESCE(published_at, updated_at, created_at)" if {
            "published_at",
            "updated_at",
            "created_at",
        } <= cols else "rowid"
        where = _as_of(clauses, params, ts_expr, now_ts)
        rows = self.store.all(
            f"SELECT * FROM dynamic_posts {where}ORDER BY {ts_expr} DESC LIMIT ?",
            (*params, max(1, int(limit))),
        )
        items: list[dict[str, Any]] = []
        for row in rows:
            raw_receipt = _row_val(row, "receipt", "")
            dynamic_id = ""
            if isinstance(raw_receipt, str) and raw_receipt.strip():
                try:
                    parsed = json.loads(raw_receipt)
                    if isinstance(parsed, dict):
                        dynamic_id = str(parsed.get("dynamic_id") or "")
                except (TypeError, ValueError):
                    dynamic_id = ""
            published_at = float(
                _row_val(row, "published_at")
                or _row_val(row, "updated_at")
                or _row_val(row, "created_at")
                or 0.0
            )
            items.append(
                {
                    "id": _row_val(row, "id"),
                    "dynamic_id": dynamic_id,
                    "content": _snippet(_row_val(row, "content", ""), limit=80),
                    "published_at": published_at,
                    "elapsed": format_relative_elapsed(published_at, now=now_ts, tz_name=tz_name, include_hm=False),
                }
            )
        return items

    def _recent_live_sessions(
        self,
        character_id: str,
        *,
        account_id: str,
        tz_name: str,
        now_ts: float,
        limit: int,
    ) -> list[dict[str, Any]]:
        if not _has_table(self.store, "sessions"):
            return []
        cols = _table_columns(self.store, "sessions")
        clauses: list[str] = []
        params: list[Any] = []
        if character_id and "character_id" in cols:
            clauses.append("character_id = ?")
            params.append(character_id)
        has_events = _has_table(self.store, "events")
        live_account = (
            "COALESCE(json_extract(e.payload, '$.metadata._live_account'), json_extract(e.payload, '$.account_id'), '')"
        )
        if has_events:
            clauses.append(
                "(NOT EXISTS (SELECT 1 FROM events e WHERE e.session_id=sessions.id) OR "
                f"EXISTS (SELECT 1 FROM events e WHERE e.session_id=sessions.id AND {live_account}=?))"
            )
            params.append(account_id)
        order_col = "started_at" if "started_at" in cols else "rowid"
        where = _as_of(clauses, params, order_col, now_ts)
        rows = self.store.all(
            f"SELECT * FROM sessions {where}ORDER BY {order_col} DESC LIMIT ?",
            (*params, max(1, int(limit))),
        )
        has_jobs = _has_table(self.store, "jobs")
        items: list[dict[str, Any]] = []
        for row in rows:
            sid = str(_row_val(row, "id", "") or "")
            started_at = float(_row_val(row, "started_at", 0.0) or 0.0)
            completed_turns = 0
            last_activity_at = started_at
            if has_jobs and has_events and sid:
                stat = self.store.one(
                    "SELECT COUNT(*) AS cnt, MAX(j.updated_at) AS last_at FROM jobs j JOIN events e ON e.id=j.event_id "
                    f"WHERE j.session_id=? AND j.updated_at <= ? AND {live_account}=? AND {public_playback_sql()}",
                    (sid, now_ts, account_id),
                )
                if stat:
                    completed_turns = int(_row_val(stat, "cnt", 0) or 0)
                    last_at = _row_val(stat, "last_at", None)
                    if last_at:
                        last_activity_at = max(last_activity_at, float(last_at))
            items.append(
                {
                    "session_id": sid,
                    "started_at": started_at,
                    "last_activity_at": last_activity_at,
                    "completed_turns": completed_turns,
                    "summary": _snippet(_row_val(row, "summary", ""), limit=80),
                    "elapsed": format_relative_elapsed(
                        last_activity_at, now=now_ts, tz_name=tz_name, include_hm=False
                    ),
                }
            )
        return items

    def _recent_game_milestones(
        self,
        character_id: str,
        *,
        scope: str = "public",
        account_id: str,
        tz_name: str,
        now_ts: float,
        limit: int,
    ) -> list[dict[str, Any]]:
        if not _has_table(self.store, "game_milestones"):
            return []
        cols = _table_columns(self.store, "game_milestones")
        clauses: list[str] = []
        params: list[Any] = []
        if scope == "public" and "scope" in cols:
            clauses.append("(scope = 'public' OR scope = '')")
        if "milestone_key" in cols:
            clauses.append("milestone_key != '__active_goal__'")
        if "kind" in cols:
            clauses.append("kind != 'goal'")
        if "status" in cols:
            clauses.append("status IN ('achieved','confirmed','completed','active','published')")
        if character_id and "character_id" in cols:
            clauses.append("(character_id = ? OR character_id = '')")
            params.append(character_id)
        if "account_id" in cols:
            clauses.append("(account_id = ? OR account_id = '')")
            params.append(account_id)
        ts_col = next((c for c in ("updated_at", "created_at", "recorded_at", "at") if c in cols), "rowid")
        where = _as_of(clauses, params, ts_col, now_ts)
        rows = self.store.all(
            f"SELECT * FROM game_milestones {where}ORDER BY {ts_col} DESC LIMIT ?",
            (*params, max(1, int(limit))),
        )
        items: list[dict[str, Any]] = []
        for row in rows:
            ts_val = float(_row_val(row, ts_col, 0.0) or 0.0) if ts_col != "rowid" else 0.0
            summary = next(
                (
                    _snippet(_row_val(row, c, ""), limit=80)
                    for c in ("summary", "milestone", "description", "title", "content", "text")
                    if c in cols and str(_row_val(row, c, "") or "").strip()
                ),
                "",
            )
            game = next(
                (
                    str(_row_val(row, c, "") or "").strip()
                    for c in ("game_name", "game_id", "game", "kind")
                    if c in cols and str(_row_val(row, c, "") or "").strip()
                ),
                "",
            )
            if not summary and not game:
                continue
            items.append(
                {
                    "game": game,
                    "summary": summary,
                    "recorded_at": ts_val,
                    "elapsed": format_relative_elapsed(ts_val, now=now_ts, tz_name=tz_name, include_hm=False),
                }
            )
        return items

    def _owner_active_goals(
        self,
        character_id: str,
        *,
        account_id: str,
        tz_name: str,
        now_ts: float,
        limit: int,
    ) -> list[dict[str, Any]]:
        if not _has_table(self.store, "always_on_goals"):
            return []
        cols = _table_columns(self.store, "always_on_goals")
        clauses: list[str] = []
        params: list[Any] = []
        if "status" in cols:
            clauses.append("status IN ('active', 'waiting_approval', 'paused')")
        if character_id and "character_id" in cols:
            clauses.append("character_id = ?")
            params.append(character_id)
        if "account_id" in cols:
            clauses.append("account_id = ?")
            params.append(account_id)
        ts_col = next((c for c in ("updated_at", "created_at") if c in cols), "rowid")
        where = _as_of(clauses, params, ts_col, now_ts)
        rows = self.store.all(
            f"SELECT * FROM always_on_goals {where}ORDER BY {ts_col} DESC LIMIT ?",
            (*params, max(1, int(limit))),
        )
        items: list[dict[str, Any]] = []
        for row in rows:
            title = next(
                (
                    _snippet(_row_val(row, c, ""), limit=60)
                    for c in ("title", "goal", "name", "description", "summary")
                    if c in cols and str(_row_val(row, c, "") or "").strip()
                ),
                "",
            )
            if not title:
                continue
            updated_at = float(_row_val(row, ts_col, 0.0) or 0.0) if ts_col != "rowid" else 0.0
            items.append(
                {
                    "id": str(_row_val(row, "id", "") or ""),
                    "title": title,
                    "domain": str(_row_val(row, "domain", "general") or "general"),
                    "status": str(_row_val(row, "status", "active") or "active"),
                    "updated_at": updated_at,
                    "elapsed": format_relative_elapsed(updated_at, now=now_ts, tz_name=tz_name, include_hm=False),
                }
            )
        return items

    def snapshot(
        self,
        character_id: str,
        *,
        scope: str = "public",
        account_id: str = "",
        tz_name: str = "Asia/Taipei",
        now: float | None = None,
        limit: int = 3,
    ) -> dict[str, Any]:
        """Build a factual activity snapshot strictly isolated by ``scope`` (``owner`` vs ``public``)."""
        resolved_scope = parse_memory_scope(scope).value
        zone, resolved_tz = safe_zone(tz_name)
        now_ts = time.time() if now is None else float(now)
        dt = datetime.fromtimestamp(now_ts, zone)
        period_label, _ = coarse_period_for_hour(dt.hour)

        watches = (
            self._recent_watches(character_id, account_id=account_id, tz_name=resolved_tz, now_ts=now_ts, limit=limit)
            if self.store is not None
            else []
        )
        dynamics = (
            self._recent_dynamics(character_id, account_id=account_id, tz_name=resolved_tz, now_ts=now_ts, limit=limit)
            if self.store is not None
            else []
        )
        live_sessions = (
            self._recent_live_sessions(character_id, account_id=account_id, tz_name=resolved_tz, now_ts=now_ts, limit=limit)
            if self.store is not None
            else []
        )
        game_milestones = (
            self._recent_game_milestones(
                character_id,
                scope=resolved_scope,
                account_id=account_id,
                tz_name=resolved_tz,
                now_ts=now_ts,
                limit=limit,
            )
            if self.store is not None
            else []
        )
        # Strict owner vs public isolation: always_on_goals is NEVER queried or surfaced in public scope.
        active_goals = (
            self._owner_active_goals(
                character_id, account_id=account_id, tz_name=resolved_tz, now_ts=now_ts, limit=limit
            )
            if (self.store is not None and resolved_scope == "owner")
            else []
        )

        lines: list[str] = []
        if watches:
            w = watches[0]
            when = f"（{w['elapsed']}）" if w.get("elapsed") else ""
            lines.append(f"- 最近完整观看：《{w['title']}》({w['bvid']}){when}")
        if dynamics:
            d = dynamics[0]
            if d.get("elapsed"):
                lines.append(f"- 最近发布动态：{d['elapsed']}")
        if live_sessions:
            lv = live_sessions[0]
            when = lv.get("elapsed") or ""
            turns_note = f"已播 {lv['completed_turns']} 轮" if lv.get("completed_turns") else "已记录开播"
            when_note = f"{when}，" if when else ""
            lines.append(f"- 最近直播：{when_note}{turns_note}")
        if game_milestones:
            gm = game_milestones[0]
            game_prefix = f"[{gm['game']}] " if gm.get("game") else ""
            when = f"（{gm['elapsed']}）" if gm.get("elapsed") else ""
            lines.append(f"- 最近游戏进度：{game_prefix}{gm['summary']}{when}")
        if resolved_scope == "owner" and active_goals:
            goal_bits = [f"[{g['status']}] {g['title']}" for g in active_goals[:limit]]
            lines.append(f"- 当前持续目标：{'；'.join(goal_bits)}")

        summary = f"[近期真实活动状态（{period_label}）]\n" + "\n".join(lines) if lines else ""
        return {
            "character_id": str(character_id),
            "account_id": str(account_id),
            "scope": resolved_scope,
            "timezone": resolved_tz,
            "period": period_label,
            "recent_watches": watches,
            "recent_dynamics": dynamics,
            "recent_live_sessions": live_sessions,
            "game_milestones": game_milestones,
            "active_goals": active_goals,
            "summary": summary,
            "generated_at": now_ts,
        }

    def prompt_summary(
        self,
        character_id: str,
        *,
        scope: str = "public",
        account_id: str = "",
        tz_name: str = "Asia/Taipei",
        now: float | None = None,
        limit: int = 3,
    ) -> str:
        """Return concise factual prompt summary (coarse period only, NO minute clock) or ``""``."""
        return self.snapshot(
            character_id,
            scope=scope,
            account_id=account_id,
            tz_name=tz_name,
            now=now,
            limit=limit,
        )["summary"]


__all__ = ["AlwaysOnActivityService"]
