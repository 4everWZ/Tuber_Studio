"""Dynamic post deduplication, active-hour gating, and closeout quota helpers."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from typing import Any

from ....core.time import safe_zone
from ....infra.platforms.bilibili.urls import COMMENT_ID

DYNAMIC_SOURCE_COOLDOWN_SECONDS = 7 * 86400
DYNAMIC_ACTIVE_START = (9, 0)
DYNAMIC_ACTIVE_END = (23, 30)
_ACTIVE_DYNAMIC_STATUSES = (
    "pending_review",
    "approved",
    "publishing",
    "publish_uncertain",
    "published",
)


def next_dynamic_active_timestamp(now_ts: float, tz_name: str = "Asia/Shanghai") -> float | None:
    """Return None when inside 09:00-23:30 local time, else Unix ts of next 09:00."""
    zone, _ = safe_zone(tz_name)
    current = datetime.fromtimestamp(now_ts, zone)
    start_dt = current.replace(
        hour=DYNAMIC_ACTIVE_START[0],
        minute=DYNAMIC_ACTIVE_START[1],
        second=0,
        microsecond=0,
    )
    end_dt = current.replace(
        hour=DYNAMIC_ACTIVE_END[0],
        minute=DYNAMIC_ACTIVE_END[1],
        second=0,
        microsecond=0,
    )
    if start_dt <= current < end_dt:
        return None
    if current < start_dt:
        return start_dt.timestamp()
    return (start_dt + timedelta(days=1)).timestamp()


def has_enabled_closeout_schedule(store: Any) -> bool:
    """Return True when any enabled schedule requests a closeout dynamic."""
    if store is None:
        return False
    try:
        rows = store.all("SELECT closeout FROM operation_schedules WHERE enabled=1")
    except Exception:
        return False
    for row in rows:
        raw = row.get("closeout") if isinstance(row, dict) else row["closeout"]
        if not raw:
            continue
        try:
            cfg = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            continue
        if isinstance(cfg, dict) and str(cfg.get("dynamic_mode") or "off") in {"automatic", "review"}:
            return True
    return False


def recent_consumed_source_ids(
    store: Any,
    *,
    account_id: str,
    character_id: str,
    cooldown_seconds: float = DYNAMIC_SOURCE_COOLDOWN_SECONDS,
    now: float | None = None,
) -> set[str]:
    """Return source IDs already used by active or published dynamics in cooldown window."""
    if store is None or not account_id or not character_id:
        return set()
    ref_now = time.time() if now is None else float(now)
    cutoff = ref_now - max(0.0, float(cooldown_seconds))
    placeholders = ",".join("?" for _ in _ACTIVE_DYNAMIC_STATUSES)
    rows = store.all(
        f"SELECT source_ids, sources FROM dynamic_posts "
        f"WHERE account_id=? AND character_id=? AND status IN ({placeholders}) AND created_at>=?",
        (str(account_id), str(character_id), *_ACTIVE_DYNAMIC_STATUSES, cutoff),
    )
    consumed: set[str] = set()
    for row in rows:
        for field in ("source_ids", "sources"):
            raw = row.get(field) if isinstance(row, dict) else row[field]
            if not raw:
                continue
            try:
                parsed = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError):
                continue
            if not isinstance(parsed, list):
                continue
            for item in parsed:
                if isinstance(item, str) and item:
                    consumed.add(item)
                elif isinstance(item, dict) and item.get("id"):
                    consumed.add(str(item["id"]))
    return consumed


def filter_auto_dynamic_sources(
    sources: list[dict[str, Any]],
    *,
    consumed_ids: set[str],
    bound_ids: tuple[str, ...] | list[str] = (),
) -> list[dict[str, Any]]:
    """Filter out already-consumed sources and noisy system_evolution items from auto pool."""
    bound = set(bound_ids or ())
    kept: list[dict[str, Any]] = []
    for source in sources:
        sid = str(source.get("id") or "")
        if sid and sid in bound:
            kept.append(source)
            continue
        if source.get("type") == "public_observation" and source.get("observation_kind") == "system_evolution":
            continue
        if sid and sid in consumed_ids:
            continue
        kept.append(source)
    return kept


def summarize_dynamic_text(text: str, *, max_chars: int = 80) -> str:
    """Return a single-line compact preview of a published dynamic post."""
    clean = " ".join(str(text or "").split()).strip()
    if len(clean) <= max_chars:
        return clean
    return clean[: max_chars - 1].rstrip() + "…"


def build_recent_post_entries(
    candidates: list[dict[str, Any]],
    *,
    decode_fn: Any,
    has_legacy_lineage_fn: Any,
    preference: dict[str, Any],
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Filter eligible published posts and project timestamp, summary, and source_ids."""
    entries: list[dict[str, Any]] = []
    for raw in candidates:
        post = decode_fn(raw)
        if not COMMENT_ID.fullmatch(str((post.get("receipt") or {}).get("dynamic_id"))):
            continue
        if has_legacy_lineage_fn(post) or json.loads(post.get("context_sources") or "[]"):
            continue
        if any(
            source.get("memory_version")
            or source.get("memory_dependencies")
            or (
                source["id"].startswith(("memory:", "experience:", "incident:"))
                and (
                    not preference["enabled"]
                    or source.get("memory_preference_revision", 0) != preference["revision"]
                )
            )
            for source in post["sources"]
        ):
            continue
        entries.append(
            {
                "published_at": post["published_at"],
                "summary": summarize_dynamic_text(post.get("content", "")),
                "source_ids": list(post.get("source_ids") or ()),
            }
        )
        if len(entries) >= limit:
            break
    return entries


