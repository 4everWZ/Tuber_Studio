"""Prompt message assembly for live chat, operator chat, DMs, and comment drafts via PersonaPromptCompiler."""

from __future__ import annotations

import json
from typing import Any

from ...core.identity import (
    ACTOR_TIER_PRIORITY,
    BILIBILI_OWNER_INSTRUCTION,
    bilibili_owner_context,
    private_participant_instructions,
    resolve_actor_identity,
)
from ...core.text import operation_character
from ..characters.background import front_background
from ..runtime.compiler import PersonaPromptCompiler
from ..runtime.models import TIER_ORDER, AffectProjection, RelationshipTier
from ..runtime.reducer import migrate_legacy_affinity

SYSTEM_RULES = (
    "以当前角色的第一人称接话，语气随说话对象和话题变化。"
)

REPLY_SCENES = {
    "live": "直播弹幕",
    "operator_chat": "私聊对话",
    "comment_draft": "公开评论",
    "direct_message": "平台私信",
}

_COMPILER: PersonaPromptCompiler | None = None


def _compiler() -> PersonaPromptCompiler:
    global _COMPILER
    if _COMPILER is None:
        _COMPILER = PersonaPromptCompiler()
    return _COMPILER


def _resolve_tier_and_clean_rel(
    relationship: Any,
    *,
    operator_chat: bool,
) -> tuple[RelationshipTier, dict[str, Any]]:
    if not isinstance(relationship, dict):
        return ("ACQUAINTANCE" if operator_chat else "STRANGER"), {}
    raw_tier = str(relationship.get("tier") or "").strip().upper()
    if raw_tier in TIER_ORDER:
        tier: RelationshipTier = raw_tier  # type: ignore[assignment]
    elif "affinity" in relationship:
        try:
            tier = migrate_legacy_affinity(int(relationship["affinity"])).tier
        except (TypeError, ValueError):
            tier = "ACQUAINTANCE" if operator_chat else "STRANGER"
    else:
        tier = "ACQUAINTANCE" if operator_chat else "STRANGER"

    forbidden = {"affinity", "trust", "familiarity", "friction"}
    clean_rel = {k: v for k, v in relationship.items() if k not in forbidden}
    if clean_rel and "tier" not in clean_rel:
        clean_rel["tier"] = tier
    return tier, clean_rel


