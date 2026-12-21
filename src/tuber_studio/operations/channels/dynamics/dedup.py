"""Dynamic post deduplication, active-hour gating, and editorial guardrails."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from typing import Any

from ....core.time import safe_zone
from ....infra.platforms.bilibili.urls import COMMENT_ID, VIDEO_ID
from .materials import published_reply_resource
from .normalization import _content_hash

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


def _source_events(sources):
    """Expose the selected events for matching, regardless of which links were displayed."""
    for source in sources:
        yield source
        if isinstance(source, dict) and source.get("type") == "operations_closeout":
            yield from source.get("events") or ()


def _history_source_ids(post):
    ids = list(post.get("source_ids") or ())
    ids.extend(item["id"] for item in _source_events(post["sources"]) if isinstance(item, dict) and item.get("id"))
    return list(dict.fromkeys(ids))


def watched_video_resource(source: str | dict[str, Any]) -> str:
    """Return the canonical BV id only for watched-video projections, never for comments or followups."""
    if isinstance(source, str):
        kind, _, resource = source.partition(":")
        return resource if kind in {"video", "watch"} and VIDEO_ID.fullmatch(resource) else ""
    if not isinstance(source, dict):
        return ""
    sid = str(source.get("id") or "")
    stype = str(source.get("type") or source.get("kind") or "")
    ref = source.get("reference") if isinstance(source.get("reference"), dict) else {}
    if stype in {"watched_video", "video_watch"} or sid.startswith("video:"):
        candidate = str((source.get("video") or {}).get("bvid") or ref.get("resource") or sid.removeprefix("video:")).strip()
        return candidate if VIDEO_ID.fullmatch(candidate) else ""
    if (stype == "closeout_event" and source.get("event_kind") == "watched_video") or sid.startswith("watch:"):
        candidate = str(ref.get("resource") or sid.removeprefix("watch:")).strip()
        return candidate if VIDEO_ID.fullmatch(candidate) else ""
    if stype == "public_observation" and source.get("observation_kind") == "watched_video_highlight":
        if ref.get("comment_id"):
            return ""
        candidate = str(ref.get("resource") or "").strip()
        return candidate if VIDEO_ID.fullmatch(candidate) else ""
    return ""


def _source_keys(source: str | dict[str, Any]) -> set[str]:
    """Match a public event across everyday, observation, and scheduled projections, never a whole thread."""
    sid = source if isinstance(source, str) else str(source.get("id") or "")
    keys = {sid} if sid else set()
    kind, _, resource = sid.partition(":")
    if bvid := watched_video_resource(source):
        keys.update((f"video:{bvid}", f"watch:{bvid}"))
    # A liked public comment and a read of that same comment refer to one
    # source, regardless of the root and whether a like receipt exists.
    if isinstance(source, dict) and source.get("type") == "public_comment":
        ref = source.get("reference") or {}
        if ref.get("resource") and COMMENT_ID.fullmatch(str(ref.get("comment_id") or "")):
            keys.add(f"comment-target:{ref['resource']}:{ref['comment_id']}")
    elif kind == "confirmed_like":
        target_resource, _, comment = resource.rpartition(":")
        if target_resource and COMMENT_ID.fullmatch(comment):
            keys.add(f"comment-target:{target_resource}:{comment}")
    if isinstance(source, dict) and source.get("type") == "published_reply":
        resource = published_reply_resource(source)
        receipt = str(source.get("receipt_id") or "")
        if resource and COMMENT_ID.fullmatch(receipt):
            keys.update((f"public_reply:{resource}:{receipt}", f"public_comment:{resource}:{receipt}"))
    return keys


def _consumed(source, keys):
    if not _source_keys(source) & keys:
        return False
    if isinstance(source, dict) and source.get("material_version"):
        prefix = f"material:{source['id']}:"
        versions = [key for key in keys if key.startswith(prefix)]
        if versions:
            return prefix + source["material_version"] in versions
        if source.get("type") == "watched_video" and (bvid := watched_video_resource(source)):
            if f"watch-raw:{bvid}" not in keys:
                obs_prefix = f"obs-watch-at:{bvid}:"
                obs_times = []
                for key in keys:
                    if key.startswith(obs_prefix):
                        try:
                            obs_times.append(float(key[len(obs_prefix):]))
                        except ValueError:
                            continue
                observed_at = source.get("observed_at")
                if obs_times and isinstance(observed_at, (int, float)) and float(observed_at) > max(obs_times):
                    return False
    return True


def dedupe_watched_video_projections(
    sources: list[dict[str, Any]],
    *,
    bound_ids: tuple[str, ...] | list[str] | set[str] = (),
) -> list[dict[str, Any]]:
    """Merge duplicate watched-video projections on the same BV, preferring rich watched_video records.

    Explicitly bound observation IDs, standalone observation items without a watched_video twin,
    and independent comments/followups on the same BV are all preserved.
    """
    bound = set(bound_ids or ())
    watched_bvids = {
        bvid
        for source in sources
        if isinstance(source, dict)
        and source.get("type") in {"watched_video", "video_watch"}
        and (bvid := watched_video_resource(source))
    }
    if not watched_bvids:
        return list(sources)
    kept: list[dict[str, Any]] = []
    for source in sources:
        if (
            isinstance(source, dict)
            and source.get("type") == "public_observation"
            and source.get("observation_kind") == "watched_video_highlight"
            and str(source.get("id") or "") not in bound
            and watched_video_resource(source) in watched_bvids
        ):
            continue
        kept.append(source)
    return kept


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
        f"SELECT source_ids, sources, json_extract(receipt,'$.dynamic_id') AS dynamic_id FROM dynamic_posts "
        f"WHERE account_id=? AND character_id=? AND status IN ({placeholders}) "
        "AND COALESCE(published_at, attempted_at, created_at)>=?",
        (str(account_id), str(character_id), *_ACTIVE_DYNAMIC_STATUSES, cutoff),
    )
    consumed: set[str] = set()
    for row in rows:
        if COMMENT_ID.fullmatch(str(row["dynamic_id"] or "")):
            consumed.add(f"dynamic:{row['dynamic_id']}")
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
            for item in _source_events(parsed):
                if isinstance(item, (str, dict)):
                    consumed.update(_source_keys(item))
                    bvid = watched_video_resource(item)
                    if isinstance(item, dict) and item.get("material_version"):
                        consumed.add(f"material:{item['id']}:{item['material_version']}")
                    elif (
                        bvid
                        and isinstance(item, dict)
                        and item.get("type") == "public_observation"
                        and item.get("observation_kind") == "watched_video_highlight"
                    ):
                        stamp = (item.get("reference") or {}).get("created_at") or item.get("observed_at")
                        if isinstance(stamp, (int, float)) and float(stamp) > 0:
                            consumed.add(f"obs-watch-at:{bvid}:{float(stamp)}")
                    elif bvid:
                        consumed.add(f"watch-raw:{bvid}")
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
        if (source.get("type") == "public_observation" and source.get("observation_kind") == "system_evolution"
                and source.get("public_upgrade") is not True):
            continue
        if _consumed(source, consumed_ids):
            continue
        kept.append(source)
    return kept


def build_recent_post_entries(
    candidates: list[dict[str, Any]],
    *,
    decode_fn: Any,
    has_legacy_lineage_fn: Any,
    preference: dict[str, Any],
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Provide delivery time and provenance only. Even a short preview can expose an entire old caption."""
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
                "source_ids": _history_source_ids(post),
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


