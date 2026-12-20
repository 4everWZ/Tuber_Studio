"""Character fiction, kept apart from verified activities and delivery receipts.

The caller owns scheduling and authorization. This module does not start a loop.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import Field

from ...core.models import StrictModel
from ...core.time import coarse_period_for_hour
from .saved_visibility import legacy_private_exposure, public_saved_source_current

# Hong Kong Observatory conversion tables, interpreted in UTC+08 civil time.
_WINTER_SOLSTICE = {2026: 22, 2027: 22, 2028: 21, 2029: 21}
_HKO = "https://www.hko.gov.hk/en/gts/time/calendar/pdf/files/{year}e.pdf"


def life_window(now: datetime, timezone: str) -> tuple[str, str]:
    if now.tzinfo is None:
        raise ValueError("生活时段需要带时区的时间。")
    local = now.astimezone(ZoneInfo(timezone))
    _, beat = coarse_period_for_hour(local.hour)
    day = local.date() - timedelta(days=1) if local.hour < 5 else local.date()
    return day.isoformat(), beat


def calendar_opportunities(now: datetime, timezone: str) -> list[dict[str, str]]:
    if now.tzinfo is None:
        raise ValueError("日历需要带时区的时间。")
    local = now.astimezone(ZoneInfo(timezone))
    opportunities = []
    if local.month == 12 and local.day == 25:
        opportunities.append({"id": f"christmas:{local.year}", "title": "圣诞节",
                              "date": local.date().isoformat(),
                              "source": "https://www.loc.gov/item/today-in-history/december-25/"})
    if (local.utcoffset() == timedelta(hours=8) and local.month == 12
            and _WINTER_SOLSTICE.get(local.year) == local.day):
        opportunities.append({"id": f"winter_solstice:{local.year}", "title": "冬至",
                              "date": local.date().isoformat(), "source": _HKO.format(year=local.year)})
    return opportunities


class LifeProposal(StrictModel):
    """One fictional occurrence, or an intentionally uneventful window."""

    event: str = Field(default="", max_length=1000)
    next_intent: str = Field(default="", max_length=1000)


class LifeSource(StrictModel):
    id: str = Field(min_length=1, max_length=256)
    text: str = Field(min_length=1, max_length=2000)
    scope: Literal["owner", "public"]


class FictionalLifeService:
    def __init__(self, store, *, calendar=calendar_opportunities):
        self.store = store
        self.calendar = calendar
        self._locks: dict[tuple[str, str, str, str], asyncio.Lock] = {}
        store.db.executescript("""
            CREATE TABLE IF NOT EXISTS fictional_life_windows(
                account_id TEXT NOT NULL, character_id TEXT NOT NULL, day TEXT NOT NULL,
                beat TEXT NOT NULL, character_version INTEGER NOT NULL, timezone TEXT NOT NULL,
                event_id TEXT, next_intent TEXT NOT NULL, created_at REAL NOT NULL,
                owner_tainted INTEGER NOT NULL DEFAULT 0, dependencies TEXT NOT NULL DEFAULT '[]',
                PRIMARY KEY(account_id, character_id, day, beat));
            CREATE TABLE IF NOT EXISTS fictional_life_events(
                id TEXT PRIMARY KEY, account_id TEXT NOT NULL, character_id TEXT NOT NULL,
                character_version INTEGER NOT NULL, text TEXT NOT NULL, observed_at REAL NOT NULL,
                source_json TEXT NOT NULL, public_allowed INTEGER NOT NULL DEFAULT 0,
                archived INTEGER NOT NULL DEFAULT 0, revision INTEGER NOT NULL DEFAULT 1);
        """)
        if "owner_tainted" not in {row[1] for row in store.db.execute("PRAGMA table_info(fictional_life_windows)")}:
            store.execute("ALTER TABLE fictional_life_windows ADD COLUMN owner_tainted INTEGER NOT NULL DEFAULT 1")
        if "dependencies" not in {row[1] for row in store.db.execute("PRAGMA table_info(fictional_life_windows)")}:
            store.execute("ALTER TABLE fictional_life_windows ADD COLUMN dependencies TEXT NOT NULL DEFAULT '[]'")
        if "sources" not in {row[1] for row in store.db.execute("PRAGMA table_info(fictional_life_windows)")}:
            store.execute("ALTER TABLE fictional_life_windows ADD COLUMN sources TEXT")

    def _source_current(self, source: dict[str, Any], account_id: str, character_id: str) -> bool:
        identity = str(source.get("id") or "")
        try:
            if identity.startswith("public_memory:"):
                return public_saved_source_current(self.store, identity[14:], character_id, source.get("text"))
            if identity.startswith("watched_video:"):
                history = getattr(self.store, "watch_history", None)
                return bool(history and history.progress(account_id=account_id, character_id=character_id,
                                                         bvid=identity[14:], complete=True, limit=1))
            if identity.startswith("dynamic:"):
                row = self.store.one("SELECT 1 FROM dynamic_posts WHERE id=? AND account_id=? AND character_id=? "
                                     "AND status='published' AND json_extract(receipt,'$.dynamic_id') IS NOT NULL",
                                     (identity[8:], account_id, character_id))
                return bool(row)
            if identity.startswith("game:"):
                game, stamp = identity[5:].rsplit(":", 1)
                row = self.store.one("SELECT 1 FROM game_milestones WHERE game_id=? AND updated_at=? "
                                     "AND (character_id=? OR character_id='') AND (account_id=? OR account_id='') "
                                     "AND (scope='public' OR scope='') "
                                     "AND status IN ('achieved','confirmed','completed','active','published')",
                                     (game, float(stamp), character_id, account_id))
                return bool(row)
        except (ValueError, sqlite3.Error):
            return False
        return False

    def _visible(self, event_id: str, account_id: str, character_id: str, *, public: bool = True) -> bool:
        seen, pending = set(), [event_id]
        while pending:
            identity = pending.pop()
            if identity in seen:
                continue
            seen.add(identity)
            row = self.store.one("SELECT source_json,public_allowed,archived FROM fictional_life_events "
                                 "WHERE id=? AND account_id=? AND character_id=?",
                                 (identity, account_id, character_id))
            if not row or row["archived"] or (public and not row["public_allowed"]):
                return False
            source_data = json.loads(row["source_json"])
            if not self._sources_visible(source_data.get("sources", []), account_id, character_id, public=public):
                return False
            pending.extend(source_data.get("parents", []))
        return True

    def _sources_visible(self, sources, account_id, character_id, *, public):
        return all(self._source_current(source, account_id, character_id) if source.get("scope") == "public"
                   else not public for source in sources)

    def _latest_window(self, account_id: str, character_id: str, *, public: bool):
        rows = self.store.all("SELECT * FROM fictional_life_windows WHERE account_id=? AND character_id=? "
                              "ORDER BY created_at DESC,rowid DESC", (account_id, character_id))
        for row in rows:
            if (public and row["owner_tainted"]) or any(
                not self._visible(parent, account_id, character_id, public=public)
                for parent in json.loads(row["dependencies"])
            ) or (row["event_id"] and not self._visible(row["event_id"], account_id, character_id, public=public)):
                return None
            if row["sources"] is not None:
                if not self._sources_visible(json.loads(row["sources"]), account_id, character_id, public=public):
                    return None
            elif not row["event_id"] and legacy_private_exposure(self.store, character_id, row["created_at"]):
                return None
            return row
        return None

    def latest_intent(self, account_id: str, character_id: str, *, public: bool = False) -> str:
        row = self._latest_window(account_id, character_id, public=public)
        return str(row["next_intent"]) if row else ""

    async def advance(self, *, account_id: str, character: dict[str, Any], now: datetime,
                      timezone: str, generator: Callable, still_authorized: Callable[[], bool],
                      public_allowed: bool = True, sources: tuple[LifeSource, ...] = ()) -> dict[str, Any]:
        """Generate once per window through the caller's existing model lane."""
        character_id = str(character["id"])
        version = int(character["version"])
        day, beat = life_window(now, timezone)
        key = (account_id, character_id, day, beat)
        async with self._locks.setdefault(key, asyncio.Lock()):
            row = self.store.one("SELECT * FROM fictional_life_windows WHERE account_id=? AND character_id=? "
                                 "AND day=? AND beat=?", key)
            if row:
                return dict(row)
            if not still_authorized():
                raise PermissionError("角色生活的执行授权已变化。")
            opportunities = self.calendar(now, timezone)
            source_data = [LifeSource.model_validate(source).model_dump() for source in sources]
            owner_tainted = any(source["scope"] != "public" for source in source_data)
            public_allowed = bool(public_allowed and not owner_tainted)
            if not self._sources_visible(source_data, account_id, character_id, public=public_allowed):
                raise PermissionError("角色生活的真实来源已变化。")
            prior = self._latest_window(account_id, character_id, public=not owner_tainted)
            recent = self.snapshot(account_id=account_id, character_id=character_id, public=not owner_tainted)["events"]
            parents = {item["id"] for item in recent}
            if prior:
                parents.update(json.loads(prior["dependencies"]))
                if prior["event_id"]:
                    parents.add(prior["event_id"])
            material = {"character": character, "day": day, "beat": beat,
                        "previous_intent": str(prior["next_intent"]) if prior else "",
                        "opportunities": opportunities, "sources": source_data,
                        "recent_fiction": recent,
                        "fictional": True}
            proposal = LifeProposal.model_validate(await generator(material))
            if not still_authorized():
                raise PermissionError("角色生活的执行授权已变化。")
            if any(not self._visible(parent, account_id, character_id, public=public_allowed) for parent in parents):
                raise PermissionError("角色生活的来源已撤回。")
            if not self._sources_visible(source_data, account_id, character_id, public=public_allowed):
                raise PermissionError("角色生活的真实来源已变化。")
            event_id = uuid4().hex if proposal.event.strip() else None
            created = now.astimezone(UTC).timestamp()
            try:
                with self.store.db as db:
                    if event_id:
                        db.execute("INSERT INTO fictional_life_events VALUES(?,?,?,?,?,?,?,?,0,1)",
                            (event_id, account_id, character_id, version, proposal.event.strip(), created,
                             json.dumps({"calendar": opportunities, "sources": source_data,
                                         "owner_tainted": owner_tainted, "parents": sorted(parents)}, ensure_ascii=False),
                             int(public_allowed)))
                    db.execute("INSERT INTO fictional_life_windows VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (*key, version, timezone, event_id, proposal.next_intent.strip(), created,
                                int(owner_tainted), json.dumps(sorted(parents)), json.dumps(source_data, ensure_ascii=False)))
            except sqlite3.IntegrityError:
                if not self.store.one("SELECT 1 FROM fictional_life_windows WHERE account_id=? AND character_id=? "
                                      "AND day=? AND beat=?", key):
                    raise
            return dict(self.store.one("SELECT * FROM fictional_life_windows WHERE account_id=? AND character_id=? "
                                       "AND day=? AND beat=?", key))

    def snapshot(self, *, account_id: str, character_id: str, public: bool = False) -> dict[str, Any]:
        rows = self.store.all("SELECT id,text,observed_at,character_version FROM fictional_life_events "
                              "WHERE account_id=? AND character_id=? AND archived=0 " +
                              ("AND public_allowed=1 " if public else "") +
                              "ORDER BY observed_at DESC LIMIT 10", (account_id, character_id))
        return {"fictional": True, "events": [dict(row) for row in rows if
                                               self._visible(row["id"], account_id, character_id, public=public)],
                "next_intent": self.latest_intent(account_id, character_id, public=public)}

    def set_visibility(self, event_id: str, *, account_id: str, character_id: str,
                       public_allowed: bool, archived: bool = False) -> None:
        if type(public_allowed) is not bool or type(archived) is not bool:
            raise ValueError("可见性必须是布尔值。")
        row = self.store.one("SELECT source_json FROM fictional_life_events WHERE id=? AND account_id=? "
                             "AND character_id=?", (event_id, account_id, character_id))
        if row is None:
            raise LookupError("找不到角色生活事件。")
        source_data = json.loads(row["source_json"])
        if public_allowed and any(item.get("scope") != "public" for item in source_data.get("sources", [])):
            raise ValueError("含私有来源的角色故事不能公开。")
        changed = self.store.execute("UPDATE fictional_life_events SET public_allowed=?,archived=?,revision=revision+1 "
                                     "WHERE id=? AND account_id=? AND character_id=?",
                                     (int(public_allowed), int(archived), event_id, account_id, character_id))
        if not changed.rowcount:
            raise LookupError("找不到角色生活事件。")

    def public_sources(self, character_id: str, character_version: int, *, account_id: str,
                       bound_ids=(), material_query=None) -> list[dict[str, Any]]:
        del character_version  # Edits to a card do not erase that character's earlier stories.
        ids = set(bound_ids)
        bound_event_ids = [str(value).removeprefix("fictional_life:") for value in ids
                           if isinstance(value, str) and value.startswith("fictional_life:")]
        if ids and not bound_event_ids:
            return []
        where = ""
        params: tuple[Any, ...] = (account_id, character_id)
        if ids:
            where = " AND id IN (" + ",".join("?" for _ in bound_event_ids) + ")"
            params += tuple(bound_event_ids)
        rows = self.store.all("SELECT * FROM fictional_life_events WHERE account_id=? AND character_id=? "
                              "AND public_allowed=1 AND archived=0" + where +
                              " ORDER BY observed_at DESC" + ("" if ids else " LIMIT 100"), params)
        query = str(material_query or "").strip()
        result = []
        for row in rows:
            if not self._visible(row["id"], account_id, character_id):
                continue
            identity = f"fictional_life:{row['id']}"
            if ids and identity not in ids:
                continue
            if query and query not in row["text"] and identity not in ids:
                continue
            result.append({"id": identity, "type": "fictional_life_event", "fictional": True,
                           "text": row["text"], "observed_at": row["observed_at"],
                           "revision": row["revision"], "character_version": row["character_version"]})
        return result
