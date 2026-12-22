"""Unified Bilibili activity feed collection, 2D event×tier policy routing, and Messages Center view."""

from __future__ import annotations

import inspect
import json
import re
import time
from collections.abc import Callable
from typing import Any, Literal

from ...core.identity import resolve_actor_identity
from ...infra.platforms.bilibili.account import PROFILE_CACHE_KEY
from ..channels.direct_messages.summary import inbound_counts, user_messages
from ..kernel.event_archive import EVENT_SCOPE
from ..kernel.follow_drafts import (
    approve_follow_draft,
    create_follow_draft,
    ensure_follow_drafts_schema,
    get_follow_draft,
    list_follow_drafts,
    reject_follow_draft,
)
from ..kernel.models import BrowsingPolicy
from .inbound import event_generation_diagnostic

ActivityRoute = Literal["archive_only", "pulse_only", "interact"]

_MODERATION_RE = re.compile(r"封禁|限流|违规|下架|警告|锁定|处罚|申诉|禁言|冻结|风控|异常")
_VIEW_MILESTONES: tuple[int, ...] = (100, 1000, 10000, 50000, 100000)
_LIKE_MILESTONES: tuple[int, ...] = (50, 500, 1000, 5000)
_VALID_ROUTES = frozenset({"archive_only", "pulse_only", "interact"})
_KIND_ALIASES = {
    "like": "like_received",
    "system": "system_notice",
    "follower": "new_follower",
    "follow_feed": "follow_update",
}

__all__ = [
    "ActivityFeedCollector",
    "ActivityRoute",
    "approve_follow_draft",
    "create_follow_draft",
    "ensure_activity_feed_schema",
    "get_follow_draft",
    "list_follow_drafts",
    "messages_center_view",
    "reject_follow_draft",
    "resolve_activity_route",
]


def ensure_activity_feed_schema(store: Any) -> None:
    store.db.executescript(
        """
        CREATE TABLE IF NOT EXISTS bilibili_activity_feed (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            source_key TEXT NOT NULL,
            actor_uid TEXT NOT NULL DEFAULT '',
            actor_name TEXT NOT NULL DEFAULT '',
            actor_tier TEXT NOT NULL DEFAULT 'stranger',
            route TEXT NOT NULL DEFAULT 'archive_only',
            title TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            uri TEXT NOT NULL DEFAULT '',
            target_ref TEXT NOT NULL DEFAULT '',
            urgent INTEGER NOT NULL DEFAULT 0,
            payload_json TEXT NOT NULL DEFAULT '{}',
            occurred_at REAL NOT NULL,
            created_at REAL NOT NULL,
            UNIQUE(account_id, kind, source_key)
        );
        CREATE INDEX IF NOT EXISTS idx_activity_feed_acct_ts
        ON bilibili_activity_feed (account_id, occurred_at DESC, id DESC);
        """
    )
    ensure_follow_drafts_schema(store)


def resolve_activity_route(
    kind: str,
    actor_tier: str,
    policy: dict[str, Any] | BrowsingPolicy | None = None,
) -> ActivityRoute:
    """Resolve 2D Event×Tier routing rule without invoking an LLM.

    Note: Bilibili Web APIs do not expose per-user favorite lists, so ``work_milestone``
    always relies on aggregate own-upload stats and defaults to ``pulse_only``.
    """
    cfg = policy.model_dump() if isinstance(policy, BrowsingPolicy) else dict(policy or {})
    routing_cfg = cfg.get("activity_routing")
    override: str | None = None
    if isinstance(routing_cfg, dict):
        kind_map = routing_cfg.get(kind)
        if isinstance(kind_map, dict):
            cand = kind_map.get(actor_tier) or kind_map.get("*")
            if isinstance(cand, str) and cand in _VALID_ROUTES:
                override = cand

    tier = str(actor_tier or "stranger")
    if kind == "follow_update":
        if not bool(cfg.get("follow_feed_enabled", False)):
            return "archive_only"
        if override == "interact":
            return "interact"
        return "pulse_only" if override == "pulse_only" else "archive_only"

    if override is not None:
        return override  # type: ignore[return-value]

    if kind == "like_received":
        return (
            "pulse_only"
            if tier in {"bound_owner", "trusted_circle", "mutual_or_following"}
            else "archive_only"
        )
    if kind == "new_follower":
        return (
            "pulse_only"
            if tier in {"bound_owner", "trusted_circle", "mutual_or_following", "familiar_viewer"}
            else "archive_only"
        )
    if kind == "system_notice":
        return "pulse_only" if tier == "urgent" else "archive_only"
    if kind == "work_milestone":
        return "pulse_only"
    return "archive_only"


