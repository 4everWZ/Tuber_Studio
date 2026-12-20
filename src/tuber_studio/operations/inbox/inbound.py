"""Unified Inbox event normalization (`comment_reply`, `mention`, `own_content_comment`, `dm`) and views."""

import inspect
import json
import time
from dataclasses import dataclass, field

from ...core.identity import ACTOR_TIER_PRIORITY, resolve_actor_identity
from ..channels.direct_messages.summary import inbound_counts, user_messages
from ..kernel.event_archive import recent_event_rows
from ..kernel.feedback import generation_diagnostic, generation_view

INBOUND_KIND_TO_PIPELINE_KIND = {
    "reply": "comment_reply",
    "comment_reply": "comment_reply",
    "mention": "mention",
    "own_comment": "own_content_comment",
    "own_dynamic": "own_content_comment",
    "own_content_comment": "own_content_comment",
    "dm": "dm",
    "message": "dm",
}

INBOUND_PRIORITY = {
    "dm": 0,
    "comment_reply": 1,
    "mention": 2,
    "own_content_comment": 3,
}


@dataclass(frozen=True)
class InboundMessage:
    """Normalized representation of an inbound message or comment event handled by Pipeline B."""

    kind: str
    raw_kind: str
    event_id: str
    source_key: str
    account_id: str
    character_id: str
    author_uid: str
    author_name: str
    text: str
    timestamp: float
    resource_type: str = ""
    resource_id: str = ""
    bvid: str = ""
    oid: str = ""
    root_id: str = ""
    comment_id: str = ""
    conversation_id: str = ""
    status: str = ""
    actor_tier: str = "stranger"
    payload: dict = field(default_factory=dict)


