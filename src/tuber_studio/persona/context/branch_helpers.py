"""Pure formatting, sanitization, and speaker classification helpers for ContextTree branches."""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from copy import deepcopy
from typing import Any
from uuid import uuid4

from ...core.agent_types import MemoryItem, MemoryScope
from ..runtime.models import TIER_ORDER, RelationshipTier
from ..runtime.reducer import migrate_legacy_affinity


def sanitize_relationship(rel: Any, *, include_profile: bool = True) -> dict[str, Any] | None:
    if not isinstance(rel, dict):
        return None
    allowed = ("tier", "stage", "strategy_hint", "cues")
    if include_profile:
        allowed += ("nickname", "verified_beliefs", "preferences", "important_events")
    return {key: rel[key] for key in allowed if key in rel}


def sanitize_extra_context(extra_context: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(extra_context, dict) or not extra_context:
        return None
    cleaned = deepcopy(extra_context)
    if "relationship" in cleaned:
        sanitized_rel = sanitize_relationship(cleaned["relationship"])
        if sanitized_rel:
            cleaned["relationship"] = sanitized_rel
        else:
            cleaned.pop("relationship", None)
    if isinstance(cleaned.get("actor_identity"), dict):
        cleaned["actor_identity"].pop("affinity", None)
    return cleaned or None


def resolve_tier(
    tier: RelationshipTier | str | None = None,
    *,
    speaker: dict[str, Any] | None = None,
    extra_context: dict[str, Any] | None = None,
) -> RelationshipTier:
    if isinstance(tier, str):
        upper = tier.strip().upper()
        if upper in TIER_ORDER:
            return upper  # type: ignore[return-value]
    for source in (
        speaker.get("relationship") if isinstance(speaker, dict) else None,
        extra_context.get("relationship") if isinstance(extra_context, dict) else None,
    ):
        if isinstance(source, dict):
            raw_tier = str(source.get("tier") or "").strip().upper()
            if raw_tier in TIER_ORDER:
                return raw_tier  # type: ignore[return-value]
            if "affinity" in source:
                try:
                    return migrate_legacy_affinity(int(source["affinity"])).tier
                except (TypeError, ValueError):
                    pass
    return "STRANGER"


def format_memories_block(memories: Iterable[MemoryItem | dict[str, Any] | str], scope: MemoryScope) -> str:
    lines: list[str] = []
    for item in memories:
        if isinstance(item, MemoryItem):
            if not item.active:
                continue
            text = item.content.strip()
        elif isinstance(item, dict):
            if item.get("active") is False:
                continue
            text = str(item.get("content") or item.get("text") or "").strip()
        else:
            text = str(item or "").strip()
        if text:
            lines.append(f"- {text}")
    if not lines:
        return ""
    heading = "【已保存的私有长期记忆】" if scope == MemoryScope.OWNER else "【已保存的公开长期记忆】"
    return f"{heading}\n" + "\n".join(lines) + "\n（作为自然背景参考即可，勿生硬复读。）"


def format_anecdotes_block(anecdotes: Sequence[Any]) -> str:
    items: list[str] = []
    for entry in anecdotes or ():
        if isinstance(entry, dict):
            text = str(entry.get("anecdote") or entry.get("content") or entry.get("text") or "").strip()
        else:
            text = str(entry or "").strip()
        if text:
            items.append(f"- {text}")
    if not items:
        return ""
    return "近期生活与社群新鲜事：\n" + "\n".join(items)


def detect_unreadable_comment_media(extra_context: dict[str, Any] | None) -> bool:
    if not isinstance(extra_context, dict):
        return False
    if extra_context.get("unreadable_media") or extra_context.get("media_unreadable"):
        return True
    for key in ("comment_materials", "materials", "comment_attachments"):
        items = extra_context.get(key)
        if isinstance(items, (list, tuple)):
            for item in items:
                if isinstance(item, dict) and str(item.get("status") or "").strip().lower() == "unavailable":
                    return True
    for card_key in ("forwarded_card", "orig_card", "origin_dynamic", "dynamic_card"):
        card = extra_context.get(card_key)
        if isinstance(card, dict):
            if card.get("media_unreadable"):
                return True
            body = str(card.get("text") or card.get("content") or card.get("body") or card.get("desc") or "").strip()
            if not body:
                return True
    return False


def detect_unreadable_dm_media(items: Sequence[dict[str, Any]]) -> bool:
    for item in items or ():
        if not isinstance(item, dict):
            continue
        meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        if item.get("media_unreadable") or meta.get("media_unreadable"):
            return True
        text = str(item.get("text") if item.get("text") is not None else (item.get("content") or "")).strip()
        if "[图片消息·当前无法查看画面]" in text or "[分享卡片·当前无法读取正文]" in text:
            return True
    return False


def comment_fields(row: dict[str, Any]) -> dict[str, Any]:
    cid = str(row.get("comment_id") or row.get("id") or "").strip()
    root = str(row.get("thread_id") or row.get("root_id") or cid).strip()
    parent = row.get("parent_comment_id") if "parent_comment_id" in row else row.get("parent_id")
    parent_str = (
        str(parent).strip()
        if row.get("parent_verified") is not False and parent not in (None, "", 0, "0")
        else None
    )
    uid = str(row.get("author_uid") or row.get("platform_user_id") or row.get("user_id") or "").strip()
    name = str(row.get("author_name") or row.get("display_name") or row.get("username") or "").strip()
    text = str(row.get("text") if row.get("text") is not None else (row.get("content") or "")).strip()
    return {
        "comment_id": cid,
        "root_id": root,
        "parent_id": parent_str,
        "author_uid": uid,
        "author_name": name or "评论者",
        "text": text,
    }


def classify_floor_speaker(
    item: dict[str, Any],
    *,
    self_uid: str | None,
    confirmed_ids: set[str],
    uploader_uid: str | None,
    owner_uid: str | None = None,
    owner_uids: set[str] | frozenset[str] = (),
    owner_address: str = "",
    speaker_identities: dict[str, dict[str, Any]] | None = None,
) -> tuple[str, str]:
    cid = item["comment_id"]
    uid = item["author_uid"]
    if self_uid and uid == str(self_uid):
        if cid in confirmed_ids:
            return "assistant", "角色已发送"
        return "user", "同账号发言·执笔人未确认"
    identity = (speaker_identities or {}).get(uid) or {}
    owner_set = set(owner_uids)
    if owner_uid:
        owner_set.add(str(owner_uid))
    is_uploader = bool(uploader_uid and uid == str(uploader_uid))
    is_owner = bool(uid and (uid in owner_set or identity.get("tier") == "bound_owner"))
    if is_owner:
        addr = str(owner_address or identity.get("owner_address") or "").strip() or "号主"
        label = f"主人({addr})·UP主" if is_uploader else f"主人({addr})"
        return "user", label
    tier = str(identity.get("tier") or "")
    if tier == "trusted_circle":
        return "user", "亲友/特别关注"
    if is_uploader:
        return "user", "UP主"
    if tier == "mutual_or_following":
        return "user", "互关好友" if identity.get("is_mutual") else "关注的UP"
    if tier == "familiar_viewer":
        return "user", "老熟人"
    return "user", "评论者"


def normalize_tool_call(call: Any) -> dict[str, Any]:
    if hasattr(call, "call_id") and hasattr(call, "name") and hasattr(call, "arguments"):
        call_id = str(call.call_id)
        name = str(call.name)
        args = call.arguments
    elif isinstance(call, dict):
        if "function" in call and isinstance(call["function"], dict):
            call_id = str(call.get("id") or call.get("call_id") or f"call_{uuid4().hex[:12]}")
            name = str(call["function"].get("name") or "")
            args = call["function"].get("arguments", "{}")
        else:
            call_id = str(call.get("call_id") or call.get("id") or f"call_{uuid4().hex[:12]}")
            name = str(call.get("name") or "")
            args = call.get("arguments", "{}")
    else:
        raise ValueError("Unsupported tool call structure")
    if not name:
        raise ValueError("Tool call missing function name")
    args_str = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False, allow_nan=False)
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": args_str},
    }


def has_runtime_directive(msg: dict[str, Any]) -> bool:
    content = msg.get("content")
    if isinstance(content, str):
        return "<runtime_directive>" in content
    if isinstance(content, list):
        return any(
            isinstance(part, dict)
            and part.get("type") in {"text", "input_text"}
            and isinstance(part.get("text"), str)
            and "<runtime_directive>" in part["text"]
            for part in content
        )
    return False