def check_quiet_gate(policy: dict[str, Any], tz_name: str, *, now: float | None = None) -> dict[str, Any] | None:
    """Return wait decision overrides when dynamic quiet window is active."""
    if not policy.get("quiet_window_enabled"):
        return None
    ref_now = time.time() if now is None else float(now)
    next_active = next_dynamic_active_timestamp(ref_now, tz_name)
    if next_active is None:
        return None
    return {
        "reason": "当前处于动态夜间静默时段（23:30–09:00），顺延至次日 09:00 评估",
        "next_evaluation_seconds": max(60, int(next_active - ref_now)),
    }


def apply_auto_source_dedup_guard(data: dict[str, Any], consumed_ids: set[str]) -> dict[str, Any]:
    """Convert an auto dynamic post into wait if all chosen source_ids were recently posted."""
    source_ids = [str(item) for item in (data.get("source_ids") or ()) if str(item)]
    if data.get("action") == "post" and source_ids and all(sid in consumed_ids for sid in source_ids):
        return {
            **data,
            "action": "wait",
            "reason": "所选素材近期已发布过动态，跳过重复分享",
            "content": "",
            "source_ids": [],
            "link_source_ids": [],
            "mentions": [],
            "points": [],
            "illustration": "none",
        }
    return data


def find_related_posts(
    store: Any,
    *,
    character: dict[str, Any],
    account: str,
    sources: list[dict[str, Any]],
    decode_fn: Any,
    valid_sources_fn: Any,
    source_links_fn: Any,
) -> list[dict[str, Any]]:
    """Find pending or published dynamics sharing source IDs or links with candidate sources."""
    if not sources or not account:
        return []
    ids = json.dumps([source["id"] for source in sources], ensure_ascii=False, sort_keys=True)
    resources = json.dumps(
        sorted({link.partition("#")[0] for source in sources for link in source_links_fn(source)}),
        ensure_ascii=False,
        sort_keys=True,
    )
    history: list[dict[str, Any]] = []
    for shared in (False, True):
        candidates = store.all(
            "SELECT * FROM dynamic_posts p WHERE account_id=? AND character_id=? "
            "AND status IN ('pending_review','approved','publishing','publish_uncertain','published') "
            "AND COALESCE(status='published',0)=? "
            "AND (status!='published' OR json_extract(receipt,'$.dynamic_id') IS NOT NULL) "
            "AND EXISTS (SELECT 1 FROM json_each(p.sources) s WHERE "
            "json_extract(s.value,'$.id') IN (SELECT value FROM json_each(?)) OR "
            "substr(json_extract(s.value,'$.source_url') || '#', 1, "
            "instr(json_extract(s.value,'$.source_url') || '#','#')-1) IN (SELECT value FROM json_each(?)) OR "
            "EXISTS (SELECT 1 FROM json_each(json_extract(s.value,'$.public_sources')) r "
            "WHERE 'https://www.bilibili.com/video/'||json_extract(r.value,'$.bvid') "
            "IN (SELECT value FROM json_each(?)))) ORDER BY updated_at DESC LIMIT 12",
            (account, character["id"], int(shared), ids, resources, resources),
        )
        found = 0
        for row in candidates:
            row = decode_fn(row)
            if shared and not COMMENT_ID.fullmatch(str((row.get("receipt") or {}).get("dynamic_id"))):
                continue
            if not valid_sources_fn(row | {"character_version": character["version"]}):
                continue
            history.append(
                {
                    "status": "shared" if shared else "pending",
                    "occurred_at": row["published_at"] if shared else row["created_at"],
                    "source_ids": row["source_ids"],
                    "resources": sorted({link for source in row["sources"] for link in source_links_fn(source)}),
                }
            )
            found += 1
            if found == 4:
                break
    return history