def _resolve_actor_tier(
    uid: str | int | None,
    *,
    account_id: str,
    character: dict[str, Any] | None = None,
    trusted: set[str] | frozenset[str] = (),
    social_graph: Any = None,
    relationships: Any = None,
) -> str:
    clean_uid = str(uid or "").strip()
    if not clean_uid:
        return "stranger"
    social_rel = (
        social_graph.lookup(account_id, clean_uid)
        if social_graph is not None and hasattr(social_graph, "lookup")
        else None
    )
    rel_view = None
    if relationships is not None and hasattr(relationships, "view") and isinstance(character, dict) and character.get("id"):
        try:
            rel_view = relationships.view(character["id"], "bilibili", clean_uid, account_id=account_id)
        except Exception:
            rel_view = None
    return resolve_actor_identity(
        "bilibili",
        clean_uid,
        character=character,
        self_uid=account_id,
        social_relation=social_rel,
        relationship_view=rel_view,
        trusted_uids=trusted,
    )["tier"]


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


def _adapter_is_open(adapter: Any) -> bool:
    return adapter is not None and not bool(getattr(getattr(adapter, "client", None), "is_closed", False))


def _resolve_open_adapter(browsing: Any) -> Any:
    browsing_adapter = getattr(browsing, "adapter", None)
    if _adapter_is_open(browsing_adapter):
        return browsing_adapter
    bilibili_account = getattr(browsing, "bilibili_account", None)
    acct_adapter = getattr(bilibili_account, "adapter", None) if bilibili_account is not None else None
    if _adapter_is_open(acct_adapter):
        if browsing_adapter is not None:
            browsing.adapter = acct_adapter
        return acct_adapter
    runtime = getattr(browsing, "runtime", None)
    runtime_account = getattr(runtime, "account", None) if runtime is not None else None
    runtime_adapter = getattr(runtime_account, "adapter", None) if runtime_account is not None else None
    if _adapter_is_open(runtime_adapter):
        return runtime_adapter
    return None


def _extract_account_uid(account_obj: Any) -> str:
    if account_obj is None:
        return ""
    display_fn = getattr(account_obj, "display_account_id", None)
    if callable(display_fn):
        try:
            uid = str(display_fn() or "").strip()
            if uid:
                return uid
        except Exception:
            pass
    verified = str(getattr(account_obj, "verified_account_id", "") or "").strip()
    if verified:
        return verified
    status_fn = getattr(account_obj, "status", None)
    if callable(status_fn):
        try:
            status = status_fn()
            if isinstance(status, dict):
                profile = status.get("profile")
                if isinstance(profile, dict) and profile.get("uid"):
                    uid = str(profile["uid"]).strip()
                    if uid:
                        return uid
        except Exception:
            pass
    creds = getattr(account_obj, "credentials", None)
    if isinstance(creds, dict) and creds.get("uid"):
        uid = str(creds["uid"]).strip()
        if uid:
            return uid
    return ""


def _resolve_account_id(browsing: Any) -> str:
    direct = str(getattr(browsing, "account", "") or "").strip()
    if direct:
        return direct
    if callable(getattr(getattr(browsing, "discovery", None), "history_scope", None)):
        return str(browsing.discovery.history_scope()[0] or "")
    runtime = getattr(browsing, "runtime", None)
    for account_obj in (
        getattr(browsing, "bilibili_account", None),
        getattr(runtime, "account", None) if runtime is not None else None,
        getattr(browsing, "account_svc", None),
    ):
        uid = _extract_account_uid(account_obj)
        if uid:
            return uid
    store = getattr(browsing, "store", None)
    if store is not None and hasattr(store, "get"):
        cached_profile = store.get(PROFILE_CACHE_KEY, {})
        if isinstance(cached_profile, dict):
            profile = cached_profile.get("profile")
            if isinstance(profile, dict) and profile.get("uid"):
                return str(profile["uid"]).strip()
    return ""