def apply_auto_source_dedup_guard(
    data: dict[str, Any], consumed_ids: set[str], *, sources=(), repeated_caption=False,
) -> dict[str, Any]:
    """A new event may build on a prior one. Repeating only old events adds nothing."""
    if data.get("action") != "post":
        return data
    source_ids = [str(item) for item in (data.get("source_ids") or ()) if str(item)]
    by_id = {source["id"]: source for source in sources}
    if repeated_caption or (source_ids and all(_consumed(by_id.get(sid, sid), consumed_ids) for sid in source_ids)):
        return {
            **data,
            "action": "wait",
            "reason": "近期已有相同正文，跳过重复分享" if repeated_caption else "所选素材近期已有动态或待发稿，跳过重复分享",
            "content": "",
            "source_ids": [],
            "link_source_ids": [],
            "mentions": [],
            "points": [],
            "illustration": "none",
        }
    return data


def guard_auto_dynamic(store, data, *, account_id, character_id, sources):
    """Recheck after generation, including resumed runs. Keep the original generation in its audit."""
    if data.get("action") != "post" or not account_id:
        return data
    now = time.time()
    consumed = recent_consumed_source_ids(store, account_id=account_id, character_id=character_id, now=now)
    placeholders = ",".join("?" for _ in _ACTIVE_DYNAMIC_STATUSES)
    repeated = store.one(
        f"SELECT 1 FROM dynamic_posts WHERE account_id=? AND character_id=? AND status IN ({placeholders}) "
        "AND COALESCE(published_at, attempted_at, created_at)>=? AND content_hash=? LIMIT 1",
        (account_id, character_id, *_ACTIVE_DYNAMIC_STATUSES, now - DYNAMIC_SOURCE_COOLDOWN_SECONDS,
         _content_hash(data["content"])),
    )
    return apply_auto_source_dedup_guard(data, consumed, sources=sources, repeated_caption=bool(repeated))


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
    ids = json.dumps(sorted({key for source in sources for key in _source_keys(source)}), ensure_ascii=False)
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
            "AND EXISTS (SELECT 1 FROM json_each(p.sources) outer_source, "
            "json_each(COALESCE(json_extract(outer_source.value,'$.events'),json_array(outer_source.value))) s WHERE "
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
                    "source_ids": _history_source_ids(row),
                    "resources": sorted({link for source in _source_events(row["sources"]) for link in source_links_fn(source)}),
                }
            )
            found += 1
            if found == 4:
                break
    return history

