"""SQLite-backed Bilibili social graph cache (followings, special followings, followers)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterable
from typing import Any

import httpx

from .client import PlatformReadError

_VALID_RELATIONS = frozenset({"following", "follower", "mutual", "special"})


class SocialGraphStore:
    """Durable per-account social relationship cache with stale-tolerating sync."""

    def __init__(self, store):
        self.store = store
        self._sync_lock = asyncio.Lock()
        store.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS bilibili_social_graph(
                account_id TEXT NOT NULL,
                uid TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                following INTEGER NOT NULL DEFAULT 0,
                follower INTEGER NOT NULL DEFAULT 0,
                mutual INTEGER NOT NULL DEFAULT 0,
                special INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL,
                PRIMARY KEY(account_id, uid)
            );
            CREATE TABLE IF NOT EXISTS bilibili_social_sync_meta(
                account_id TEXT PRIMARY KEY,
                last_synced_at REAL,
                last_attempt_at REAL,
                last_error TEXT,
                following_count INTEGER NOT NULL DEFAULT 0,
                special_count INTEGER NOT NULL DEFAULT 0,
                follower_count INTEGER NOT NULL DEFAULT 0
            );
            """
        )

    def lookup(self, account_id: str | int | None, uid: str | int | None) -> dict[str, Any] | None:
        acc = str(account_id or "").strip()
        target = str(uid or "").strip()
        if not acc or not target:
            return None
        row = self.store.one(
            "SELECT account_id,uid,name,following,follower,mutual,special,updated_at "
            "FROM bilibili_social_graph WHERE account_id=? AND uid=?",
            (acc, target),
        )
        if not row:
            return None
        return {
            "account_id": str(row["account_id"]),
            "uid": str(row["uid"]),
            "name": str(row["name"] or ""),
            "following": bool(row["following"]),
            "follower": bool(row["follower"]),
            "mutual": bool(row["mutual"]),
            "special": bool(row["special"]),
            "updated_at": float(row["updated_at"]),
        }

    def _upsert_rows_locked(
        self,
        account_id: str,
        relations: Iterable[dict[str, Any]],
        *,
        now: float,
    ) -> int:
        count = 0
        for item in relations:
            if not isinstance(item, dict):
                continue
            uid = str(item.get("uid") or item.get("mid") or "").strip()
            if not uid:
                continue
            existing = self.store.db.execute(
                "SELECT name,following,follower,mutual,special FROM bilibili_social_graph "
                "WHERE account_id=? AND uid=?",
                (account_id, uid),
            ).fetchone()
            prev = dict(existing) if existing else {}
            name = str(item.get("name") or item.get("uname") or prev.get("name") or "").strip()
            following = bool(item["following"]) if "following" in item else bool(prev.get("following", 0))
            follower = bool(item["follower"]) if "follower" in item else bool(prev.get("follower", 0))
            special = bool(item["special"]) if "special" in item else bool(prev.get("special", 0))
            if special:
                following = True
            if "mutual" in item:
                mutual = bool(item["mutual"])
            else:
                mutual = bool(prev.get("mutual", 0)) or (following and follower)
            if mutual:
                following = True
                follower = True
            self.store.db.execute(
                "INSERT INTO bilibili_social_graph(account_id,uid,name,following,follower,mutual,special,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(account_id,uid) DO UPDATE SET "
                "name=excluded.name,following=excluded.following,follower=excluded.follower,"
                "mutual=excluded.mutual,special=excluded.special,updated_at=excluded.updated_at",
                (account_id, uid, name, int(following), int(follower), int(mutual), int(special), now),
            )
            count += 1
        return count

    def upsert_relations(self, account_id: str | int, relations: Iterable[dict[str, Any]]) -> int:
        acc = str(account_id or "").strip()
        if not acc:
            raise ValueError("social_graph 需要有效的 account_id")
        now = time.time()
        with self.store.db:
            return self._upsert_rows_locked(acc, relations, now=now)

    def list_uids(self, account_id: str | int | None, *, relation: str | None = None) -> list[str]:
        acc = str(account_id or "").strip()
        if not acc:
            return []
        if relation is not None and relation not in _VALID_RELATIONS:
            raise ValueError(f"不支持的关系类型: {relation}")
        where = "account_id=?"
        if relation is not None:
            where += f" AND {relation}=1"
        rows = self.store.all(f"SELECT uid FROM bilibili_social_graph WHERE {where} ORDER BY uid", (acc,))
        return [str(row["uid"]) for row in rows]

    def meta(self, account_id: str | int | None) -> dict[str, Any] | None:
        acc = str(account_id or "").strip()
        if not acc:
            return None
        row = self.store.one("SELECT * FROM bilibili_social_sync_meta WHERE account_id=?", (acc,))
        return dict(row) if row else None

    def is_stale(self, account_id: str | int | None, ttl_seconds: float = 1800) -> bool:
        acc = str(account_id or "").strip()
        if not acc:
            return False
        row = self.store.one(
            "SELECT last_synced_at FROM bilibili_social_sync_meta WHERE account_id=?", (acc,)
        )
        if not row or row["last_synced_at"] is None:
            return True
        return (time.time() - float(row["last_synced_at"])) >= max(0.0, float(ttl_seconds))

    @staticmethod
    async def _collect_pages(fetcher, max_pages: int) -> tuple[list[dict[str, Any]], bool]:
        items: list[dict[str, Any]] = []
        complete = False
        for page in range(1, max(1, int(max_pages)) + 1):
            res = await fetcher(page)
            page_items = (res or {}).get("items") or []
            items.extend(page_items)
            if not (res or {}).get("has_more"):
                complete = True
                break
        return items, complete

    def _record_sync_error(self, account_id: str, error_text: str, now: float) -> None:
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO bilibili_social_sync_meta(account_id,last_attempt_at,last_error) VALUES(?,?,?) "
                "ON CONFLICT(account_id) DO UPDATE SET "
                "last_attempt_at=excluded.last_attempt_at,last_error=excluded.last_error",
                (account_id, now, error_text[:300]),
            )

    async def sync_if_stale(
        self,
        adapter: Any,
        account_id: str | int | None,
        ttl_seconds: float = 1800,
        max_pages: int = 5,
        force: bool = False,
    ) -> dict[str, Any]:
        acc = str(account_id or "").strip()
        if not acc or adapter is None:
            return {"synced": False, "stale": False, "last_error": None}
        async with self._sync_lock:
            if not force and not self.is_stale(acc, ttl_seconds=ttl_seconds):
                meta = self.meta(acc) or {}
                return {
                    "synced": False,
                    "stale": False,
                    "cached": True,
                    "last_error": meta.get("last_error"),
                }

            followings_fn = getattr(adapter, "followings", None)
            special_fn = getattr(adapter, "special_followings", None)
            followers_fn = getattr(adapter, "followers", None)
            if not any(callable(fn) for fn in (followings_fn, special_fn, followers_fn)):
                return {"synced": False, "stale": True, "unsupported": True, "last_error": None}

            now = time.time()
            merged: dict[str, dict[str, Any]] = {}
            completed_flags: dict[str, set[str]] = {}

            def merge_entry(raw: dict[str, Any], *, flag: str) -> None:
                uid = str(raw.get("uid") or "").strip()
                if not uid:
                    return
                entry = merged.setdefault(uid, {"uid": uid, "name": str(raw.get("name") or "").strip()})
                if raw.get("name") and not entry["name"]:
                    entry["name"] = str(raw["name"]).strip()
                if flag == "following" or raw.get("following"):
                    entry["following"] = True
                if flag == "follower" or raw.get("follower"):
                    entry["follower"] = True
                if flag == "special" or raw.get("special"):
                    entry["special"] = True
                    entry["following"] = True
                if raw.get("mutual"):
                    entry["mutual"] = True
                    entry["following"] = True
                    entry["follower"] = True

            try:
                if callable(followings_fn):
                    rows, complete = await self._collect_pages(
                        lambda p: followings_fn(acc, page=p, limit=50), max_pages
                    )
                    for row in rows:
                        merge_entry(row, flag="following")
                    if complete:
                        completed_flags["following"] = {str(r["uid"]) for r in rows if r.get("uid")}
                if callable(special_fn):
                    rows, complete = await self._collect_pages(
                        lambda p: special_fn(page=p, limit=50), max_pages
                    )
                    for row in rows:
                        merge_entry(row, flag="special")
                    if complete:
                        completed_flags["special"] = {str(r["uid"]) for r in rows if r.get("uid")}
                if callable(followers_fn):
                    rows, complete = await self._collect_pages(
                        lambda p: followers_fn(acc, page=p, limit=50), max_pages
                    )
                    for row in rows:
                        merge_entry(row, flag="follower")
                    if complete:
                        completed_flags["follower"] = {str(r["uid"]) for r in rows if r.get("uid")}
            except (PlatformReadError, httpx.HTTPError, ValueError, TimeoutError) as error:
                message = str(error) or type(error).__name__
                self._record_sync_error(acc, message, now)
                return {
                    "synced": False,
                    "stale": True,
                    "retained_cache": True,
                    "last_error": message,
                }

            with self.store.db:
                for flag, seen_uids in completed_flags.items():
                    if not seen_uids:
                        self.store.db.execute(
                            f"UPDATE bilibili_social_graph SET {flag}=0,mutual=CASE WHEN ? IN ('following','follower') THEN 0 ELSE mutual END,updated_at=? WHERE account_id=?",
                            (flag, now, acc),
                        )
                    else:
                        placeholders = ",".join("?" for _ in seen_uids)
                        self.store.db.execute(
                            f"UPDATE bilibili_social_graph SET {flag}=0,mutual=CASE WHEN ? IN ('following','follower') THEN 0 ELSE mutual END,updated_at=? "
                            f"WHERE account_id=? AND uid NOT IN ({placeholders})",
                            (flag, now, acc, *sorted(seen_uids)),
                        )
                self._upsert_rows_locked(acc, merged.values(), now=now)
                counts = self.store.db.execute(
                    "SELECT COALESCE(SUM(following),0) AS f_cnt, COALESCE(SUM(special),0) AS s_cnt, "
                    "COALESCE(SUM(follower),0) AS fl_cnt FROM bilibili_social_graph WHERE account_id=?",
                    (acc,),
                ).fetchone()
                f_cnt = int(counts["f_cnt"] or 0)
                s_cnt = int(counts["s_cnt"] or 0)
                fl_cnt = int(counts["fl_cnt"] or 0)
                self.store.db.execute(
                    "INSERT INTO bilibili_social_sync_meta(account_id,last_synced_at,last_attempt_at,last_error,following_count,special_count,follower_count) "
                    "VALUES(?,?,?,NULL,?,?,?) "
                    "ON CONFLICT(account_id) DO UPDATE SET "
                    "last_synced_at=excluded.last_synced_at,last_attempt_at=excluded.last_attempt_at,"
                    "last_error=NULL,following_count=excluded.following_count,"
                    "special_count=excluded.special_count,follower_count=excluded.follower_count",
                    (acc, now, now, f_cnt, s_cnt, fl_cnt),
                )
            return {
                "synced": True,
                "stale": False,
                "account_id": acc,
                "following_count": f_cnt,
                "special_count": s_cnt,
                "follower_count": fl_cnt,
                "last_error": None,
            }