class ActivityFeedCollector:
    """Collects non-comment Bilibili activity feeds with unread-probe optimization and pulse routing."""

    def __init__(self, browsing: Any, *, on_pulse_event: Callable[[dict[str, Any]], Any] | None = None):
        self.browsing = browsing
        self.on_pulse_event = on_pulse_event
        self._last_unread: dict[str, dict[str, int]] = {}
        ensure_activity_feed_schema(browsing.store)

    def campaign_notices(self, account):
        if not account or account != _resolve_account_id(self.browsing):
            return []
        return self.browsing.store.all(
            "SELECT source_key,title,occurred_at FROM bilibili_activity_feed "
            "WHERE account_id=? AND kind='system_notice' AND urgent=0 ORDER BY occurred_at DESC",
            (account,),
        )

    async def _emit_pulse(self, event: dict[str, Any]) -> None:
        cb = self.on_pulse_event or getattr(self.browsing, "on_activity_pulse", None)
        if callable(cb):
            result = cb(event)
            if inspect.isawaitable(result):
                await result

    def _character_and_trusted(self, policy: dict[str, Any]) -> tuple[dict[str, Any] | None, set[str]]:
        runtime = getattr(self.browsing, "runtime", None)
        char = getattr(runtime, "character", None) if runtime is not None else None
        trusted = {str(u).strip() for u in (policy.get("trusted_uids") or []) if str(u).strip()}
        return char if isinstance(char, dict) else None, trusted

    async def _insert_item(
        self,
        *,
        account_id: str,
        kind: str,
        source_key: str,
        actor_uid: str,
        actor_name: str,
        actor_tier: str,
        route: ActivityRoute,
        title: str,
        summary: str,
        uri: str,
        target_ref: str,
        urgent: bool,
        payload: dict[str, Any],
        occurred_at: float,
    ) -> dict[str, Any] | None:
        now = time.time()
        with self.browsing.store.db:
            cursor = self.browsing.store.db.execute(
                "INSERT OR IGNORE INTO bilibili_activity_feed("
                "account_id, kind, source_key, actor_uid, actor_name, actor_tier, route, "
                "title, summary, uri, target_ref, urgent, payload_json, occurred_at, created_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    account_id,
                    kind,
                    source_key,
                    actor_uid,
                    actor_name,
                    actor_tier,
                    route,
                    title[:500],
                    summary[:2000],
                    uri[:1000],
                    target_ref[:200],
                    int(urgent),
                    json.dumps(payload, ensure_ascii=False),
                    float(occurred_at),
                    now,
                ),
            )
            if cursor.rowcount == 0:
                return None
            row_id = int(cursor.lastrowid)
        item = {
            "id": row_id,
            "account_id": account_id,
            "kind": kind,
            "source_key": source_key,
            "actor_uid": actor_uid,
            "actor_name": actor_name,
            "actor_tier": actor_tier,
            "route": route,
            "title": title,
            "summary": summary,
            "uri": uri,
            "target_ref": target_ref,
            "urgent": bool(urgent),
            "payload": payload,
            "occurred_at": float(occurred_at),
        }
        if route == "pulse_only":
            await self._emit_pulse(item)
        return item

    async def sync_once(self, *, force_unread: bool = False) -> dict[str, Any]:
        """Probe unread counts first, then sync enabled activity feeds without invoking any LLM."""
        if not self.browsing.operations.autonomous_window_open():
            return {"synced": False, "reason": "outside_window", "inserted": 0, "pulses": 0}
        store = self.browsing.store
        ensure_activity_feed_schema(store)
        adapter = _resolve_open_adapter(self.browsing)
        account_id = _resolve_account_id(self.browsing)
        if adapter is None or not account_id:
            return {"synced": False, "reason": "account_or_adapter_unavailable", "inserted": 0, "pulses": 0}

        policy = self.browsing.effective()
        char, trusted = self._character_and_trusted(policy)
        social_graph = getattr(self.browsing, "social_graph", None)
        runtime = getattr(self.browsing, "runtime", None)
        relationships = getattr(runtime, "relationships", None) if runtime is not None else None

        async def read(method, *args, scope="", **kwargs):
            if not self.browsing.operations.autonomous_window_open():
                raise ValueError("每日自主运营窗口关闭，暂缓公开互动读取")
            if reader := getattr(self.browsing, "_read", None):
                return await reader(
                    method, *args, pipeline="inbox", read_scope=scope, scope_account=account_id, **kwargs,
                )
            return await method(*args, **kwargs)

        unread: dict[str, int] = {}
        prev_unread = self._last_unread.get(account_id)
        if hasattr(adapter, "unread_counts"):
            try:
                unread = await read(adapter.unread_counts)
            except Exception:
                unread = prev_unread or {}
        observed = {
            "like": int(unread.get("like") or 0),
            "sys_msg": int(unread.get("sys_msg") or 0),
            "up": int(unread.get("up") or 0),
        }

        inserted = 0
        pulses = 0

        like_unread = int(unread.get("like") or 0)
        should_poll_likes = bool(
            policy.get("like_feed_enabled", True)
            and hasattr(adapter, "notifications")
            and (
                force_unread
                or (like_unread > 0 and (prev_unread is None or like_unread > prev_unread.get("like", 0)))
            )
        )
        if should_poll_likes:
            try:
                like_res = await read(adapter.notifications, "like", scope="like")
                for ev in like_res.get("items") or []:
                    users = ev.get("users") or []
                    best_uid = ""
                    best_name = ""
                    best_tier = "stranger"
                    tier_rank = {
                        "bound_owner": 5,
                        "self_account": 4,
                        "trusted_circle": 3,
                        "mutual_or_following": 2,
                        "familiar_viewer": 1,
                        "stranger": 0,
                    }
                    for u in users:
                        uid = str(u.get("uid") or "")
                        tier = _resolve_actor_tier(
                            uid,
                            account_id=account_id,
                            character=char,
                            trusted=trusted,
                            social_graph=social_graph,
                            relationships=relationships,
                        )
                        if tier_rank.get(tier, 0) > tier_rank.get(best_tier, 0) or not best_uid:
                            best_uid = uid
                            best_name = str(u.get("name") or "")
                            best_tier = tier
                    route = resolve_activity_route("like_received", best_tier, policy)
                    created = await self._insert_item(
                        account_id=account_id,
                        kind="like_received",
                        source_key=f"like:{ev.get('event_id')}:{ev.get('timestamp')}",
                        actor_uid=best_uid,
                        actor_name=best_name,
                        actor_tier=best_tier,
                        route=route,
                        title=str(ev.get("title") or "收到点赞"),
                        summary=str(ev.get("source_text") or ev.get("title") or ""),
                        uri=str(ev.get("uri") or ""),
                        target_ref=str(ev.get("item_id") or ev.get("event_id") or ""),
                        urgent=False,
                        payload={
                            "event_id": ev.get("event_id"),
                            "counts": ev.get("counts", len(users)),
                            "users": users,
                            "business_id": ev.get("business_id"),
                            "resource_type": ev.get("resource_type"),
                        },
                        occurred_at=float(ev.get("timestamp") or time.time()),
                    )
                    if created:
                        inserted += 1
                        if route == "pulse_only":
                            pulses += 1
            except Exception:
                observed["like"] = (prev_unread or {}).get("like", 0)

        sys_unread = int(unread.get("sys_msg") or 0)
        should_poll_system = bool(
            policy.get("system_notice_enabled", True)
            and hasattr(adapter, "notifications")
            and (
                force_unread
                or (sys_unread > 0 and (prev_unread is None or sys_unread > prev_unread.get("sys_msg", 0)))
            )
        )
        if should_poll_system:
            try:
                sys_res = await read(adapter.notifications, "system", scope="system")
                for ev in sys_res.get("items") or []:
                    title = str(ev.get("title") or "系统通知")
                    body = str(ev.get("source_text") or title)
                    is_urgent = bool(ev.get("urgent")) or bool(_MODERATION_RE.search(f"{title} {body}"))
                    route: ActivityRoute = (
                        "pulse_only"
                        if is_urgent
                        else resolve_activity_route("system_notice", "system", policy)
                    )
                    created = await self._insert_item(
                        account_id=account_id,
                        kind="system_notice",
                        source_key=f"sys:{ev.get('event_id')}",
                        actor_uid="",
                        actor_name="B站系统通知",
                        actor_tier="system",
                        route=route,
                        title=title,
                        summary=body,
                        uri=str(ev.get("uri") or ""),
                        target_ref=str(ev.get("event_id") or ""),
                        urgent=is_urgent,
                        payload={"event_id": ev.get("event_id"), "notify_type": ev.get("notify_type")},
                        occurred_at=float(ev.get("timestamp") or time.time()),
                    )
                    if created:
                        inserted += 1
                        if route == "pulse_only":
                            pulses += 1
            except Exception:
                observed["sys_msg"] = (prev_unread or {}).get("sys_msg", 0)

        # Only acknowledge an unread increase after the corresponding feed succeeds.
        self._last_unread[account_id] = observed

        if policy.get("follower_feed_enabled", True) and hasattr(adapter, "followers"):
            try:
                fol_res = await read(adapter.followers, account_id, page=1, limit=20)
                now = time.time()
                for u in fol_res.get("items") or []:
                    uid = str(u.get("uid") or "")
                    if not uid:
                        continue
                    tier = _resolve_actor_tier(
                        uid,
                        account_id=account_id,
                        character=char,
                        trusted=trusted,
                        social_graph=social_graph,
                        relationships=relationships,
                    )
                    route = resolve_activity_route("new_follower", tier, policy)
                    uname = str(u.get("name") or "")
                    created = await self._insert_item(
                        account_id=account_id,
                        kind="new_follower",
                        source_key=f"follower:{uid}",
                        actor_uid=uid,
                        actor_name=uname,
                        actor_tier=tier,
                        route=route,
                        title=f"新增关注：{uname or uid}",
                        summary=f"UID {uid} 关注了你的账号",
                        uri=f"https://space.bilibili.com/{uid}",
                        target_ref=uid,
                        urgent=False,
                        payload=dict(u),
                        occurred_at=now,
                    )
                    if created:
                        inserted += 1
                        if route == "pulse_only":
                            pulses += 1
            except Exception:
                pass

        if policy.get("follow_feed_enabled", False) and hasattr(adapter, "follow_feed"):
            try:
                feed_res = await read(adapter.follow_feed, type_filter="all", limit=20)
                for entry in feed_res.get("items") or []:
                    uid = str(entry.get("author_uid") or "")
                    tier = _resolve_actor_tier(
                        uid,
                        account_id=account_id,
                        character=char,
                        trusted=trusted,
                        social_graph=social_graph,
                        relationships=relationships,
                    )
                    route = resolve_activity_route("follow_update", tier, policy)
                    dyn_id = str(entry.get("dynamic_id") or entry.get("bvid") or "")
                    if not dyn_id:
                        continue
                    created = await self._insert_item(
                        account_id=account_id,
                        kind="follow_update",
                        source_key=f"follow_upd:{dyn_id}",
                        actor_uid=uid,
                        actor_name=str(entry.get("author_name") or ""),
                        actor_tier=tier,
                        route=route,
                        title=str(entry.get("title") or entry.get("author_name") or "关注动态更新"),
                        summary=str(entry.get("text") or entry.get("title") or ""),
                        uri=str(entry.get("uri") or ""),
                        target_ref=str(entry.get("bvid") or dyn_id),
                        urgent=False,
                        payload=dict(entry),
                        occurred_at=float(entry.get("timestamp") or time.time()),
                    )
                    if created:
                        inserted += 1
                        if route == "pulse_only":
                            pulses += 1
            except Exception:
                pass

        if policy.get("work_milestone_enabled", True):
            # Bilibili Web does not expose per-user favorite lists; detect aggregate upload milestones instead.
            runtime = getattr(self.browsing, "runtime", None)
            stats_svc = getattr(runtime, "account_stats", None) if runtime is not None else None
            if account_id and stats_svc is not None and hasattr(stats_svc, "cached"):
                snap = stats_svc.cached(account_id)
                if snap.get("available"):
                    now = time.time()
                    for work in snap.get("recent_uploads") or []:
                        bvid = str(work.get("bvid") or "")
                        if not bvid:
                            continue
                        wtitle = str(work.get("title") or bvid)
                        checks = (
                            ("view", int(work.get("view") or 0), _VIEW_MILESTONES, "播放量"),
                            ("like", int(work.get("like") or 0), _LIKE_MILESTONES, "获赞数"),
                        )
                        for metric, val, thresholds, label in checks:
                            crossed = [t for t in thresholds if val >= t]
                            if not crossed:
                                continue
                            highest = crossed[-1]
                            route = resolve_activity_route("work_milestone", "bound_owner", policy)
                            created = await self._insert_item(
                                account_id=account_id,
                                kind="work_milestone",
                                source_key=f"milestone:{bvid}:{metric}:{highest}",
                                actor_uid=account_id,
                                actor_name="我的投稿",
                                actor_tier="bound_owner",
                                route=route,
                                title=f"作品《{wtitle}》{label}突破 {highest}",
                                summary=f"{bvid} 当前{label} {val}，达成 {highest} 里程碑",
                                uri=f"https://www.bilibili.com/video/{bvid}",
                                target_ref=bvid,
                                urgent=False,
                                payload={"bvid": bvid, "metric": metric, "threshold": highest, "value": val},
                                occurred_at=now,
                            )
                            if created:
                                inserted += 1
                                if route == "pulse_only":
                                    pulses += 1

        return {"synced": True, "inserted": inserted, "pulses": pulses, "unread": unread}


