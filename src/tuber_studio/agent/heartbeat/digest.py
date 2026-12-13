"""Daily operations digest aggregation and HeartbeatEvent formatting."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .bus import HeartbeatEvent
from .state import HeartbeatStateStore


def _has_table(store: Any, table: str) -> bool:
    try:
        return store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)) is not None
    except Exception:
        return False


def _has_column(store: Any, table: str, column: str) -> bool:
    try:
        return any(row[1] == column for row in store.db.execute(f"PRAGMA table_info({table})"))
    except Exception:
        return False


def _count_window(
    store: Any,
    table: str,
    *,
    where: str,
    ts_expr: str,
    start: float,
    end: float,
    account_id: str,
    params: tuple[Any, ...] = (),
) -> int:
    if not _has_table(store, table):
        return 0
    clauses = [where, f"COALESCE({ts_expr}, 0) >= ?", f"COALESCE({ts_expr}, 0) < ?"]
    query_params: list[Any] = [*params, float(start), float(end)]
    if account_id and _has_column(store, table, "account_id"):
        clauses.append("account_id = ?")
        query_params.append(account_id)
    row = store.one(f"SELECT COUNT(*) AS n FROM {table} WHERE {' AND '.join(clauses)}", tuple(query_params))
    return int(row["n"]) if row else 0


def _stats_24h_summary(store: Any, account_id: str, now: float) -> tuple[dict[str, int] | None, dict[str, Any] | None]:
    if not _has_table(store, "account_stat_snapshots"):
        return None, None
    acct_clause = "account_id = ? AND " if account_id else ""
    acct_args: tuple[Any, ...] = (account_id,) if account_id else ()
    latest = store.one(
        f"SELECT id, captured_at, follower, following, archive_views, total_likes "
        f"FROM account_stat_snapshots WHERE {acct_clause}captured_at <= ? "
        "ORDER BY captured_at DESC, id DESC LIMIT 1",
        (*acct_args, float(now)),
    )
    if latest is None:
        return None, None
    baseline = store.one(
        f"SELECT id, captured_at, follower, following, archive_views, total_likes "
        f"FROM account_stat_snapshots WHERE {acct_clause}captured_at <= ? "
        "ORDER BY captured_at DESC, id DESC LIMIT 1",
        (*acct_args, float(now) - 86400.0),
    )
    if baseline is None:
        baseline = store.one(
            f"SELECT id, captured_at, follower, following, archive_views, total_likes "
            f"FROM account_stat_snapshots WHERE {acct_clause}captured_at >= ? AND captured_at < ? "
            "ORDER BY captured_at ASC, id ASC LIMIT 1",
            (*acct_args, float(now) - 172800.0, float(latest["captured_at"]) - 1.0),
        )
    snapshot_now = {
        "follower": int(latest["follower"] or 0),
        "total_likes": latest["total_likes"],
        "archive_views": latest["archive_views"],
    }
    if baseline is None or baseline["id"] == latest["id"]:
        return None, snapshot_now
    delta: dict[str, int] = {"follower_delta": int(latest["follower"] or 0) - int(baseline["follower"] or 0)}
    if latest["total_likes"] is not None and baseline["total_likes"] is not None:
        delta["total_likes_delta"] = int(latest["total_likes"]) - int(baseline["total_likes"])
    if latest["archive_views"] is not None and baseline["archive_views"] is not None:
        delta["archive_views_delta"] = int(latest["archive_views"]) - int(baseline["archive_views"])
    return delta, snapshot_now


def build_daily_digest_event(
    store: Any,
    state_store: HeartbeatStateStore,
    *,
    tz_name: str,
    daily_digest_enabled: bool,
    daily_digest_time: str,
    account_id: str,
    char_id: str,
    persisted_state: dict[str, Any],
    eval_res: dict[str, Any],
    now: float,
    force_brief: bool,
) -> HeartbeatEvent | None:
    """Build a once-per-day operations digest HeartbeatEvent when at/after `daily_digest_time`."""
    if not daily_digest_enabled or not daily_digest_time:
        return None
    try:
        zone = ZoneInfo(tz_name)
    except Exception:
        zone = ZoneInfo("Asia/Taipei")
    local_dt = datetime.fromtimestamp(float(now), zone)
    day_key = local_dt.date().isoformat()
    hh, mm = (int(part) for part in daily_digest_time.split(":"))
    if (local_dt.hour, local_dt.minute) < (hh, mm):
        return None
    dedup_key = f"daily_digest:{account_id}:{day_key}"
    if state_store.is_dedup_active(char_id, account_id, dedup_key, now=now):
        return None

    today_start = datetime(local_dt.year, local_dt.month, local_dt.day, tzinfo=zone)
    yesterday_dt = today_start - timedelta(days=1)
    y_start = yesterday_dt.timestamp()
    y_end = today_start.timestamp()
    yesterday_key = yesterday_dt.date().isoformat()

    replies = _count_window(
        store,
        "browsing_intents",
        where="status='published' AND kind IN ('top_level','reply_public','comment')",
        ts_expr="updated_at",
        start=y_start,
        end=y_end,
        account_id=account_id,
    ) + _count_window(
        store,
        "drafts",
        where="status='published'",
        ts_expr="updated_at",
        start=y_start,
        end=y_end,
        account_id=account_id,
    )
    dms = _count_window(
        store,
        "dm_drafts",
        where="status='published'",
        ts_expr="updated_at",
        start=y_start,
        end=y_end,
        account_id=account_id,
    )
    dynamics = _count_window(
        store,
        "dynamic_posts",
        where="status='published'",
        ts_expr="COALESCE(published_at, updated_at)",
        start=y_start,
        end=y_end,
        account_id=account_id,
    )
    likes = _count_window(
        store,
        "browsing_intents",
        where="status='published' AND kind IN ('comment_like','video_like','dynamic_like')",
        ts_expr="updated_at",
        start=y_start,
        end=y_end,
        account_id=account_id,
    )
    coins = _count_window(
        store,
        "browsing_intents",
        where="status='published' AND kind IN ('video_coin','coin')",
        ts_expr="updated_at",
        start=y_start,
        end=y_end,
        account_id=account_id,
    )
    stats_delta, stats_snapshot = _stats_24h_summary(store, account_id, now)
    active_faults = set(persisted_state.get("active_faults") or {}) | {k for k, _ in eval_res["fault_events"]}
    recent_fault_pulses = _count_window(
        store,
        "agent_heartbeat_pulses",
        where="severity='urgent'",
        ts_expr="created_at",
        start=float(now) - 86400.0,
        end=float(now) + 1.0,
        account_id=account_id,
    )
    fault_count = len(active_faults) + len(eval_res["attention_events"]) + recent_fault_pulses

    total_delivered = replies + dms + dynamics + likes + coins
    if total_delivered == 0 and stats_delta is None and stats_snapshot is None and fault_count == 0 and not force_brief:
        return None

    parts = [
        f"{yesterday_key} 运营日报：送达评论 {replies}、私信 {dms}、动态 {dynamics}、点赞 {likes}、投币 {coins}"
    ]
    if stats_delta is not None:
        delta_bits = [f"粉丝 {stats_delta['follower_delta']:+d}"]
        if "total_likes_delta" in stats_delta:
            delta_bits.append(f"获赞 {stats_delta['total_likes_delta']:+d}")
        if "archive_views_delta" in stats_delta:
            delta_bits.append(f"播放 {stats_delta['archive_views_delta']:+d}")
        parts.append("24h变化：" + "、".join(delta_bits))
    elif stats_snapshot is not None:
        parts.append(f"当前粉丝 {stats_snapshot['follower']}")
    parts.append(f"故障异常 {fault_count} 项" if fault_count > 0 else "运行平稳无异常")

    return HeartbeatEvent(
        kind="daily_digest",
        source="daily_digest",
        dedup_key=dedup_key,
        severity="info",
        title=f"{yesterday_key} 运营日报",
        summary="；".join(parts) + "。",
        payload={
            "day_key": day_key,
            "yesterday_key": yesterday_key,
            "delivered": {
                "replies": replies,
                "dms": dms,
                "dynamics": dynamics,
                "likes": likes,
                "coins": coins,
            },
            "stats_delta": stats_delta,
            "stats_snapshot": stats_snapshot,
            "faults": {
                "active": sorted(active_faults),
                "recent_urgent_pulses": recent_fault_pulses,
                "total": fault_count,
            },
        },
        created_at=now,
    )


def build_daily_digest_view(
    store: Any,
    state_store: HeartbeatStateStore,
    *,
    tz_name: str,
    daily_digest_enabled: bool,
    daily_digest_time: str,
    account_id: str,
    char_id: str,
    persisted_state: dict[str, Any],
    eval_res: dict[str, Any],
    latest_pulse: dict[str, Any] | None,
    now: float,
) -> dict[str, Any]:
    """Build a read-only daily operations digest view without mutating dedup state."""
    try:
        zone = ZoneInfo(tz_name)
    except Exception:
        zone = ZoneInfo("Asia/Taipei")
        tz_name = "Asia/Taipei"
    day_key = datetime.fromtimestamp(float(now), zone).date().isoformat()
    digest_event = build_daily_digest_event(
        store,
        state_store,
        tz_name=tz_name,
        daily_digest_enabled=True,
        daily_digest_time="00:00",
        account_id=account_id,
        char_id=char_id,
        persisted_state=persisted_state,
        eval_res=eval_res,
        now=now,
        force_brief=True,
    )
    payload = dict(digest_event.payload) if digest_event is not None else {}
    dedup_key = f"daily_digest:{account_id}:{day_key}"
    return {
        "enabled": daily_digest_enabled,
        "daily_digest_enabled": daily_digest_enabled,
        "daily_digest_time": daily_digest_time,
        "timezone": tz_name,
        "character_id": char_id,
        "account_id": account_id,
        "day_key": payload.get("day_key", day_key),
        "yesterday_key": payload.get("yesterday_key"),
        "title": digest_event.title if digest_event is not None else f"{day_key} 运营日报",
        "summary": digest_event.summary if digest_event is not None else "",
        "delivered": payload.get("delivered") or {"replies": 0, "dms": 0, "dynamics": 0, "likes": 0, "coins": 0},
        "stats_delta": payload.get("stats_delta"),
        "stats_snapshot": payload.get("stats_snapshot"),
        "faults": payload.get("faults") or {"active": [], "recent_urgent_pulses": 0, "total": 0},
        "emitted_today": state_store.is_dedup_active(char_id, account_id, dedup_key, now=now),
        "latest_pulse": latest_pulse,
    }
