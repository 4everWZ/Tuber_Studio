"""Objective temporal primitives, recency hints, and volatile prompt tail builders."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ...core.time import (
    COARSE_PERIOD_BANDS,
    _parse_unix_ts,
    coarse_period_for_hour,
    format_relative_elapsed,
    safe_zone,
)

VOLATILE_RULE_ANCHOR = (
    "动笔前核对系统规则：判断是否跳过、看不到图片/卡片绝不编造、不虚构未发生的事实"
)
MEDIA_ANTI_HALLUCINATION_CUE = (
    "对方附带了图片或卡片，但你当前看不到具体画面/内容；如被问及请直说看不到，绝不要猜测或编造画面细节。"
)

_WEEKDAYS_ZH = ("一", "二", "三", "四", "五", "六", "日")


def format_volatile_clock(tz_name: str = "Asia/Taipei", now: datetime | None = None) -> str:
    """Format exact minute-level local time for placement at the volatile user tail."""
    zone, resolved_name = safe_zone(tz_name)
    current = now.astimezone(zone) if now is not None else datetime.now(zone)
    weekday = _WEEKDAYS_ZH[current.weekday()]
    return f"[当前时间] {current.strftime('%Y年%m月%d日 %H:%M')} 星期{weekday}（{resolved_name}）"


def _has_table(store: Any, table: str) -> bool:
    if store is None:
        return False
    try:
        return store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)) is not None
    except Exception:
        return False


def _has_column(store: Any, table: str, column: str) -> bool:
    if store is None:
        return False
    try:
        rows = store.all(f"PRAGMA table_info({table})")
    except Exception:
        return False
    for row in rows:
        name = row["name"] if isinstance(row, dict) or hasattr(row, "keys") else row[1]
        if name == column:
            return True
    return False


def _max_table_ts(
    store: Any,
    *,
    table: str,
    ts_expr: str,
    where: str,
    account_id: str,
    character_id: str,
) -> float | None:
    if not _has_table(store, table):
        return None
    clauses = [where]
    params: list[Any] = []
    if character_id and _has_column(store, table, "character_id"):
        clauses.append("character_id = ?")
        params.append(character_id)
    if account_id and _has_column(store, table, "account_id"):
        clauses.append("account_id = ?")
        params.append(account_id)
    row = store.one(
        f"SELECT MAX({ts_expr}) AS max_ts FROM {table} WHERE {' AND '.join(clauses)}",
        tuple(params),
    )
    if not row:
        return None
    raw = row["max_ts"] if isinstance(row, dict) or hasattr(row, "keys") else row[0]
    return _parse_unix_ts(raw)


def build_activity_recency_hint(
    store: Any,
    *,
    account_id: str = "",
    character_id: str = "",
    tz_name: str = "Asia/Taipei",
    now: float | datetime | None = None,
) -> str:
    """Build deterministic activity recency facts from verified platform/browsing timestamps."""
    if store is None:
        return ""
    dyn_ts = _max_table_ts(
        store,
        table="dynamic_posts",
        ts_expr="COALESCE(published_at, updated_at)",
        where="status = 'published' AND json_extract(receipt, '$.dynamic_id') IS NOT NULL",
        account_id=account_id,
        character_id=character_id,
    )
    intent_comment_ts = _max_table_ts(
        store,
        table="browsing_intents",
        ts_expr="updated_at",
        where="status = 'published' AND kind IN ('top_level', 'reply_public', 'comment')",
        account_id=account_id,
        character_id=character_id,
    )
    draft_comment_ts = _max_table_ts(
        store,
        table="drafts",
        ts_expr="updated_at",
        where="status = 'published'",
        account_id=account_id,
        character_id=character_id,
    )
    comment_candidates = [ts for ts in (intent_comment_ts, draft_comment_ts) if ts is not None]
    comment_ts = max(comment_candidates) if comment_candidates else None
    watch_ts = _max_table_ts(
        store,
        table="browsing_video_progress",
        ts_expr="updated_at",
        where="read_state IN ('complete', 'viewed')",
        account_id=account_id,
        character_id=character_id,
    )

    parts: list[str] = []
    for label, ts in (
        ("上次发动态", dyn_ts),
        ("上次发评论", comment_ts),
        ("上次刷视频", watch_ts),
    ):
        if elapsed := format_relative_elapsed(ts, now=now, tz_name=tz_name):
            parts.append(f"{label}：{elapsed}")
    if not parts:
        return ""
    return "[近期活跃时间线] " + "；".join(parts)


def build_volatile_tail(
    *,
    unreadable_media: bool = False,
    local_clock: str = "",
    activity_recency: str = "",
    include_rule_anchor: bool = True,
    **kwargs: Any,
) -> str:
    """Assemble high-churn objective prompt directives to append at the end of user messages."""
    del kwargs
    lines: list[str] = []
    if unreadable_media:
        lines.append(MEDIA_ANTI_HALLUCINATION_CUE)
    if local_clock and local_clock.strip():
        lines.append(local_clock.strip())
    if activity_recency and activity_recency.strip():
        lines.append(activity_recency.strip())
    if include_rule_anchor:
        lines.append(VOLATILE_RULE_ANCHOR)
    return "\n".join(lines)


__all__ = [
    "COARSE_PERIOD_BANDS",
    "MEDIA_ANTI_HALLUCINATION_CUE",
    "VOLATILE_RULE_ANCHOR",
    "build_activity_recency_hint",
    "build_volatile_tail",
    "coarse_period_for_hour",
    "format_relative_elapsed",
    "format_volatile_clock",
    "safe_zone",
]