def _context_for_tier(browsing: Any) -> tuple[str, dict[str, Any] | None, set[str], Any]:
    account_id = _resolve_account_id(browsing)
    policy = browsing.policy() if hasattr(browsing, "policy") else {}
    runtime = getattr(browsing, "runtime", None)
    char = getattr(runtime, "character", None) if runtime is not None else None
    relationships = getattr(runtime, "relationships", None) if runtime is not None else None
    trusted = {str(u).strip() for u in (policy.get("trusted_uids") or []) if str(u).strip()}
    return account_id, char if isinstance(char, dict) else None, trusted, relationships


def messages_center_view(
    browsing: Any,
    *,
    kind: str = "all",
    tier: str | None = None,
    page: int = 1,
    page_size: int = 30,
) -> dict[str, Any]:
    """Return paginated unified Messages Center items across replies/mentions and activity feeds.

    Strictly isolates private DMs: returns only scoped counts and navigation,
    never querying or returning DM text contents.
    """
    store = browsing.store
    ensure_activity_feed_schema(store)
    account_id, char, trusted, relationships = _context_for_tier(browsing)
    social_graph = getattr(browsing, "social_graph", None)
    normalized_kind = _KIND_ALIASES.get(kind, kind)
    page = max(1, int(page))
    page_size = max(1, min(int(page_size), 100))

    items: list[dict[str, Any]] = []

    character_id = (char or {}).get("id")
    if account_id and character_id and normalized_kind in {"all", "mention", "reply", "own_comment"}:
        kind_filter = {"all": ("mention", "reply", "own_comment"), "reply": ("reply", "own_comment")}.get(
            normalized_kind, (normalized_kind,),
        )
        placeholders = ",".join("?" for _ in kind_filter)
        rows = store.all(
            f"SELECT id, kind, account_id, source_key, timestamp, status, payload, error, created_at "
            f"FROM browsing_events e WHERE {EVENT_SCOPE} AND kind IN ({placeholders}) "
            f"ORDER BY timestamp DESC, created_at DESC, id DESC LIMIT 500",
            (account_id, character_id, character_id, *kind_filter),
        )
        for row in rows:
            payload = _safe_json(row["payload"], {})
            diagnostic = event_generation_diagnostic(browsing, row, character_id)
            actor_uid = str(payload.get("sender_uid") or "")
            actor_tier = _resolve_actor_tier(
                actor_uid,
                account_id=account_id,
                character=char,
                trusted=trusted,
                social_graph=social_graph,
                relationships=relationships,
            )
            resource_type = str(payload.get("resource_type") or "unsupported")
            reply_supported = bool(
                payload.get("reply_supported")
                if "reply_supported" in payload
                else resource_type in {"video", "dynamic"} and row["status"] != "unsupported"
            )
            title = str(payload.get("title") or {"mention": "@提及", "own_comment": "作品评论"}.get(row["kind"], "收到回复"))
            items.append(
                {
                    "id": f"event:{row['id']}",
                    "source_table": "browsing_events",
                    "kind": str(row["kind"]),
                    "actor_uid": actor_uid,
                    "actor_name": str(payload.get("sender_name") or ""),
                    "actor_tier": actor_tier,
                    "route": "interact" if reply_supported else "archive_only",
                    "title": title,
                    "summary": str(payload.get("source_text") or ""),
                    "uri": str(payload.get("uri") or ""),
                    "target_ref": str(
                        payload.get("bvid")
                        or payload.get("target_id")
                        or payload.get("comment_id")
                        or row["source_key"]
                        or row["id"]
                    ),
                    "reply_supported": reply_supported,
                    "business_id": payload.get("business_id"),
                    "resource_type": resource_type,
                    "urgent": False,
                    "status": str(row["status"] or "received"),
                    **({"generation_diagnostic": diagnostic} if diagnostic else {}),
                    "occurred_at": float(payload.get("timestamp") or row["timestamp"] or row["created_at"] or 0.0),
                    "payload": payload,
                }
            )

    activity_kinds = ("like_received", "system_notice", "new_follower", "follow_update", "work_milestone")
    if account_id and normalized_kind in {"all", *activity_kinds}:
        if normalized_kind == "all":
            rows = store.all(
                "SELECT * FROM bilibili_activity_feed WHERE account_id=? "
                "ORDER BY occurred_at DESC, id DESC LIMIT 500",
                (account_id,),
            )
        else:
            rows = store.all(
                "SELECT * FROM bilibili_activity_feed WHERE account_id=? AND kind=? "
                "ORDER BY occurred_at DESC, id DESC LIMIT 500",
                (account_id, normalized_kind),
            )
        for row in rows:
            payload = _safe_json(row["payload_json"], {})
            items.append(
                {
                    "id": f"activity:{row['id']}",
                    "source_table": "bilibili_activity_feed",
                    "kind": str(row["kind"]),
                    "actor_uid": str(row["actor_uid"] or ""),
                    "actor_name": str(row["actor_name"] or ""),
                    "actor_tier": str(row["actor_tier"] or "stranger"),
                    "route": str(row["route"] or "archive_only"),
                    "title": str(row["title"] or ""),
                    "summary": str(row["summary"] or ""),
                    "uri": str(row["uri"] or ""),
                    "target_ref": str(row["target_ref"] or ""),
                    "reply_supported": False,
                    "business_id": payload.get("business_id"),
                    "resource_type": payload.get("resource_type"),
                    "urgent": bool(row["urgent"]),
                    "status": "archived" if row["route"] == "archive_only" else str(row["route"]),
                    "occurred_at": float(row["occurred_at"] or 0.0),
                    "payload": payload,
                }
            )

    if tier:
        items = [item for item in items if item["actor_tier"] == tier]

    items.sort(key=lambda item: (float(item.get("occurred_at") or 0.0), str(item.get("id") or "")), reverse=True)
    total = len(items)
    start = (page - 1) * page_size
    paginated = items[start : start + page_size]

    runtime = getattr(browsing, "runtime", None)
    stats_svc = getattr(runtime, "account_stats", None) if runtime is not None else None
    unread_summary: dict[str, Any] = {}
    if account_id and stats_svc is not None and hasattr(stats_svc, "cached"):
        snap = stats_svc.cached(account_id or None)
        if isinstance(snap.get("unread"), dict):
            unread_summary = dict(snap["unread"])

    counts = inbound_counts(store, account_id, (char or {}).get("id", ""))
    faults = getattr(getattr(browsing, "sends", None), "faults", None)
    campaigns = getattr(runtime, "campaigns", None)
    return {
        "account_id": account_id,
        "items": paginated,
        "campaigns": campaigns.rows() if campaigns and campaigns.scope() == ((char or {}).get("id"), account_id) else [],
        "total": total,
        "page": page,
        "page_size": page_size,
        "has_more": (start + page_size) < total,
        "unread": unread_summary,
        "dm_count": user_messages(counts),
        "inbound_counts": counts,
        "dm_fault_count": faults.open_count(account_id, char["id"]) if faults and char and account_id else 0,
        "private_href": "#messages",
        "kind": normalized_kind,
        "tier": tier,
    }
