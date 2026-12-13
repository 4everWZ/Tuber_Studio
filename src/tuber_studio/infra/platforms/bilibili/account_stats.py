"""SQLite-backed Bilibili account stats snapshots and delta computation."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from typing import Any

import httpx

from .account import PROFILE_CACHE_KEY
from .browsing import BrowsingAdapter
from .client import PlatformReadError

_EMPTY_DELTAS = {
    "follower_24h": None,
    "follower_7d": None,
    "likes_24h": None,
    "views_24h": None,
    "top_growing_work": None,
}


def _safe_json(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, str) and raw:
        try:
            parsed = json.loads(raw)
        except ValueError:
            return default
        if type(parsed) is type(default):
            return parsed
    return default


def _int_or_none(value: Any) -> int | None:
    return int(value) if type(value) is int else None


def _adapter_is_open(adapter: Any) -> bool:
    return (
        adapter is not None
        and hasattr(adapter, "account_stats")
        and not bool(getattr(getattr(adapter, "client", None), "is_closed", False))
    )


def _compute_top_growing_work(
    latest_uploads: list[dict[str, Any]],
    baseline_uploads: list[dict[str, Any]] | None,
) -> dict[str, Any] | None:
    if not latest_uploads:
        return None
    if not baseline_uploads:
        return None
    base_by_bvid = {
        str(row.get("bvid")): row
        for row in baseline_uploads
        if isinstance(row, dict) and row.get("bvid")
    }
    best: dict[str, Any] | None = None
    best_key = (-1, -1, -1)
    for row in latest_uploads:
        if not isinstance(row, dict) or not row.get("bvid"):
            continue
        bvid = str(row["bvid"])
        cur_view = int(row.get("view") or 0)
        cur_like = int(row.get("like") or 0)
        prev = base_by_bvid.get(bvid)
        if prev is None:
            continue
        prev_view = int(prev.get("view") or 0)
        prev_like = int(prev.get("like") or 0)
        view_delta = cur_view - prev_view
        like_delta = cur_like - prev_like
        key = (view_delta, like_delta, cur_view)
        if key > best_key:
            best_key = key
            best = {
                "bvid": bvid,
                "title": str(row.get("title") or ""),
                "view": cur_view,
                "view_delta": view_delta,
                "like": cur_like,
                "like_delta": like_delta,
            }
    return best


class AccountStatusService:
    """Persistent snapshot store and single-turn query facade for account stats."""

    def __init__(
        self,
        store: Any,
        account: Any = None,
        *,
        browsing_provider: Callable[[], Any] | None = None,
    ):
        self.store = store
        self._account_ref = account
        self._browsing_provider = browsing_provider
        self._sync_lock = asyncio.Lock()
        store.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS account_stat_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL,
                captured_at REAL NOT NULL,
                follower INTEGER NOT NULL DEFAULT 0,
                following INTEGER NOT NULL DEFAULT 0,
                archive_views INTEGER,
                total_likes INTEGER,
                article_views INTEGER,
                unread_json TEXT NOT NULL DEFAULT '{}',
                recent_uploads_json TEXT NOT NULL DEFAULT '[]',
                payload_json TEXT NOT NULL DEFAULT '{}',
                partial INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_account_stat_snapshots_acct_ts
            ON account_stat_snapshots (account_id, captured_at DESC, id DESC);
            """
        )

    def _account(self) -> Any:
        ref = self._account_ref
        return ref() if callable(ref) else ref

    def _resolve_account_id(self, account_id: str | int | None = None, *, query_db: bool = True) -> str | None:
        if account_id is not None and str(account_id).strip():
            return str(account_id).strip()
        account = self._account()
        if account is not None:
            for attr in ("verified_account_id",):
                val = getattr(account, attr, None)
                if val:
                    return str(val).strip()
            creds = getattr(account, "credentials", None)
            if isinstance(creds, dict) and creds.get("uid"):
                return str(creds["uid"]).strip()
            status_fn = getattr(account, "status", None)
            if callable(status_fn):
                status = status_fn()
                profile = status.get("profile") if isinstance(status, dict) else None
                if isinstance(profile, dict) and profile.get("uid"):
                    return str(profile["uid"]).strip()
        cached_profile = self.store.get(PROFILE_CACHE_KEY, {})
        if isinstance(cached_profile, dict):
            profile = cached_profile.get("profile")
            if isinstance(profile, dict) and profile.get("uid"):
                return str(profile["uid"]).strip()
        if not query_db:
            return None
        row = self.store.one(
            "SELECT account_id FROM account_stat_snapshots ORDER BY captured_at DESC, id DESC LIMIT 1"
        )
        return str(row["account_id"]) if row and row["account_id"] else None

    def _resolve_adapter_pair(self) -> tuple[Any, bool]:
        account = self._account()
        account_adapter = getattr(account, "adapter", None) if account is not None else None
        account_adapter_open = _adapter_is_open(account_adapter)
        creds = getattr(account, "credentials", None) if account is not None else None
        if self._browsing_provider is not None:
            browsing = self._browsing_provider()
            adapter = getattr(browsing, "adapter", None)
            if _adapter_is_open(adapter):
                stale_sessdata = (
                    isinstance(adapter, BrowsingAdapter)
                    and account_adapter_open
                    and isinstance(creds, dict)
                    and getattr(adapter, "_sessdata", None) != str(creds.get("sessdata") or "")
                )
                if not stale_sessdata:
                    return adapter, False
        if account_adapter_open:
            return account_adapter, False
        if isinstance(creds, dict) and creds.get("sessdata"):
            return BrowsingAdapter(creds), True
        return None, False

    def _resolve_adapter(self) -> Any:
        return self._resolve_adapter_pair()[0]

    def _row_to_snapshot(self, row: Any) -> dict[str, Any]:
        payload = _safe_json(row["payload_json"], {})
        unread = _safe_json(row["unread_json"], {})
        recent_uploads = _safe_json(row["recent_uploads_json"], [])
        partial_reasons = payload.get("partial_reasons")
        if not isinstance(partial_reasons, list):
            partial_reasons = []
        return {
            "account_id": str(row["account_id"]),
            "captured_at": float(row["captured_at"]),
            "follower": int(row["follower"]),
            "following": int(row["following"]),
            "archive_views": _int_or_none(row["archive_views"]),
            "total_likes": _int_or_none(row["total_likes"]),
            "article_views": _int_or_none(row["article_views"]),
            "unread": unread,
            "recent_uploads": recent_uploads,
            "partial": bool(row["partial"]),
            "partial_reasons": partial_reasons,
        }

    def _baseline_row(self, account_id: str, cutoff_ts: float, *, tolerance: float = 60.0) -> dict[str, Any] | None:
        row = self.store.one(
            "SELECT account_id, captured_at, follower, following, archive_views, total_likes, "
            "article_views, unread_json, recent_uploads_json, payload_json, partial "
            "FROM account_stat_snapshots "
            "WHERE account_id=? AND captured_at <= ? "
            "ORDER BY captured_at DESC, id DESC LIMIT 1",
            (account_id, cutoff_ts + tolerance),
        )
        return self._row_to_snapshot(row) if row else None

    def cached(self, account_id: str | int | None = None) -> dict[str, Any]:
        """Read latest stored snapshot and deltas synchronously with zero network I/O."""
        uid = self._resolve_account_id(account_id, query_db=False)
        if uid:
            row = self.store.one(
                "SELECT account_id, captured_at, follower, following, archive_views, total_likes, "
                "article_views, unread_json, recent_uploads_json, payload_json, partial "
                "FROM account_stat_snapshots WHERE account_id=? ORDER BY captured_at DESC, id DESC LIMIT 1",
                (uid,),
            )
        else:
            row = self.store.one(
                "SELECT account_id, captured_at, follower, following, archive_views, total_likes, "
                "article_views, unread_json, recent_uploads_json, payload_json, partial "
                "FROM account_stat_snapshots ORDER BY captured_at DESC, id DESC LIMIT 1"
            )
        if not row:
            return {
                "available": False,
                "account_id": uid,
                "follower": None,
                "following": None,
                "archive_views": None,
                "total_likes": None,
                "article_views": None,
                "unread": {},
                "recent_uploads": [],
                "deltas": dict(_EMPTY_DELTAS),
                "stale": True,
                "stale_reason": "no_snapshot",
                "partial": False,
                "partial_reasons": [],
                "captured_at": None,
                "source": "cache",
            }
        latest = self._row_to_snapshot(row)
        acct = latest["account_id"]
        ts = latest["captured_at"]
        base_24h = self._baseline_row(acct, ts - 86400.0)
        base_7d = self._baseline_row(acct, ts - 7 * 86400.0)
        deltas = {
            "follower_24h": (latest["follower"] - base_24h["follower"]) if base_24h is not None else None,
            "follower_7d": (latest["follower"] - base_7d["follower"]) if base_7d is not None else None,
            "likes_24h": (
                latest["total_likes"] - base_24h["total_likes"]
                if base_24h is not None
                and latest["total_likes"] is not None
                and base_24h["total_likes"] is not None
                else None
            ),
            "views_24h": (
                latest["archive_views"] - base_24h["archive_views"]
                if base_24h is not None
                and latest["archive_views"] is not None
                and base_24h["archive_views"] is not None
                else None
            ),
            "top_growing_work": _compute_top_growing_work(
                latest["recent_uploads"],
                base_24h["recent_uploads"] if base_24h is not None else None,
            ),
        }
        return {
            "available": True,
            **latest,
            "deltas": deltas,
            "stale": False,
            "stale_reason": None,
            "source": "cache",
        }

    def record_snapshot(self, stats: dict[str, Any]) -> dict[str, Any]:
        uid = str(stats.get("account_id") or "").strip()
        if not uid:
            raise ValueError("account_stat_snapshots 需要有效的 account_id")
        captured_at = float(stats.get("captured_at") or time.time())
        follower = int(stats.get("follower") or 0)
        following = int(stats.get("following") or 0)
        archive_views = _int_or_none(stats.get("archive_views"))
        total_likes = _int_or_none(stats.get("total_likes"))
        article_views = _int_or_none(stats.get("article_views"))
        unread = stats.get("unread") if isinstance(stats.get("unread"), dict) else {}
        recent_uploads = stats.get("recent_uploads") if isinstance(stats.get("recent_uploads"), list) else []
        partial = bool(stats.get("partial"))
        partial_reasons = stats.get("partial_reasons") if isinstance(stats.get("partial_reasons"), list) else []
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO account_stat_snapshots("
                "account_id, captured_at, follower, following, archive_views, total_likes, article_views, "
                "unread_json, recent_uploads_json, payload_json, partial"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    uid,
                    captured_at,
                    follower,
                    following,
                    archive_views,
                    total_likes,
                    article_views,
                    json.dumps(unread, ensure_ascii=False),
                    json.dumps(recent_uploads, ensure_ascii=False),
                    json.dumps({"partial_reasons": partial_reasons}, ensure_ascii=False),
                    int(partial),
                ),
            )
        return self.cached(uid)

    async def query(
        self,
        account_id: str | int | None = None,
        *,
        force_refresh: bool = False,
        cache_only: bool = False,
        ttl_seconds: int = 300,
    ) -> dict[str, Any]:
        cached = self.cached(account_id)
        if cache_only:
            return cached
        if (
            not force_refresh
            and cached["available"]
            and cached["captured_at"] is not None
            and (time.time() - float(cached["captured_at"])) <= ttl_seconds
        ):
            return {**cached, "stale": False, "stale_reason": None, "source": "cache"}

        async with self._sync_lock:
            cached = self.cached(account_id)
            if (
                not force_refresh
                and cached["available"]
                and cached["captured_at"] is not None
                and (time.time() - float(cached["captured_at"])) <= ttl_seconds
            ):
                return {**cached, "stale": False, "stale_reason": None, "source": "cache"}

            adapter, owns_adapter = self._resolve_adapter_pair()
            if adapter is None:
                return {
                    **cached,
                    "stale": True,
                    "stale_reason": "platform_adapter_unavailable",
                    "source": "cache_fallback" if cached["available"] else "cache",
                }
            try:
                live_stats = await adapter.account_stats(account_id)
            except (PlatformReadError, httpx.HTTPError, ValueError, RuntimeError) as error:
                return {
                    **cached,
                    "stale": True,
                    "stale_reason": str(error),
                    "source": "cache_fallback" if cached["available"] else "cache",
                }
            finally:
                if owns_adapter and hasattr(adapter, "close"):
                    await adapter.close()
            stored = self.record_snapshot(live_stats)
            return {**stored, "stale": False, "stale_reason": None, "source": "live"}
