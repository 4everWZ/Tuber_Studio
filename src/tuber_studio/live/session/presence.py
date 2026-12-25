"""Session-scoped trusted entry ledger, viewer interaction tracking, and scoped gift leaderboard."""

from __future__ import annotations

import time
from collections import OrderedDict, deque
from collections.abc import Callable
from typing import Any

from ..plugins.entry_sources import (
    DEFAULT_ENTRY_UNAVAILABLE_REASON,
    LiveEntryCapability,
    LiveEntryResolver,
)

TRUSTED_ENTRY_RECENCY_SECONDS = 180.0
MAX_SEEN_SOURCES = 20_000
MAX_RECENT_ENTRIES = 40
MAX_TRACKED_VIEWERS = 2_000


def _event_field(event: Any, key: str, default: Any = None) -> Any:
    if isinstance(event, dict):
        return event.get(key, default)
    return getattr(event, key, default)


def _event_timestamp(event: Any, fallback: float) -> float:
    ts = _event_field(event, "timestamp")
    if hasattr(ts, "timestamp"):
        return float(ts.timestamp())
    if isinstance(ts, (int, float)):
        return float(ts)
    if isinstance(ts, str) and ts.strip():
        from datetime import datetime

        try:
            return float(datetime.fromisoformat(ts).timestamp())
        except ValueError:
            pass
    return float(fallback)


def is_entry_activity_event(event: Any) -> tuple[bool, dict[str, Any]]:
    """Return (True, entry_meta) when an activity event explicitly carries an entry payload."""
    if _event_field(event, "type") != "activity":
        return False, {}
    meta = _event_field(event, "metadata")
    if not isinstance(meta, dict):
        return False, {}
    raw_entry = meta.get("entry")
    if isinstance(raw_entry, dict):
        return True, dict(raw_entry)
    if raw_entry is True or meta.get("activity_kind") == "entry":
        return True, {k: v for k, v in meta.items() if k not in {"entry", "activity_kind"}}
    return False, {}


