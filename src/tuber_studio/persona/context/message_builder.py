"""Prompt message assembly for live chat, operator chat, DMs, and comment drafts."""

import json

from ...core.identity import (
    ACTOR_TIER_PRIORITY,
    BILIBILI_OWNER_INSTRUCTION,
    bilibili_owner_context,
    private_participant_instructions,
    resolve_actor_identity,
)
from ...core.text import operation_character
from ..characters.background import front_background
from ..characters.front_persona import expressive_persona, persona_instructions
from ..self_model import situation_evidence_boundaries
from .anti_template import build_volatile_tail

SYSTEM_RULES = (
    "以当前角色的第一人称接话，语气随说话对象和话题变化。角色设定："
)

REPLY_SCENES = {
    "live": "直播弹幕",
    "operator_chat": "私聊对话",
    "comment_draft": "公开评论",
    "direct_message": "平台私信",
}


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
    daily_routine="",
    anti_template_hint="",
    local_clock="",
    unreadable_media=False,
    include_rule_anchor=True,
):
    operator_chat = mode == "operator_chat"
    if mode != "live" and not operator_chat:
        character = operation_character(character)

    if operator_chat:
        system_content = SYSTEM_RULES + persona_instructions(character)
    else:
        system_content = SYSTEM_RULES + json.dumps(expressive_persona(character), ensure_ascii=False)

    messages = [
        {"role": "system", "content": system_content},
        {"role": "system", "content": f"当前交流场景：{REPLY_SCENES.get(mode, mode)}"},
    ]
    if not operator_chat:
        messages[1]["content"] += "\n" + "\n".join(situation_evidence_boundaries(character))
        if mode == "comment_draft":
            messages[1]["content"] += (
                "\n公屏评论像真实 B 站观众一样写 1-2 句有活人感的短评或回复，每条换着用不同句式开局，"
                "避开模板化重复起手式与角色禁用词，绝不说脏话或写八股总结。"
            )
    else:
        messages[1]["content"] += (
            "\n日常私聊怎么顺口自然怎么聊，允许顺着话题发挥联想或小傲娇吐槽，别写成工作汇报腔；"
            "只有核实状态或查具体记录时才严格按实报来。"
        )
    if mode == "direct_message" and "conversation" in event:
        messages[1]["content"] += (
            "\n会话记录按时间顺序排列：role_label 为“对方”(viewer)是来信人、“号主人工接管”(operator)是号主手动代回、"
            "“当前角色已发送”(oc)是你已发出的消息。务必结合号主接管后的最新语境自然承接未回复(open)的来信，不要重复号主已经回答过的内容。"
        )
    live_meta = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
    gift_context = event.get("gift_context") or live_meta.get("gift_context")
    live_outcome = event.get("live_outcome") or live_meta.get("live_outcome")
    if mode == "live" and (gift_context or live_outcome):
        messages[1]["content"] += (
            "\n若上下文包含 gift_context（礼物名称、数量、价值、含义及已执行的效果状态/摘要）或 live_outcome，"
            "按已确认的客观结果自然接话：结合当前角色性格自由表达反应（例如收到加班/互动类礼物时按人设调侃、撒娇或顺势互动，不必套用机械感谢模板），"
            "游戏或插件动作状态 enqueued 表示已排队生效。"
        )
    actors = None
    if mode == "comment_draft" and event.get("self_actor") and actor_formatter is not None:
        actors, actor_instruction = actor_formatter(event)
        if actor_instruction:
            messages[1]["content"] += "\n" + actor_instruction
    # Logical history and its compacted summary belong to ContextManager. Do not
    # inject a second, empty history snapshot after the actual conversation.
    optional = {"confirmed_relationship": relationship}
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
    if not operator_chat:
        if background := front_background(character, event["text"], history=history):
            optional["角色背景"] = background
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
                relationship_view=relationship,
            )
            verified_tier = live_meta.get("_actor_tier")
            if isinstance(verified_tier, str) and verified_tier in ACTOR_TIER_PRIORITY and resolved_identity.get("tier") == "stranger":
                resolved_identity["tier"] = verified_tier
                resolved_identity["priority"] = ACTOR_TIER_PRIORITY[verified_tier]
                resolved_identity["is_owner"] = bool(live_meta.get("_is_owner")) or verified_tier == "bound_owner"
        if isinstance(resolved_identity, dict) and resolved_identity:
            optional["actor_identity"] = resolved_identity
    if daily_routine and str(daily_routine).strip():
        optional["daily_routine"] = str(daily_routine).strip()
    if operator_chat:
        if anti_template_hint and str(anti_template_hint).strip():
            optional["anti_template_hint"] = str(anti_template_hint).strip()
        if local_clock and str(local_clock).strip():
            optional["local_clock"] = str(local_clock).strip()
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
    speaker = {"operator_chat": "对话者", "direct_message": "来信人"}.get(mode, "观众")
    messages.append({"role": "user", "content": f"当前{speaker}消息：" + json.dumps(wire_event, ensure_ascii=False)})
    resolved_unreadable = bool(
        unreadable_media
        or event.get("media_unreadable")
        or live_meta.get("media_unreadable")
    )
    if not operator_chat and (
        tail := build_volatile_tail(
            anti_template_hint=anti_template_hint,
            unreadable_media=resolved_unreadable,
            local_clock=local_clock,
            include_rule_anchor=include_rule_anchor,
        )
    ):
        messages.append({"role": "user", "content": tail})
    length_instruction = "按当前交流自然决定篇幅。"
    if mode == "live":
        style = character["style"]
        length_instruction = f"用{style.get('min_chars', 1)}到{style.get('max_chars', 60)}字回答。"
    suffix_content = (
        "JSON中的spoken_text写这一轮实际要说的话。"
        + length_instruction
        + "emotion和animation_id配合台词。reply_to填写当前event_id或留空。"
    )
    messages.append({"role": "system", "content": suffix_content})
    return messages