def build_messages(
    character,
    event,
    relationship,
    mode="live",
    *,
    history=(),
    operating_account=None,
    actor_formatter=None,
    actor_identity=None,
    activity_state="",
    local_clock="",
    unreadable_media=False,
    include_rule_anchor=True,
    scene_mode=None,
    affect_projection: AffectProjection | None = None,
):
    del include_rule_anchor
    operator_chat = mode == "operator_chat"
    if mode != "live" and not operator_chat:
        character = operation_character(character)

    compiler = _compiler()
    tier, clean_relationship = _resolve_tier_and_clean_rel(relationship, operator_chat=operator_chat)
    layer0 = compiler.compile_core_identity(character)
    layer1 = compiler.compile_mounted_skills(
        character,
        scene_key=scene_mode,
        tier=tier,
        channel=mode,
    )

    scene_lines = [f"当前交流场景：{REPLY_SCENES.get(mode, mode)}"]
    if layer1:
        scene_lines.append(layer1)
    if mode == "comment_draft":
        scene_lines.append("公屏评论写 1-2 句简短自然的口语短评或回复，不虚构未发生的事实，绝不说脏话或写八股总结。")
    elif operator_chat:
        scene_lines.append(
            "日常私聊怎么顺口自然怎么聊，允许顺着话题发挥联想或小傲娇吐槽，别写成工作汇报腔；"
            "只有核实状态或查具体记录时才严格按实报来。"
        )
    if mode == "direct_message" and "conversation" in event:
        scene_lines.append(
            "会话记录按时间顺序排列：role_label 为“对方”(viewer)是来信人、“号主人工接管”(operator)是号主手动代回、"
            "“当前角色已发送”(oc)是你已发出的消息。务必结合号主接管后的最新语境自然承接未回复(open)的来信，不要重复号主已经回答过的内容。"
        )
    live_meta = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
    gift_context = event.get("gift_context") or live_meta.get("gift_context")
    live_outcome = event.get("live_outcome") or live_meta.get("live_outcome")
    if mode == "live" and (gift_context or live_outcome):
        scene_lines.append(
            "若上下文包含 gift_context（礼物名称、数量、价值、含义及已执行的效果状态/摘要）或 live_outcome，"
            "按已确认的客观结果自然接话：结合当前角色性格自由表达反应（例如收到加班/互动类礼物时按人设调侃、撒娇或顺势互动，不必套用机械感谢模板），"
            "游戏或插件动作状态 enqueued 表示已排队生效。"
        )

    actors = None
    if mode == "comment_draft" and event.get("self_actor") and actor_formatter is not None:
        actors, actor_instruction = actor_formatter(event)
        if actor_instruction:
            scene_lines.append(actor_instruction)

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": layer0},
        {"role": "system", "content": "\n".join(scene_lines)},
    ]

    optional: dict[str, Any] = {"confirmed_relationship": clean_relationship}
    if mode == "live":
        if isinstance(gift_context, dict) and gift_context:
            gift_summary = {
                key: gift_context[key]
                for key in (
                    "gift_name",
                    "name",
                    "count",
                    "num",
                    "coins",
                    "total_coins",
                    "meaning",
                    "effect_kind",
                    "effect_status",
                    "effect_summary",
                )
                if key in gift_context and gift_context[key] not in (None, "")
            }
            for key, val in gift_context.items():
                if key not in gift_summary and val not in (None, ""):
                    gift_summary[key] = val
            optional["gift_context"] = gift_summary
        if live_outcome:
            optional["live_outcome"] = live_outcome

    if background := front_background(character, event["text"], history=history):
        optional["角色背景"] = background

    resolved_identity: dict[str, Any] | None = None
    if operator_chat:
        messages[1]["content"] += "\n" + private_participant_instructions(
            character, event.get("platform"), event.get("platform_user_id"), operating_account=operating_account,
        )
    else:
        optional["active_lore"] = [
            entry["text"]
            for entry in character.get("lore", [])
            if any(word in event["text"] for word in entry.get("keywords", []))
        ][:3]
        if owner := bilibili_owner_context(character, event.get("platform"), event.get("platform_user_id")):
            optional.update(owner)
            messages[1]["content"] += "\n" + BILIBILI_OWNER_INSTRUCTION
        resolved_identity = actor_identity or event.get("actor_identity")
        if resolved_identity is None and actors:
            resolved_identity = (
                (actors.get("actor_roles") or {}).get("current_speaker", {}).get("actor_identity")
                or actors.get("actor_identity")
            )
        if resolved_identity is None and event.get("platform_user_id"):
            self_uid = (
                (actors or {}).get("self_actor", {}).get("account_uid")
                or (event.get("self_actor") or {}).get("account_uid")
                or (operating_account or {}).get("uid")
                or live_meta.get("_live_account")
                or event.get("account_id")
            )
            resolved_identity = resolve_actor_identity(
                event.get("platform") or "bilibili",
                event.get("platform_user_id"),
                character=character,
                self_uid=self_uid,
                relationship_view=clean_relationship,
            )
            verified_tier = live_meta.get("_actor_tier")
            if isinstance(verified_tier, str) and verified_tier in ACTOR_TIER_PRIORITY and resolved_identity.get("tier") == "stranger":
                resolved_identity["tier"] = verified_tier
                resolved_identity["priority"] = ACTOR_TIER_PRIORITY[verified_tier]
                resolved_identity["is_owner"] = bool(live_meta.get("_is_owner")) or verified_tier == "bound_owner"
        if isinstance(resolved_identity, dict) and resolved_identity:
            resolved_identity = {k: v for k, v in resolved_identity.items() if k != "affinity"}
            optional["actor_identity"] = resolved_identity

    if actors:
        optional.update(
            self_actor=actors["self_actor"],
            reply_target=actors.get("reply_target"),
            thread=actors.get("thread"),
        )
    messages.append({"role": "user", "content": "上下文数据：" + json.dumps(optional, ensure_ascii=False)})

    internal = ({"self_actor", "comment_context"} if actors else set()) | (
        {"actor_identity"} if "actor_identity" in event else set()
    )
    if mode == "direct_message":
        internal.add("conversation_sha256")
    wire_event = {key: value for key, value in event.items() if key not in internal} if internal else event
    speaker_label = {"operator_chat": "对话者", "direct_message": "来信人"}.get(mode, "观众")
    messages.append({"role": "user", "content": f"当前{speaker_label}消息：" + json.dumps(wire_event, ensure_ascii=False)})

    resolved_unreadable = bool(
        unreadable_media
        or event.get("media_unreadable")
        or live_meta.get("media_unreadable")
    )
    speaker_summary = None
    if isinstance(event, dict) and (event.get("display_name") or event.get("sender_name")):
        speaker_summary = {"name": str(event.get("display_name") or event.get("sender_name") or "")}
    directive = compiler.compile_ephemeral_directive(
        tier=tier,
        affect_projection=affect_projection,
        speaker=speaker_summary,
        actor_identity=resolved_identity,
        operating_account=operating_account,
        local_clock=local_clock or None,
        activity_state=activity_state or None,
        unreadable_media=resolved_unreadable,
    )
    messages.append({"role": "system", "content": directive})

    length_instruction = "按当前交流自然决定篇幅。"
    if mode == "live":
        style = character.get("style") or {}
        length_instruction = f"用{style.get('min_chars', 1)}到{style.get('max_chars', 60)}字回答。"
    suffix_content = (
        "JSON中的spoken_text写这一轮实际要说的话。"
        + length_instruction
        + "emotion和animation_id配合台词。reply_to填写当前event_id或留空。"
    )
    messages.append({"role": "system", "content": suffix_content})
    return messages
