"""Public observation source projection and pending-review dynamic promotion."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from ....core.observations import is_desktop_observation
from ....infra.platforms.bilibili.dynamics import validate_text
from ....infra.platforms.bilibili.urls import comment_href
from ....persona.context.situation import read_situation
from ....persona.memory.observations import ObservationLedger, SaliencyGate, observation_policy
from ....persona.memory.recall import resolve_timezone
from .materials import MaterialFilter


def calendar_sources(service, bound_ids, query, *, now=None):
    """A current, optional source. Reading it neither advances a story nor schedules a post."""
    plugins = getattr(service.runtime, "plugins", None)
    if not plugins or query.resource or query.root:
        return []
    if bound_ids and not any(key.startswith("calendar:") for key in bound_ids):
        return []
    clock = now or datetime.now(UTC)
    result = []
    for event in read_situation(plugins, resolve_timezone(service), now=clock)["calendar_opportunities"]:
        key = f"calendar:{event['date']}:{event['id']}"
        if bound_ids and key not in bound_ids:
            continue
        result.append({
            "id": key, "type": "calendar_opportunity", "calendar": event, "fictional": False,
            "text": f"{event['date']} · {event['title']}（{event['timezone']}）",
            "observed_at": clock.timestamp(),
        })
    return result


def _observation_source_url(evidence: dict[str, Any]) -> str | None:
    for key in ("source_url", "url"):
        raw = str(evidence.get(key) or "").strip()
        if raw:
            return raw
    bvid = str(evidence.get("bvid") or "").strip()
    comment_id = str(evidence.get("comment_id") or "").strip()
    dynamic_id = str(evidence.get("dynamic_id") or "").strip()
    if dynamic_id:
        return comment_href(f"dynamic:{dynamic_id}", comment_id or None)
    if bvid:
        return comment_href(bvid, comment_id or None) or f"https://www.bilibili.com/video/{bvid}"
    return None


def _format_observation_source(row: dict[str, Any]) -> dict[str, Any]:
    evidence = dict(row.get("evidence") or {})
    source_url = _observation_source_url(evidence)
    source: dict[str, Any] = {
        "id": f"obs:{row['id']}",
        "type": "public_observation",
        "observation_kind": str(row["kind"]),
        "fictional": False,
        "title": str(row["title"]),
        "text": str(row["plain_fact"]),
        "source_url": source_url,
        "observed_at": float(row["observed_at"]),
    }

    dynamic_id = str(evidence.get("dynamic_id") or "").strip()
    bvid = str(evidence.get("bvid") or "").strip()
    comment_id = str(evidence.get("comment_id") or "").strip()
    root_id = str(evidence.get("root_id") or "").strip()
    author_uid = str(evidence.get("author_uid") or "").strip()
    author_name = str(evidence.get("author_name") or "").strip()
    resource = f"dynamic:{dynamic_id}" if dynamic_id else bvid

    if resource or comment_id or root_id:
        ref: dict[str, Any] = {"created_at": float(row["occurred_at"])}
        if resource:
            ref["resource"] = resource
        if root_id:
            ref["thread_id"] = root_id
        if comment_id:
            ref["comment_id"] = comment_id
        if author_name:
            ref["author_name"] = author_name
        if author_uid:
            ref["author_uid"] = author_uid
        source["reference"] = ref

    if author_name or author_uid:
        source["participants"] = [{"uid": author_uid, "name": author_name}]

    if row["kind"] == "own_post_followup" and comment_id:
        source["original_comment"] = {
            "id": comment_id,
            "text": str(evidence.get("verbatim_excerpt") or row["plain_fact"]),
        }
    return source


def _matches_filter(row: dict[str, Any], source: dict[str, Any], query: MaterialFilter) -> bool:
    observed_at = float(row.get("observed_at") or 0.0)
    if query.start is not None and observed_at < query.start:
        return False
    if query.end is not None and observed_at >= query.end:
        return False
    ref = source.get("reference") or {}
    if query.resource and ref.get("resource") != query.resource and query.resource not in (source.get("source_url") or ""):
        return False
    if query.root and str(ref.get("thread_id") or "") != query.root:
        return False
    if query.terms:
        haystack = " ".join(
            [
                str(row.get("title") or ""),
                str(row.get("plain_fact") or ""),
                str(source.get("source_url") or ""),
            ]
        ).casefold()
        if not any(term in haystack for term in query.terms):
            return False
    return True


def public_observation_sources(
    store: Any,
    *,
    character_id: str,
    account_id: str,
    bound_ids: tuple[str, ...] | list[str] = (),
    query: MaterialFilter | None = None,
    plugins=None,
) -> list[dict[str, Any]]:
    """Return strictly public, non-fictional observation items formatted as dynamic sources."""
    if not ObservationLedger.has_table(store):
        return []

    ledger = ObservationLedger(store)
    rows = ledger.query_public(
        character_id=character_id,
        account_id=account_id,
        include_fictional=False,
        limit=100,
    )
    rows_by_id = {str(row["id"]): row for row in rows}

    bound_raw_ids = {
        str(ident).removeprefix("obs:")
        for ident in (bound_ids or ())
        if str(ident).startswith("obs:")
    }
    missing_bound = [raw_id for raw_id in sorted(bound_raw_ids) if raw_id not in rows_by_id]
    if missing_bound:
        placeholders = ",".join("?" for _ in missing_bound)
        clauses = [
            "archived = 0",
            "scope = 'public'",
            "fictional = 0",
            f"id IN ({placeholders})",
        ]
        params: list[Any] = [*missing_bound]
        if character_id:
            clauses.append("(character_id = ? OR character_id = '')")
            params.append(character_id)
        if account_id:
            clauses.append("(account_id = ? OR account_id = '')")
            params.append(account_id)
        extra_rows = store.all(
            f"SELECT * FROM observation_items WHERE {' AND '.join(clauses)}",
            tuple(params),
        )
        for raw in extra_rows:
            decoded = ledger._decode_row(raw)
            rows_by_id[decoded["id"]] = decoded

    active_query = query or MaterialFilter()
    policy = observation_policy(store)
    registry = plugins.get_registry("observation") if plugins else None
    results: list[dict[str, Any]] = []
    for row in rows_by_id.values():
        if (is_desktop_observation(row) or row.get("scope") != "public"
                or row.get("fictional") or row.get("archived")):
            continue
        formatted = _format_observation_source(row)
        if row["kind"] == "system_evolution":
            if not policy.enabled or not policy.system_evolution_enabled:
                continue
            if row["evidence"].get("public_upgrade") is True:
                # An audience grant and a declared capability are both required.
                meta = registry.get_meta(row["source_plugin_id"]) if registry else None
                if (not character_id or not account_id or row["character_id"] != character_id
                        or row["account_id"] != account_id or not meta or "system_evolution" not in meta.capabilities
                        or not registry.is_enabled(meta.id) or not row["evidence"].get("change_key")
                        or not SaliencyGate.is_proactive_eligible(row, policy=policy)):
                    continue
                formatted["public_upgrade"] = True
        if row["id"] in bound_raw_ids or _matches_filter(row, formatted, active_query):
            results.append(formatted)
    results.sort(key=lambda item: float(item.get("observed_at") or 0.0), reverse=True)
    return results


def promote_observation_to_dynamic_draft(
    dynamics: Any,
    store: Any,
    *,
    observation_id: str,
    character_id: str = "",
    account_id: str = "",
) -> dict[str, Any]:
    """Validate a public non-fictional observation and stage a pending-review dynamic draft."""
    raw_dynamics = getattr(dynamics, "dynamics", dynamics)
    if raw_dynamics is None:
        raise ValueError("动态服务未初始化")
    db_store = store or getattr(raw_dynamics, "store", None)
    if db_store is None:
        raise ValueError("存储未就绪")

    item = ObservationLedger.lookup(db_store, observation_id)
    if item is None or item.get("archived"):
        raise ValueError("找不到指定的观察记录")
    if is_desktop_observation(item) or item.get("scope") != "public":
        raise PermissionError("仅公开作用域的观察记录可转为动态草稿")
    if item.get("fictional") or item.get("kind") == "fictional_story":
        raise PermissionError("虚构观察记录禁止直接转为公开动态草稿")

    char = raw_dynamics._character()
    target_char_id = str(character_id or char.get("id") or "")
    if item.get("character_id") and target_char_id and item["character_id"] != target_char_id:
        raise ValueError("观察记录不属于当前角色")
    if target_char_id and char.get("id") != target_char_id:
        raise ValueError("观察记录所属角色与当前激活角色不一致")

    target_account_id = str(account_id or raw_dynamics._source_account() or item.get("account_id") or "")
    if item.get("account_id") and target_account_id and item["account_id"] != target_account_id:
        raise ValueError("观察记录不属于当前账号")

    source = _format_observation_source(item)
    source_id = source["id"]
    existing = db_store.one(
        "SELECT id FROM dynamic_posts WHERE account_id=? AND character_id=? AND source_ids=? "
        "AND status IN ('pending_review','approved') ORDER BY id DESC LIMIT 1",
        (target_account_id, char["id"], json.dumps([source_id], ensure_ascii=False, sort_keys=True)),
    )
    if existing is not None:
        post = raw_dynamics._post(existing["id"])
        return {
            "post_id": post["id"],
            "id": post["id"],
            "decision_id": post.get("decision_id"),
            "status": post["status"],
            "observation_id": item["id"],
            "source_id": source_id,
            "content": post["content"],
            "source_url": source.get("source_url"),
            "post": post,
        }

    content = validate_text(str(item["plain_fact"]))
    links = [source_id] if source.get("source_url") else []
    decision_data = {
        "action": "post",
        "reason": f"从观察记录「{item['title']}」转为待审核动态草稿"[:500],
        "content": content,
        "source_ids": [source_id],
        "link_source_ids": links,
        "mentions": [],
        "illustration": "none",
        "next_evaluation_seconds": 1800,
        "presentation": {"image_choice": "text_only", "link_source_ids": links},
    }
    decision = raw_dynamics._save_decision(
        char,
        True,
        decision_data,
        [source],
        schedule=False,
        account_id=target_account_id,
        decide_image=False,
    )
    post = raw_dynamics._post(decision["post_id"])
    return {
        "post_id": post["id"],
        "id": post["id"],
        "decision_id": decision["id"],
        "status": post["status"],
        "observation_id": item["id"],
        "source_id": source_id,
        "content": post["content"],
        "source_url": source.get("source_url"),
        "post": post,
    }


__all__ = [
    "promote_observation_to_dynamic_draft",
    "public_observation_sources",
]