def _json_dict(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw:
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _resolve_tier(
    uid: str,
    account_id: str,
    *,
    actor_tier: str | None = None,
    character: dict | None = None,
    self_uid: str | None = None,
    social_lookup=None,
    relationship_lookup=None,
    trusted_uids=(),
) -> str:
    if actor_tier in ACTOR_TIER_PRIORITY:
        return str(actor_tier)
    if character is not None or self_uid is not None or social_lookup is not None or relationship_lookup is not None or trusted_uids:
        social_rel = None
        if uid and social_lookup is not None:
            if isinstance(social_lookup, dict):
                social_rel = social_lookup.get(uid)
            elif callable(social_lookup):
                params = inspect.signature(social_lookup).parameters
                social_rel = social_lookup(uid) if len(params) == 1 else social_lookup(account_id, uid)
        rel_view = None
        if uid and relationship_lookup is not None:
            if isinstance(relationship_lookup, dict):
                rel_view = relationship_lookup.get(uid)
            elif callable(relationship_lookup):
                rel_view = relationship_lookup(uid)
        return resolve_actor_identity(
            "bilibili",
            uid,
            character=character,
            self_uid=self_uid or account_id,
            social_relation=social_rel,
            relationship_view=rel_view,
            trusted_uids=trusted_uids,
        )["tier"]
    return "stranger"


def normalize_inbound_event(
    row: dict,
    *,
    kind_hint: str | None = None,
    character_id: str = "",
    actor_tier: str | None = None,
    character: dict | None = None,
    self_uid: str | None = None,
    social_lookup=None,
    relationship_lookup=None,
    trusted_uids=(),
) -> InboundMessage:
    """Normalize a `browsing_events` or `dm_inbox` row into an `InboundMessage`."""
    raw_kind = str(kind_hint or row.get("kind") or "reply")
    normalized_kind = INBOUND_KIND_TO_PIPELINE_KIND.get(raw_kind, raw_kind)
    payload = _json_dict(row.get("payload"))
    if normalized_kind == "dm":
        if row.get("source_kind") != "user":
            raise ValueError("当前来源不属于用户私信")
        account_id = str(row.get("account_id") or "")
        uid = str(row.get("platform_user_id") or payload.get("platform_user_id") or "")
        tier = _resolve_tier(
            uid,
            account_id,
            actor_tier=actor_tier,
            character=character,
            self_uid=self_uid,
            social_lookup=social_lookup,
            relationship_lookup=relationship_lookup,
            trusted_uids=trusted_uids,
        )
        return InboundMessage(
            kind="dm",
            raw_kind=raw_kind,
            event_id=str(row.get("id") or ""),
            source_key=str(row.get("id") or ""),
            account_id=account_id,
            character_id=str(character_id or row.get("character_id") or ""),
            author_uid=uid,
            author_name=str(row.get("display_name") or ""),
            text=str(row.get("content") or ""),
            timestamp=float(row.get("sent_at") or row.get("received_at") or 0),
            resource_type="dm",
            resource_id=uid,
            conversation_id=f"{account_id}:{character_id or row.get('character_id') or ''}:{uid}",
            status=str(row.get("status") or ""),
            actor_tier=tier,
            payload=payload or dict(row),
        )
    resource_type = str(payload.get("resource_type") or ("video" if payload.get("bvid") else ""))
    bvid = str(payload.get("bvid") or "")
    oid = str(payload.get("oid") or "")
    comment_id = str(payload.get("comment_id") or payload.get("parent") or "")
    root_id = str(payload.get("root") or payload.get("thread_id") or comment_id)
    resource_id = bvid or oid
    account_id = str(row.get("account_id") or payload.get("account_id") or "")
    uid = str(payload.get("sender_uid") or payload.get("platform_user_id") or "")
    tier = _resolve_tier(
        uid,
        account_id,
        actor_tier=actor_tier,
        character=character,
        self_uid=self_uid,
        social_lookup=social_lookup,
        relationship_lookup=relationship_lookup,
        trusted_uids=trusted_uids,
    )
    return InboundMessage(
        kind=normalized_kind,
        raw_kind=raw_kind,
        event_id=str(row.get("id") or payload.get("event_id") or ""),
        source_key=str(row.get("source_key") or comment_id),
        account_id=account_id,
        character_id=str(character_id or payload.get("character_id") or ""),
        author_uid=uid,
        author_name=str(payload.get("sender_name") or payload.get("display_name") or ""),
        text=str(payload.get("source_text") or payload.get("content") or ""),
        timestamp=float(row.get("timestamp") or row.get("created_at") or 0),
        resource_type=resource_type,
        resource_id=resource_id,
        bvid=bvid,
        oid=oid,
        root_id=root_id,
        comment_id=comment_id,
        status=str(row.get("status") or ""),
        actor_tier=tier,
        payload=payload,
    )


def inbox_priority_key(message: InboundMessage) -> tuple:
    """Sort key prioritizing higher-trust actor tiers, then Inbox direct interactions."""
    return (
        ACTOR_TIER_PRIORITY.get(message.actor_tier, 5),
        INBOUND_PRIORITY.get(message.kind, 9),
        float(message.timestamp or 0),
        message.event_id,
    )


def event_generation_diagnostic(browsing, event, character_id):
    if event["status"] != "invalid":
        return None
    identity = _json_dict(event.get("error")).get("generation_continuation_id")
    coordinator = getattr(browsing.runtime, "continuations", None)
    if not isinstance(identity, str) or not identity or coordinator is None:
        return None
    try:
        row = coordinator.get(identity)
    except ValueError:
        return None
    binding = row["binding"]
    if (
        str(binding.get("account_id")) != str(event["account_id"])
        or binding.get("character", {}).get("id") != character_id
    ):
        return None
    target = {"channel": "browsing", "local_id": "generation:event:" + str(event["id"])}
    if not any(
        step["phase"] == "source_view" and (step.get("context") or {}).get("resume_target") == target
        for step in row["revisions"]
    ):
        return None
    return generation_diagnostic(row)


def inbox(browsing) -> dict:
    """Read-only projection of notification/own-content events and cursors (isolated from DM text)."""
    account = getattr(browsing, "account", None) or (
        browsing.discovery.history_scope()[0] if getattr(browsing, "discovery", None) else ""
    )
    character = str((getattr(browsing.runtime, "character", None) or {}).get("id") or "")
    items = []
    for item in recent_event_rows(browsing.store, account, character):
        diagnostic = event_generation_diagnostic(browsing, item, character)
        row = browsing.repo.decode(item)
        saved = {}
        if row.get("error"):
            try:
                saved = json.loads(row["error"])
            except (ValueError, TypeError):
                pass
            if isinstance(saved, dict):
                row["error"] = saved.get("message", row["error"])
                row["next_at"] = saved.get("next_at")
                row["occurrences"] = saved.get("occurrences", 0)
            else:
                saved = {}
        if row["status"] == "checkpoint":
            row["continuation"] = generation_view(
                browsing.runtime, saved.get("generation_continuation_id"), "browsing", "event:" + row["id"]
            )
            row["error"] = saved.get("message")
        if diagnostic:
            row["generation_diagnostic"] = diagnostic
        row["inbound_kind"] = INBOUND_KIND_TO_PIPELINE_KIND.get(row.get("kind", ""), row.get("kind", ""))
        row["source_pipeline"] = "discovery" if row.get("kind") == "comment_visit" else "inbox"
        items.append(row)
    cursors = browsing.store.all(
        "SELECT * FROM browsing_cursors WHERE account_id=? ORDER BY kind", (account or None,),
    )
    counts = inbound_counts(browsing.store, account, character)
    dm_count = user_messages(counts)
    return {
        "items": items,
        "cursors": [browsing.repo.decode(c) for c in cursors],
        "messages": dm_count,
        "private_count": dm_count,
        "inbound_counts": counts,
        "private_href": "#messages",
        "account_id": account,
        "character_id": character,
        "updated_at": time.time(),
    }
