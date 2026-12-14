"""Stateless prefix-cache friendly World-State prompt frame builder for live turns."""

from __future__ import annotations

import json
from typing import Any

from ..core.identity import (
    ACTOR_TIER_PRIORITY,
    BILIBILI_OWNER_INSTRUCTION,
    bilibili_owner_context,
    resolve_actor_identity,
)
from ..core.store import dump
from ..persona.characters.background import front_background
from ..persona.characters.front_persona import expressive_persona
from ..persona.context.message_builder import SYSTEM_RULES
from ..persona.context.temporal import build_volatile_tail, format_volatile_clock
from ..persona.self_model import situation_evidence_boundaries


def build_live_world_state_messages(
    live: Any,
    daily_memory: Any,
    character: dict[str, Any],
    event: dict[str, Any],
    relationship: dict[str, Any] | None,
    *,
    evidence: dict[str, Any],
    organized: list[dict[str, Any]],
    unified_items: list[dict[str, Any]],
    daily_memory_enabled: bool,
    scene: Any,
    activity_state: str = "",
    local_clock: str = "",
    cognitive_brief: dict[str, Any] | Any = None,
    cognitive_tail: list[dict[str, Any]] | None = None,
    interrupted_spoken: str | None = None,
) -> list[dict[str, Any]]:
    """Build compact stateless World-State prompt messages without ContextManager history."""
    system_content = SYSTEM_RULES + json.dumps(expressive_persona(character), ensure_ascii=False)
    scene_rules = [
        "当前交流场景：直播弹幕",
        *situation_evidence_boundaries(character),
        (
            "若上下文包含 gift_context（礼物名称、数量、价值、含义及已执行的效果状态/摘要）或 live_outcome，"
            "按已确认的客观结果自然接话：结合当前角色性格自由表达反应，游戏或插件动作状态 enqueued 表示已排队生效。"
        ),
    ]
    if character.get("bilibili_owner"):
        scene_rules.append(BILIBILI_OWNER_INSTRUCTION)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_content + "\n\n" + "\n".join(scene_rules)}
    ]

    slow_sections: list[str] = []
    if unified_items:
        slow_sections.append(
            "已保存的长期公开记忆（自然承接背景即可，勿生硬复读）：\n"
            + "\n".join(f"- {item['content']}" for item in unified_items)
        )
    anecdotes = (
        daily_memory.get_active_anecdotes(
            character["id"],
            character.get("version", 1),
            query_text="",
            days=3,
            limit=2,
            max_tokens=150,
            include_incidents=False,
        )
        if daily_memory_enabled and daily_memory
        else []
    )
    if anecdotes:
        slow_sections.append("近期生活与社群新鲜事：" + dump(anecdotes))
    if organized:
        slow_sections.append(
            "与当前话题相关的记忆：" + dump([{"note": row["anecdote"]} for row in organized])
        )
    brain = getattr(live, "cognitive_brain", None)
    brief_payload: dict[str, Any] = {}
    raw_brief = cognitive_brief if cognitive_brief is not None else getattr(brain, "brief", None)
    if raw_brief is not None:
        if hasattr(raw_brief, "to_prompt_payload"):
            brief_payload = raw_brief.to_prompt_payload()
        elif hasattr(raw_brief, "model_dump"):
            brief_payload = raw_brief.model_dump()
        elif isinstance(raw_brief, dict):
            brief_payload = dict(raw_brief)
    has_brief_content = bool(
        brief_payload
        and any(
            brief_payload.get(k)
            for k in (
                "active_goal",
                "plan_steps",
                "running_narrative",
                "callback_jokes",
                "speaking_hints",
                "game_directives",
            )
        )
    )
    if has_brief_content:
        slow_sections.append("【慢脑实时简报·CognitiveBrief】\n" + dump(brief_payload))
    else:
        narrative = getattr(live, "narrative_summary", None) or {}
        narrative_text = str(narrative.get("text") or "").strip()
        if narrative_text:
            slow_sections.append("【本场气氛小结·仅供叙事连贯参考，非事实依据】\n" + narrative_text)
    tail_turns = cognitive_tail
    if tail_turns is None and brain is not None and callable(getattr(brain, "tail_turns", None)):
        tail_turns = brain.tail_turns(limit=2, include_owner=False)
    if tail_turns:
        slow_sections.append("【近期实况对话片段】\n" + dump(tail_turns))
    if activity_state and str(activity_state).strip():
        slow_sections.append(str(activity_state).strip())
    if slow_sections:
        messages.append({"role": "user", "content": "\n\n".join(slow_sections)})

    live_meta = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
    gift_context = event.get("gift_context") or live_meta.get("gift_context")
    live_outcome = event.get("live_outcome") or live_meta.get("live_outcome")
    world_state = live.project_world_state(event, scene=scene)
    snapshot: dict[str, Any] = {
        "world_state": world_state,
        "confirmed_relationship": relationship or {},
    }
    consumed_interrupted = interrupted_spoken
    if consumed_interrupted is None and callable(getattr(live, "consume_interrupted_spoken", None)):
        consumed_interrupted = live.consume_interrupted_spoken()
    if isinstance(consumed_interrupted, str) and consumed_interrupted.strip():
        snapshot["interrupted_spoken"] = consumed_interrupted.strip()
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
        snapshot["gift_context"] = gift_summary
    if live_outcome:
        snapshot["live_outcome"] = live_outcome
    if background := front_background(character, event.get("text", ""), history=()):
        snapshot["角色背景"] = background
    active_lore = [
        entry["text"]
        for entry in character.get("lore", [])
        if any(word in (event.get("text") or "") for word in entry.get("keywords", []))
    ][:3]
    if active_lore:
        snapshot["active_lore"] = active_lore
    if owner := bilibili_owner_context(character, event.get("platform"), event.get("platform_user_id")):
        snapshot.update(owner)
    resolved_identity = event.get("actor_identity")
    if resolved_identity is None and event.get("platform_user_id"):
        self_uid = live_meta.get("_live_account") or event.get("account_id")
        resolved_identity = resolve_actor_identity(
            event.get("platform") or "bilibili",
            event.get("platform_user_id"),
            character=character,
            self_uid=self_uid,
            relationship_view=relationship,
        )
        verified_tier = live_meta.get("_actor_tier")
        if (
            isinstance(verified_tier, str)
            and verified_tier in ACTOR_TIER_PRIORITY
            and resolved_identity.get("tier") == "stranger"
        ):
            resolved_identity["tier"] = verified_tier
            resolved_identity["priority"] = ACTOR_TIER_PRIORITY[verified_tier]
            resolved_identity["is_owner"] = bool(live_meta.get("_is_owner")) or verified_tier == "bound_owner"
    if isinstance(resolved_identity, dict) and resolved_identity:
        snapshot["actor_identity"] = resolved_identity
    if evidence.get("evidence"):
        snapshot["grounded_evidence"] = evidence
    messages.append({"role": "user", "content": "直播间状态快照：" + json.dumps(snapshot, ensure_ascii=False)})

    wire_event = (
        {key: value for key, value in event.items() if key != "actor_identity"}
        if "actor_identity" in event
        else event
    )
    messages.append({"role": "user", "content": "当前观众消息：" + json.dumps(wire_event, ensure_ascii=False)})
    tz_name = live.timezone() if callable(getattr(live, "timezone", None)) else "Asia/Taipei"
    resolved_clock = local_clock or format_volatile_clock(tz_name=tz_name)
    if tail := build_volatile_tail(
        unreadable_media=bool(event.get("media_unreadable") or live_meta.get("media_unreadable")),
        local_clock=resolved_clock,
        include_rule_anchor=True,
    ):
        messages.append({"role": "user", "content": tail})
    style = character["style"]
    messages.append(
        {
            "role": "system",
            "content": (
                f"JSON中的spoken_text写这一轮实际要说的话。用{style.get('min_chars', 1)}到{style.get('max_chars', 60)}字回答。"
                "emotion和animation_id配合台词。reply_to填写当前event_id或留空。禁止编造未发生的事实，仅以当前状态快照与原文证据为准。"
            ),
        }
    )
    return messages
