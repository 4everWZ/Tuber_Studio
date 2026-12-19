"""Scoped gallery preferences, independent of channel implementations and reply prose."""

import json
from typing import Literal, get_args

from .gallery_search import model_fields, shortlist

CurationChoice = Literal["auto", "save", "archive"]


def with_curation(schema):
    """Bind the same small preference choice to gallery-only and workstation decisions."""
    schema["properties"]["curation"] = {
        "type": "string", "enum": list(get_args(CurationChoice)),
        "description": "想把选中的图库图片收藏用 save，取消收藏用 archive，其余用 auto。",
    }
    schema["required"].append("curation")
    return schema


def auto_curate(asset: dict, *, now: float, delivered: bool) -> dict | None:
    """Called inside the gallery's receipt transaction. Never copy message text to a collection."""
    state = asset["curation"]
    if state["managed_by"] == "owner":
        return None
    if not delivered:
        # Only age an automatic favorite when the character is actively using other material.
        last = state.get("last_used_at")
        if (state["managed_by"] == "aqua" and state["favorite"]
                and last is not None and now - last >= 90 * 86400):
            return {"favorite": False, "group": "归档", "reason": "近九十天没有再次送达"}
        return None
    # Delivery is evidence of repeated use, never evidence of the recipient liking a meme.
    if state["uses"] >= 3:
        group, reason = "常用", "多次确认送达"
    elif state["together"] >= 2:
        group, reason = "惯用回应", "同一会话多次确认送达"
    else:
        return None
    if state["favorite"] and state.get("group") == group:
        return None
    return {"favorite": True, "group": group, "reason": reason}


def curation_intent(choice):
    if choice == "save":
        return {"favorite": True, "group": "偏好", "reason": "自主选用后收藏"}
    if choice == "archive":
        return {"favorite": False, "group": "归档", "reason": "自主选用后取消收藏"}
    return None


def selection_cues(interaction):
    """A secondary image decision only needs these projected cues from the original turn."""
    return {
        key: interaction[key] for key in ("current_emotion", "relationship_stage", "expression_desire", "pending")
        if interaction and interaction.get(key) not in (None, "")
    }


def _preference_flags(asset):
    """Expose only preference flags. No private labels, counts from other peers or raw receipts."""
    state = asset.get("curation") or {}
    return {
        key: True for key, value in (
            ("favorite", state.get("favorite")),
            ("familiar_here", state.get("together", 0) >= 2),
        ) if value
    }


def choice_fields(asset):
    flags = _preference_flags(asset) if "curation" in asset else {
        key: True for key in ("favorite", "familiar_here") if asset.get(key) is True
    }
    return model_fields(asset) | flags


def ranked_candidates(items, draft, context, *, store, audience, character=None, interaction=None):
    # Stable tie-breaking preserves lexical relevance and the hard cooldown of visual variants.
    def preference(item):
        state = item.get("curation") or {}
        return state.get("together", 0) >= 2, bool(state.get("favorite"))

    cues = interaction or {}
    context = [cues.get("current_emotion"), cues.get("relationship_stage"), context]
    return shortlist(
        sorted(items, key=preference, reverse=True), draft, context,
        store=store, character=character,
        **{key: audience[key] for key in ("channel", "session_key", "account_id", "character_id")},
    )


def usage_scope(channel, account_id, character_id, peer=""):
    account = str(account_id or "")
    session = f"{channel}:{account}:{character_id}"
    return dict(
        channel=channel, account_id=account, character_id=character_id,
        session_key=f"{session}:{peer}" if peer else session,
    )


async def select_meme(runtime, catalog, character, event, text, *, mode="direct_message", usage=None, profile=None):
    if mode not in {"direct_message", "dynamic"}:
        raise ValueError("未知表情使用场景")
    role = character["id"] if isinstance(character, dict) else character
    audience = usage or usage_scope("", "", role)
    items = catalog.eligible(character, **audience)
    if mode == "dynamic":
        items = [item for item in items if item.get("usage_scope", "all_channels") == "all_channels"]
    if profile is not None:
        items = [
            item for item in items if item["usage_scope"] in profile.allowed_meme_scopes
            and profile.allows_image(item["mime_type"], with_text=mode == "dynamic", size=item["bytes"])
        ]
    candidates = ranked_candidates(
        items, text, event["text"], store=catalog.store, audience=audience,
        character=character, interaction=event.get("interaction"),
    )
    if not candidates:
        return None
    schema = with_curation(catalog.selection_schema(character, candidates=candidates))
    purpose = (
        "按公开动态正文的情绪选择一张配图，正文、来源和署名随动态保留。"
        if mode == "dynamic"
        else "私信是简单问候、致谢或情绪互动时，可以用一张表情代替文字。解释、引用或其他重要信息使用文字回复。"
    )
    value = await runtime.operation_llm.generate_json(
        [
            {
                "role": "system",
                "content": purpose + catalog.selection_prompt(character, candidates=candidates),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {"incoming": event["text"], "text_alternative": text, "mode": mode,
                     "interaction": selection_cues(event.get("interaction")),
                     "preferences": {
                         item["asset_id"]: flags for item in candidates
                         if (flags := _preference_flags(item))
                     }}, ensure_ascii=False
                ),
            },
        ],
        schema,
        max_tokens=2048,
    )
    value = value.copy() if isinstance(value, dict) else value
    preference = value.pop("curation", "auto") if isinstance(value, dict) else "auto"
    if preference not in get_args(CurationChoice):
        raise ValueError("表情收藏决定无效")
    selected = catalog.select(
        value, character, offered_ids={item["asset_id"] for item in candidates}, audience=audience,
    )
    if selected is not None and mode == "dynamic" and selected.get("usage_scope", "all_channels") != "all_channels":
        raise ValueError("该表情仅限互动渠道（评论/私信），不能用于公开动态")
    if selected is not None and preference != "auto":
        selected["selection"] = {
            "asset_id": selected["asset_id"], "asset_sha256": selected["sha256"], "curation": preference,
        }
    return selected