class LivePresenceLedger:
    """Maintains deduplicated trusted entries, session interactions, and current-session gift leaderboard."""

    def __init__(
        self,
        *,
        entry_resolver: LiveEntryResolver | None = None,
        host_provider: Callable[[], Any] | None = None,
    ) -> None:
        self.session_id: str | None = None
        self.started_at: float = time.time()
        self.disconnected_at: float | None = None
        self._entry_resolver: LiveEntryResolver | None = entry_resolver
        self._host_provider: Callable[[], Any] | None = host_provider
        self._seen_sources: OrderedDict[tuple[str, str, str, str], float] = OrderedDict()
        self._welcome_offered: set[tuple[str, str, str]] = set()
        self._trusted_entries: OrderedDict[tuple[str, str, str], dict[str, Any]] = OrderedDict()
        self._recent_entries: deque[dict[str, Any]] = deque(maxlen=MAX_RECENT_ENTRIES)
        self._viewers: OrderedDict[tuple[str, str, str], dict[str, Any]] = OrderedDict()
        self._gift_totals: OrderedDict[tuple[str, ...], dict[str, Any]] = OrderedDict()
        self._total_gift_events: int = 0
        self._total_gift_coins: int = 0

    def bind_entry_resolver(
        self,
        resolver: LiveEntryResolver | None,
        *,
        host_provider: Callable[[], Any] | None = None,
    ) -> None:
        """Bind or replace the entry capability & source-trust resolver protocol."""
        self._entry_resolver = resolver
        if host_provider is not None:
            self._host_provider = host_provider

    def entry_capabilities(self) -> list[dict[str, Any]]:
        """Return declared native entry capabilities from registered adapters."""
        if self._entry_resolver is None:
            return []
        return [cap.model_dump() for cap in self._entry_resolver.entry_capabilities()]

    def entry_capability_for(self, platform: str) -> dict[str, Any]:
        """Return declared native entry capability for one platform (unavailable if unregistered)."""
        clean = str(platform or "").strip()
        if not clean or self._entry_resolver is None:
            return LiveEntryCapability(
                platform=clean or "unknown",
                native_entry_supported=False,
                confirmed_sources=(),
                requires_verified_account=True,
                unavailable_reason=DEFAULT_ENTRY_UNAVAILABLE_REASON,
            ).model_dump()
        return self._entry_resolver.entry_capability_for(clean).model_dump()

    def reset(self, session_id: str | None, *, started_at: float | None = None) -> None:
        self.session_id = session_id
        self.started_at = float(time.time() if started_at is None else started_at)
        self.disconnected_at = None
        self._seen_sources.clear()
        self._trusted_entries.clear()
        self._welcome_offered.clear()
        self._recent_entries.clear()
        self._viewers.clear()
        self._gift_totals.clear()
        self._total_gift_events = 0
        self._total_gift_coins = 0

    def on_disconnect(self, *, now: float | None = None) -> None:
        """Invalidate pre-disconnect 'just entered' recency while preserving source deduplication."""
        self.disconnected_at = float(time.time() if now is None else now)

    def _claim_source(self, kind: str, platform: str, room_id: str, event_id: str, now: float) -> bool:
        key = (str(kind), str(platform), str(room_id), str(event_id))
        if key in self._seen_sources:
            return False
        self._seen_sources[key] = float(now)
        if len(self._seen_sources) > MAX_SEEN_SOURCES:
            self._seen_sources.popitem(last=False)
        return True

    def _ensure_viewer(
        self, platform: str, room_id: str, uid: str, display_name: str, now: float
    ) -> dict[str, Any]:
        key = (platform, room_id, uid)
        rec = self._viewers.get(key)
        if rec is None:
            rec = {
                "platform": platform,
                "room_id": room_id,
                "uid": uid,
                "display_name": display_name or "观众",
                "chat_count": 0,
                "gift_count": 0,
                "gift_coins": 0,
                "first_seen_at": float(now),
                "last_seen_at": float(now),
            }
            self._viewers[key] = rec
            if len(self._viewers) > MAX_TRACKED_VIEWERS:
                self._viewers.popitem(last=False)
        else:
            self._viewers.move_to_end(key)
            if display_name:
                rec["display_name"] = display_name
            rec["last_seen_at"] = float(now)
        return rec

    def record_entry(
        self,
        event: Any,
        *,
        now: float | None = None,
        session_id: str | None = None,
        verified_account_id: str | None = None,
    ) -> dict[str, Any]:
        """Validate and deduplicate a trusted room entry event (fail-closed)."""
        now_ts = float(time.time() if now is None else now)
        if _event_field(event, "type") != "activity":
            return {"status": "filtered", "reason": "仅活动入场事件可记录可信入场"}

        platform = str(_event_field(event, "platform", "") or "").strip()
        room_id = str(_event_field(event, "room_id", "") or "").strip()
        event_id = str(_event_field(event, "event_id", "") or "").strip()
        uid = str(_event_field(event, "platform_user_id", "") or "").strip()
        display_name = str(_event_field(event, "display_name", "") or "观众").strip()
        meta = _event_field(event, "metadata") or {}
        is_entry, entry_meta = is_entry_activity_event(event)

        if not is_entry or not platform or not room_id or not event_id or not uid:
            return {"status": "filtered", "reason": "缺少可信入场来源或稳定用户标识"}

        explicit_untrusted = (
            meta.get("trusted") is False
            or meta.get("verified") is False
            or entry_meta.get("trusted") is False
            or entry_meta.get("verified") is False
        )
        explicit_trusted = (
            entry_meta.get("trusted") is True
            or entry_meta.get("verified") is True
            or meta.get("trusted") is True
            or meta.get("verified") is True
        )
        if explicit_untrusted or not explicit_trusted:
            return {"status": "filtered", "reason": "入场事件缺少显式 trusted/verified 确认，不记为可信入场"}

        claimed_uid = entry_meta.get("uid") if "uid" in entry_meta else entry_meta.get("platform_user_id")
        if claimed_uid is not None and str(claimed_uid).strip() != uid:
            return {"status": "filtered", "reason": "入场事件用户标识与本人不一致，已拒绝"}

        expected_session = str(session_id if session_id is not None else (self.session_id or "")).strip()
        claimed_session = str(entry_meta.get("session_id") or "").strip()
        if not expected_session or not claimed_session or claimed_session != expected_session:
            return {"status": "filtered", "reason": "入场事件缺少或未匹配当前直播场次，已拒绝"}

        if self._entry_resolver is None:
            return {
                "status": "filtered",
                "unavailable": True,
                "reason": DEFAULT_ENTRY_UNAVAILABLE_REASON,
            }

        host = self._host_provider() if self._host_provider is not None else None
        validation = self._entry_resolver.validate_entry_event(
            host,
            event,
            dict(entry_meta),
            session_id=expected_session,
            verified_account_id=verified_account_id,
        )
        if not validation.accepted:
            rejected: dict[str, Any] = {
                "status": "filtered",
                "reason": validation.reason or "入场来源未通过适配器核验，未知不认",
            }
            if validation.unavailable:
                rejected["unavailable"] = True
            return rejected

        source = str(validation.source or entry_meta.get("source") or "").strip()
        if not source:
            return {"status": "filtered", "reason": "缺少已确认入场来源标识，已拒绝"}

        if not self._claim_source("entry", platform, room_id, event_id, now_ts):
            return {"status": "duplicate", "reason": "重复入场事件"}

        entered_at = _event_timestamp(event, now_ts)
        record = {
            "platform": platform,
            "room_id": room_id,
            "session_id": expected_session,
            "event_id": event_id,
            "uid": uid,
            "display_name": display_name,
            "source": source,
            "entered_at": entered_at,
            "recorded_at": now_ts,
            "trusted": True,
        }
        key = (platform, room_id, uid)
        self._trusted_entries[key] = record
        self._trusted_entries.move_to_end(key)
        if len(self._trusted_entries) > MAX_TRACKED_VIEWERS:
            self._trusted_entries.popitem(last=False)
        self._recent_entries.append(record)
        self._ensure_viewer(platform, room_id, uid, display_name, entered_at)
        return {"status": "recorded", "reason": "可信入场已记录", "entry": dict(record)}

    def claim_entry_welcome(self, entry: dict[str, Any]) -> bool:
        """Offer at most one welcome decision per trusted identity in the current room/session."""
        if not entry.get("trusted") or entry.get("session_id") != self.session_id:
            return False
        return self._claim_welcome((entry["platform"], entry["room_id"], entry["uid"]))

    def _claim_welcome(self, key: tuple[str, str, str]) -> bool:
        if key in self._welcome_offered or len(self._welcome_offered) >= MAX_TRACKED_VIEWERS:
            return False
        self._welcome_offered.add(key)
        return True

    def claim_first_chat_welcome(self, event: Any) -> bool:
        """A real first message can invite a greeting, independently of entry evidence."""
        uid = str(_event_field(event, "platform_user_id", "") or "").strip()
        key = (str(_event_field(event, "platform", "")), str(_event_field(event, "room_id", "")), uid)
        return bool(uid and self._viewers.get(key, {}).get("chat_count") == 1 and self._claim_welcome(key))

    def record_chat(self, event: Any, *, now: float | None = None) -> bool:
        """Record an admitted in-session chat interaction without fabricating entry status."""
        now_ts = float(time.time() if now is None else now)
        platform = str(_event_field(event, "platform", "") or "").strip()
        room_id = str(_event_field(event, "room_id", "") or "").strip()
        event_id = str(_event_field(event, "event_id", "") or "").strip()
        uid = str(_event_field(event, "platform_user_id", "") or "").strip()
        display_name = str(_event_field(event, "display_name", "") or "观众").strip()
        if not platform or not room_id or not event_id:
            return False
        if not self._claim_source("chat", platform, room_id, event_id, now_ts):
            return False
        if uid:
            rec = self._ensure_viewer(platform, room_id, uid, display_name, _event_timestamp(event, now_ts))
            rec["chat_count"] += 1
        return True

    def record_gift(
        self,
        event: Any,
        *,
        gift_name: str,
        coins: int,
        count: int,
        now: float | None = None,
    ) -> bool:
        """Deduplicate and record a session gift event into the current-session leaderboard."""
        now_ts = float(time.time() if now is None else now)
        platform = str(_event_field(event, "platform", "") or "").strip()
        room_id = str(_event_field(event, "room_id", "") or "").strip()
        event_id = str(_event_field(event, "event_id", "") or "").strip()
        uid = str(_event_field(event, "platform_user_id", "") or "").strip()
        display_name = str(_event_field(event, "display_name", "") or "观众").strip()
        if not platform or not room_id or not event_id:
            return False
        if not self._claim_source("gift", platform, room_id, event_id, now_ts):
            return False

        safe_coins = max(0, int(coins))
        safe_count = max(1, int(count))
        event_at = _event_timestamp(event, now_ts)
        # Never merge anonymous gifters by display_name; isolate anonymous events by event_id.
        gift_key: tuple[str, ...] = (platform, room_id, uid) if uid else ("anon", platform, room_id, event_id)
        row = self._gift_totals.get(gift_key)
        if row is None:
            row = {
                "platform": platform,
                "room_id": room_id,
                "uid": uid or None,
                "anonymous": not bool(uid),
                "display_name": display_name,
                "total_coins": 0,
                "gift_count": 0,
                "event_count": 0,
                "gifts_by_name": {},
                "last_gift_name": "",
                "first_gift_at": event_at,
                "last_gift_at": event_at,
            }
            self._gift_totals[gift_key] = row
            if len(self._gift_totals) > MAX_TRACKED_VIEWERS:
                self._gift_totals.popitem(last=False)
        else:
            self._gift_totals.move_to_end(gift_key)
            if display_name:
                row["display_name"] = display_name

        clean_gift = str(gift_name or "礼物").strip() or "礼物"
        row["total_coins"] += safe_coins
        row["gift_count"] += safe_count
        row["event_count"] += 1
        row["last_gift_name"] = clean_gift
        row["last_gift_at"] = event_at
        row["gifts_by_name"][clean_gift] = int(row["gifts_by_name"].get(clean_gift, 0)) + safe_count

        self._total_gift_events += 1
        self._total_gift_coins += safe_coins

        if uid:
            viewer = self._ensure_viewer(platform, room_id, uid, display_name, event_at)
            viewer["gift_count"] += safe_count
            viewer["gift_coins"] += safe_coins
        return True

    def gift_leaderboard(
        self,
        *,
        limit: int = 10,
        room: tuple[str, str] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Return strictly session-scoped gift leaderboard with explicit scope and timestamps."""
        now_ts = float(time.time() if now is None else now)
        bounded = max(1, min(int(limit), 50))
        items = list(self._gift_totals.values())
        if room and room[0] and room[1]:
            items = [item for item in items if (item["platform"], item["room_id"]) == room]
        items.sort(
            key=lambda item: (
                -int(item["total_coins"]),
                -int(item["gift_count"]),
                float(item["first_gift_at"]),
                str(item["uid"] or ""),
            )
        )
        total_events = sum(int(item["event_count"]) for item in items)
        total_coins = sum(int(item["total_coins"]) for item in items)
        entries = [
            {
                "rank": idx + 1,
                "platform": item["platform"],
                "room_id": item["room_id"],
                "uid": item["uid"],
                "anonymous": bool(item["anonymous"]),
                "display_name": item["display_name"],
                "total_coins": int(item["total_coins"]),
                "gift_count": int(item["gift_count"]),
                "last_gift_name": item["last_gift_name"],
                "last_gift_at": float(item["last_gift_at"]),
            }
            for idx, item in enumerate(items[:bounded])
        ]
        return {
            "scope": "current_session_only",
            "scope_label": "仅本场已核验礼物记录（非平台总榜/历史总榜）",
            "is_platform_global_rank": False,
            "session_id": self.session_id,
            "started_at": self.started_at,
            "as_of": now_ts,
            "total_events": total_events,
            "total_coins": total_coins,
            "entries": entries,
        }

    def viewer_snapshot(
        self,
        platform: str,
        room_id: str,
        uid: str | None,
        *,
        display_name: str = "",
        relationship_view: dict[str, Any] | None = None,
        impression: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Return factual per-viewer live state separating entries, gifts, familiarity, and trust."""
        now_ts = float(time.time() if now is None else now)
        clean_uid = str(uid or "").strip()
        key = (str(platform or ""), str(room_id or ""), clean_uid) if clean_uid else None
        entry = self._trusted_entries.get(key) if key else None
        viewer = self._viewers.get(key) if key else None
        gift_row = self._gift_totals.get(key) if key else None

        trusted_entry = entry is not None
        entered_at = float(entry["entered_at"]) if entry is not None else None
        can_claim_just_entered = bool(
            trusted_entry
            and entered_at is not None
            and 0.0 <= (now_ts - entered_at) <= TRUSTED_ENTRY_RECENCY_SECONDS
            and (self.disconnected_at is None or float(entry["recorded_at"]) > self.disconnected_at)
        )

        rel = relationship_view or {}
        imp = impression or {}
        trust_tier = str(rel.get("tier") or "STRANGER")
        rel_stage = str(rel.get("stage") or "陌生")
        distinct_sessions = int(imp.get("distinct_sessions") or 0)
        fam_band = str(imp.get("band") or "unfamiliar")
        fam_faded = bool(imp.get("faded"))
        session_gift_coins = int((gift_row or {}).get("total_coins") or 0)
        session_gift_count = int((gift_row or {}).get("gift_count") or 0)
        session_chat_count = int((viewer or {}).get("chat_count") or 0)

        rank: int | None = None
        if clean_uid and session_gift_coins > 0:
            board = self.gift_leaderboard(limit=50, room=(platform, room_id), now=now_ts)
            for row in board["entries"]:
                if row["uid"] == clean_uid:
                    rank = int(row["rank"])
                    break

        first_session_gift = bool(
            session_gift_coins > 0
            and distinct_sessions <= 1
            and trust_tier in {"STRANGER", "WARY", "HOSTILE"}
        )
        experiences = [
            str(item["summary"])
            for item in (imp.get("shared_experiences") or ())
            if isinstance(item, dict) and item.get("summary")
        ]
        return {
            "uid": clean_uid or None,
            "display_name": display_name or (viewer or {}).get("display_name") or "观众",
            "trusted_entry": trusted_entry,
            "can_claim_just_entered": can_claim_just_entered,
            "entered_at": entered_at,
            "entry_source": entry.get("source") if entry else None,
            "entry_event_id": entry.get("event_id") if entry else None,
            "session_chat_count": session_chat_count,
            "session_gift_count": session_gift_count,
            "session_gift_coins": session_gift_coins,
            "gift_rank_this_session": rank,
            "first_session_gift": first_session_gift,
            "trust_tier": trust_tier,
            "relationship_stage": rel_stage,
            "familiarity_band": fam_band,
            "familiarity_faded": fam_faded,
            "distinct_sessions_seen": distinct_sessions,
            "verified_shared_experiences": experiences,
            "known_viewer": bool(clean_uid and (experiences or (distinct_sessions >= 2 and fam_band == "familiar" and not fam_faded))),
            "welcome_already_offered": bool(key and key in self._welcome_offered),
            "boundaries": {
                "entry": "已收到可信入场事件" if trusted_entry else "未收到可信入场事件，不得声称对方刚进场",
                "leaderboard": "礼物榜单仅统计本场已核验记录，不可冒充平台总榜",
                "relationship": "礼物金额与熟悉度、信任度分开衡量；仅引用已核实的公开共同经历，不编造往事，不固定索礼",
            },
        }

    def room_summary(
        self,
        *,
        room: tuple[str, str] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Return bounded session-level presence summary for world_state projection."""
        now_ts = float(time.time() if now is None else now)
        entries = list(self._recent_entries)
        if room and room[0] and room[1]:
            entries = [item for item in entries if (item["platform"], item["room_id"]) == room]
        capabilities = self.entry_capabilities()
        summary: dict[str, Any] = {
            "session_id": self.session_id,
            "session_started_at": self.started_at,
            "as_of": now_ts,
            "has_trusted_entry_feed": len(entries) > 0,
            "trusted_entry_count": len(entries),
            "native_entry_supported_platforms": [
                item["platform"] for item in capabilities if item.get("native_entry_supported")
            ],
            "recent_trusted_entries": [
                {
                    "uid": item["uid"],
                    "display_name": item["display_name"],
                    "source": item["source"],
                    "entered_at": item["entered_at"],
                    "event_id": item["event_id"],
                }
                for item in entries[-8:]
            ],
            "session_viewer_count": len(self._viewers),
            "disconnected_at": self.disconnected_at,
        }
        if room and room[0]:
            room_cap = self.entry_capability_for(room[0])
            summary["native_entry_supported"] = bool(room_cap.get("native_entry_supported"))
            if not summary["native_entry_supported"]:
                summary["entry_unavailable_reason"] = str(
                    room_cap.get("unavailable_reason") or DEFAULT_ENTRY_UNAVAILABLE_REASON
                )
        return summary
