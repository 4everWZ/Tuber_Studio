"""Character-agnostic anti-template guardrails and volatile prompt tail builders."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

VOLATILE_RULE_ANCHOR = (
    "动笔前先核对系统规则：判断是否跳过、避免重复开头模板、看不到图片/卡片绝不编造、不虚构未发生的事实"
)
MEDIA_ANTI_HALLUCINATION_CUE = (
    "对方附带了图片或卡片，但你当前看不到具体画面/内容；如被问及请直说看不到，绝不要猜测或编造画面细节。"
)

_WEEKDAYS_ZH = ("一", "二", "三", "四", "五", "六", "日")
_KAOMOJI_RE = re.compile(
    r"(?:"
    r"[\U0001F300-\U0001FAFF\u2600-\u27BF]"
    r"|[（(][^（）()\n]{1,16}[▽◡∀ﾟω・•̀́✧≧≦＞＜＾｀´⊙◎_<>oO*^~～\-][^)（）\n]{0,8}[）)]"
    r"|[ヽヾ╰╮╯╰ง][（(][^()\n]{1,16}[）)][ノง]?"
    r"|\b(?:QAQ|TAT|OwO|UwU|Orz|orz|XD)\b"
    r"|(?:[>＜]\s*[_\-﹏ω]\s*[<＞]|[\^＾]\s*[_\-﹏ω]\s*[\^＾]|[TＴ]\s*[_﹏]\s*[TＴ])"
    r")"
)
_TILDE_RE = re.compile(r"[～~]")


def _safe_zone(tz_name: str | None):
    name = str(tz_name or "Asia/Taipei").strip() or "Asia/Taipei"
    try:
        return ZoneInfo(name), name
    except Exception:
        try:
            return ZoneInfo("Asia/Taipei"), "Asia/Taipei"
        except Exception:
            return UTC, "UTC"


def format_volatile_clock(tz_name: str = "Asia/Taipei", now: datetime | None = None) -> str:
    """Format exact minute-level local time for placement at the volatile user tail."""
    zone, resolved_name = _safe_zone(tz_name)
    current = now.astimezone(zone) if now is not None else datetime.now(zone)
    weekday = _WEEKDAYS_ZH[current.weekday()]
    return f"[当前时间] {current.strftime('%Y年%m月%d日 %H:%M')} 星期{weekday}（{resolved_name}）"


def _parse_unix_ts(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        ts = value.timestamp()
    else:
        try:
            ts = float(value)
        except (TypeError, ValueError):
            return None
    return ts if math.isfinite(ts) and ts > 0 else None


def format_relative_elapsed(
    ts: float | int | datetime | None,
    *,
    now: float | datetime | None = None,
    tz_name: str = "Asia/Taipei",
    include_hm: bool = True,
) -> str:
    """Format a unix timestamp as concise Chinese relative elapsed time."""
    target_ts = _parse_unix_ts(ts)
    if target_ts is None:
        return ""
    zone, _ = _safe_zone(tz_name)
    if isinstance(now, datetime):
        now_ts = now.timestamp()
    elif now is not None:
        parsed_now = _parse_unix_ts(now)
        if parsed_now is None:
            return ""
        now_ts = parsed_now
    else:
        now_ts = datetime.now(zone).timestamp()

    delta = now_ts - target_ts
    if delta < -60:
        return ""
    delta = max(0.0, delta)
    if delta < 120:
        return "刚刚"
    if delta < 3600:
        return f"{int(delta // 60)}分钟前"
    if delta < 86400:
        hours = int(delta // 3600)
        minutes = int((delta % 3600) // 60)
        if hours < 6 and minutes > 0:
            return f"{hours}小时{minutes}分钟前"
        return f"{hours}小时前"
    local_dt = datetime.fromtimestamp(target_ts, tz=zone)
    days = int(delta // 86400)
    if days < 7:
        hours = int((delta % 86400) // 3600)
        hour_part = f"{hours}小时" if hours > 0 else ""
        date_fmt = "%Y-%m-%d %H:%M" if include_hm else "%Y-%m-%d"
        return f"{days}天{hour_part}前（{local_dt.strftime(date_fmt)}）"
    return f"{days}天前（{local_dt.strftime('%Y-%m-%d')}）"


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


def _clean_text(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _extract_opening(text: str, width: int = 12) -> str:
    cleaned = _clean_text(text)
    if not cleaned:
        return ""
    return cleaned[: max(8, min(12, width))]


def _normalize_live_recent(live_recent: Iterable[Any]) -> list[tuple[float, str]]:
    items: list[tuple[float, str]] = []
    for idx, entry in enumerate(live_recent or ()):
        if isinstance(entry, dict):
            raw = entry.get("text") or entry.get("spoken_text") or entry.get("reply_text") or ""
        else:
            raw = str(entry or "")
        cleaned = _clean_text(raw)
        if cleaned:
            items.append((float(idx), cleaned))
    return items


def _query_table_texts(
    store: Any,
    *,
    table: str,
    text_col: str,
    ts_expr: str,
    status_clause: str,
    account_id: str,
    character_id: str,
    limit: int,
) -> list[tuple[float, str]]:
    if not _has_table(store, table):
        return []
    clauses = [status_clause, f"COALESCE(TRIM({text_col}), '') <> ''"]
    params: list[Any] = []
    if character_id and _has_column(store, table, "character_id"):
        clauses.append("character_id = ?")
        params.append(character_id)
    if account_id and _has_column(store, table, "account_id"):
        clauses.append("account_id = ?")
        params.append(account_id)
    sql = (
        f"SELECT {text_col} AS body, COALESCE({ts_expr}, 0) AS ts "
        f"FROM {table} WHERE {' AND '.join(clauses)} "
        f"ORDER BY ts DESC, id DESC LIMIT ?"
    )
    params.append(int(limit))
    rows = store.all(sql, tuple(params))
    results: list[tuple[float, str]] = []
    for row in rows:
        cleaned = _clean_text(row["body"] if isinstance(row, dict) or hasattr(row, "keys") else row[0])
        if cleaned:
            ts = float((row["ts"] if isinstance(row, dict) or hasattr(row, "keys") else row[1]) or 0.0)
            results.append((ts, cleaned))
    return results


def recent_delivered_texts(
    store: Any,
    *,
    account_id: str = "",
    character_id: str = "",
    channel: str = "",
    limit: int = 12,
    live_recent: Iterable[Any] = (),
) -> list[str]:
    """Return up to ``limit`` recently delivered/played texts in chronological order (oldest -> newest)."""
    if limit <= 0:
        return []
    normalized = str(channel or "").strip().lower()
    live_items = _normalize_live_recent(live_recent)
    if normalized in {"live", "live_room"}:
        if live_items:
            return [text for _, text in live_items[-limit:]]
        rows = _query_table_texts(
            store,
            table="jobs",
            text_col="text",
            ts_expr="updated_at",
            status_clause="status = 'played'",
            account_id="",
            character_id=character_id,
            limit=limit,
        )
        rows.reverse()
        return [text for _, text in rows[-limit:]]

    collected: list[tuple[float, str]] = []
    if normalized in {"", "all", "comment", "comments"}:
        collected.extend(
            _query_table_texts(
                store,
                table="browsing_intents",
                text_col="text",
                ts_expr="updated_at",
                status_clause="status = 'published' AND kind IN ('top_level', 'reply_public', 'comment')",
                account_id=account_id,
                character_id=character_id,
                limit=limit,
            )
        )
        collected.extend(
            _query_table_texts(
                store,
                table="drafts",
                text_col="text",
                ts_expr="updated_at",
                status_clause="status = 'published'",
                account_id=account_id,
                character_id=character_id,
                limit=limit,
            )
        )
    if normalized in {"", "all", "dm", "direct_message", "direct_messages"}:
        collected.extend(
            _query_table_texts(
                store,
                table="dm_drafts",
                text_col="text",
                ts_expr="updated_at",
                status_clause="status = 'published'",
                account_id=account_id,
                character_id=character_id,
                limit=limit,
            )
        )
    if normalized in {"", "all", "dynamic", "dynamics"}:
        collected.extend(
            _query_table_texts(
                store,
                table="dynamic_posts",
                text_col="content",
                ts_expr="COALESCE(published_at, updated_at, created_at)",
                status_clause="status = 'published'",
                account_id=account_id,
                character_id=character_id,
                limit=limit,
            )
        )
    if normalized in {"", "all", "owner_chat", "operator_chat", "chat"} and _has_table(store, "operator_chat_turns"):
        clauses = ["COALESCE(TRIM(result), '') <> ''"]
        params: list[Any] = []
        if character_id and _has_column(store, "operator_chat_turns", "character_id"):
            clauses.append("character_id = ?")
            params.append(character_id)
        rows = store.all(
            f"SELECT result, COALESCE(created_at, 0) AS ts FROM operator_chat_turns "
            f"WHERE {' AND '.join(clauses)} ORDER BY ts DESC LIMIT ?",
            (*params, int(limit)),
        )
        for row in rows:
            raw_result = row["result"]
            text = ""
            if isinstance(raw_result, str) and raw_result.strip().startswith("{"):
                try:
                    parsed = json.loads(raw_result)
                    text = str(parsed.get("reply") or parsed.get("text") or "")
                except Exception:
                    text = raw_result
            else:
                text = str(raw_result or "")
            cleaned = _clean_text(text)
            if cleaned:
                collected.append((float(row["ts"] or 0.0), cleaned))

    if live_items:
        base_ts = max((ts for ts, _ in collected), default=0.0) + 1.0
        for offset, text in live_items:
            collected.append((base_ts + offset, text))

    collected.sort(key=lambda item: item[0])
    # Deduplicate consecutive identical texts while preserving chronological tail.
    deduped: list[str] = []
    for _, text in collected:
        if not deduped or deduped[-1] != text:
            deduped.append(text)
    return deduped[-limit:]


def recent_openings(
    store: Any,
    *,
    account_id: str = "",
    character_id: str = "",
    channel: str = "",
    limit: int = 12,
    live_recent: Iterable[Any] = (),
) -> list[str]:
    """Return leading 8-12 char openings from recent delivered/played replies (most recent first)."""
    texts = recent_delivered_texts(
        store,
        account_id=account_id,
        character_id=character_id,
        channel=channel,
        limit=limit,
        live_recent=live_recent,
    )
    openings: list[str] = []
    seen: set[str] = set()
    for text in reversed(texts):
        opening = _extract_opening(text, width=12)
        if opening and opening not in seen:
            seen.add(opening)
            openings.append(opening)
        if len(openings) >= limit:
            break
    return openings


def expression_budget_hint(
    recent_texts: Iterable[Any],
    *,
    character: dict[str, Any] | None = None,
    openings: Iterable[str] | None = None,
) -> str:
    """Count kaomoji/tildes/catchphrases across the last 10 replies and emit concise quota guidance."""
    cleaned_texts = [_clean_text(item.get("text") if isinstance(item, dict) else item) for item in (recent_texts or ())]
    cleaned_texts = [text for text in cleaned_texts if text]
    window = cleaned_texts[-10:]

    resolved_openings: list[str] = []
    seen_openings: set[str] = set()
    opening_source = openings if openings is not None else (_extract_opening(t, width=12) for t in reversed(cleaned_texts))
    for item in opening_source:
        snippet = _extract_opening(str(item or ""), width=12)
        if snippet and snippet not in seen_openings:
            seen_openings.add(snippet)
            resolved_openings.append(snippet)
        if len(resolved_openings) >= 12:
            break

    if not window and not resolved_openings:
        return ""

    kaomoji_count = sum(1 for text in window if _KAOMOJI_RE.search(text))
    tilde_count = sum(1 for text in window if _TILDE_RE.search(text))

    style = (character or {}).get("style") or {}
    catchphrases = [str(phrase).strip() for phrase in (style.get("catchphrases") or ()) if str(phrase).strip()]
    catchphrase_count = 0
    matched_phrases: list[str] = []
    if catchphrases:
        for text in window:
            hit = False
            for phrase in catchphrases:
                if phrase in text:
                    hit = True
                    if phrase not in matched_phrases:
                        matched_phrases.append(phrase)
            if hit:
                catchphrase_count += 1

    parts: list[str] = []
    if resolved_openings:
        sample = " / ".join(f"「{item}」" for item in resolved_openings[:6])
        parts.append(f"避免复用近期开头模板：{sample}")

    suppressions: list[str] = []
    if kaomoji_count >= 1:
        suppressions.append(f"近{len(window)}条已含颜文字/表情符号({kaomoji_count}/10)，本轮禁用颜文字和emoji")
    if tilde_count >= 1:
        suppressions.append(f"近{len(window)}条已用波浪号({tilde_count}/10)，本轮禁用「～」「~」")
    if catchphrase_count >= 2:
        overused = "、".join(f"「{p}」" for p in matched_phrases[:4]) or "角色口头禅"
        suppressions.append(f"近{len(window)}条口头禅出现{catchphrase_count}/10次，本轮禁用{overused}")
    if suppressions:
        parts.append("；".join(suppressions))
    elif window:
        parts.append("保持自然起句，口头禅与符号克制使用")

    return "[表达防模板提示] " + "；".join(parts)


def build_anti_template_hint(
    store: Any,
    *,
    account_id: str = "",
    character_id: str = "",
    channel: str = "",
    character: dict[str, Any] | None = None,
    live_recent: Iterable[Any] = (),
    limit: int = 12,
) -> str:
    """Load recent delivered texts from ``store`` and render ``expression_budget_hint``."""
    texts = recent_delivered_texts(
        store,
        account_id=account_id,
        character_id=character_id,
        channel=channel,
        limit=limit,
        live_recent=live_recent,
    )
    openings = recent_openings(
        store,
        account_id=account_id,
        character_id=character_id,
        channel=channel,
        limit=limit,
        live_recent=live_recent,
    )
    return expression_budget_hint(texts, character=character, openings=openings)


def build_volatile_tail(
    *,
    anti_template_hint: str = "",
    unreadable_media: bool = False,
    local_clock: str = "",
    activity_recency: str = "",
    include_rule_anchor: bool = True,
) -> str:
    """Assemble high-churn prompt directives to append at the end of user messages."""
    lines: list[str] = []
    if unreadable_media:
        lines.append(MEDIA_ANTI_HALLUCINATION_CUE)
    if anti_template_hint and anti_template_hint.strip():
        lines.append(anti_template_hint.strip())
    if local_clock and local_clock.strip():
        lines.append(local_clock.strip())
    if activity_recency and activity_recency.strip():
        lines.append(activity_recency.strip())
    if include_rule_anchor:
        lines.append(VOLATILE_RULE_ANCHOR)
    return "\n".join(lines)
