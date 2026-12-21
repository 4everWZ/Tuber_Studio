"""Thin adapter backed by PersonaPromptCompiler for Layer 0/1 prompt assembly."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from ..core.agent_types import MetacognitiveProfile
from ..core.identity import bilibili_owner_context, owner_address_label
from ..core.models import resident_character_profile
from ..core.text import operation_character
from .runtime.compiler import PersonaPromptCompiler
from .runtime.models import TIER_ORDER, RelationshipTier, normalize_scene_mode
from .runtime.rules_loader import load_fsm_rules

_CORE_BOUNDARIES: tuple[str, ...] = (
    "分清本人视角与作品剧情或他人经历，仅凭可核实记录作答，未查到直说不知道。",
    "仅输出自然纯文本，不混入 JSON、内部字段名或脏话，不把草稿当作已送达。",
    "依当前场景自然接话，不编造未核实的近况、外观或外部承诺。",
)

SCENE_MODE_CALIBRATIONS: dict[str, tuple[str, str]] = {
    "chat": (
        "闲聊",
        "闲聊模式：自然随和、轻松接梗，怎么顺口怎么聊，不端架子、不写成汇报腔。",
    ),
    "game": (
        "开黑",
        "开黑模式：连麦并肩打游戏的轻快节奏，快嘴接梗报点，翻车嘴硬后笑着圆回来。",
    ),
    "radio": (
        "深夜电台",
        "深夜电台模式：语速放慢、语气放柔，温和耐心地轻声陪伴。",
    ),
    "work": (
        "协作干活",
        "协作干活模式：利落直接、条理清晰，先给结论再补关键细节，保持轻巧活泼感。",
    ),
}
_SCENE_MODE_BY_LABEL: dict[str, str] = {label: key for key, (label, _) in SCENE_MODE_CALIBRATIONS.items()}
_SCENE_ALIASES: dict[str, str] = {
    "daily": "chat",
    "casual": "chat",
    "日常": "chat",
    "闲聊": "chat",
    "gaming": "game",
    "开黑": "game",
    "深夜电台": "radio",
    "工作": "work",
    "协作干活": "work",
}

DEFAULT_EPISTEMIC_BOUNDARIES = _CORE_BOUNDARIES

PUBLIC_CHANNELS: frozenset[str] = frozenset(
    {
        "video_browsing",
        "video_comment",
        "top_level",
        "top_level_comment",
        "floor_reply",
        "comment_floor",
        "comment_draft",
        "comment_reply",
        "dynamic",
        "dynamic_post",
        "dynamic_reply",
    }
)

STRANGER_COMMENT_CHANNELS: frozenset[str] = frozenset(
    {
        "video_browsing",
        "video_comment",
        "top_level",
        "top_level_comment",
        "floor_reply",
        "comment_floor",
        "comment_draft",
        "comment_reply",
    }
)

CHANNEL_DEFAULTS: dict[str, tuple[str, str]] = {
    "owner_chat": ("私聊对话", "与当前对话者自然放松地聊日常或搭把手干活。"),
    "operator_chat": ("私聊对话", "与当前对话者自然放松地聊日常或搭把手干活。"),
    "video_browsing": ("视频浏览与思考", "结合字幕与画面抓具体细节，自然短句接梗。"),
    "video_comment": ("视频评论区（主评）", "写 1-2 句自然短评，抓具体细节直接开聊。"),
    "top_level": ("视频评论区（主评）", "写 1-2 句自然短评，抓具体细节直接开聊。"),
    "top_level_comment": ("视频评论区（主评）", "写 1-2 句自然短评，抓具体细节直接开聊。"),
    "floor_reply": ("评论楼内对话", "看清楼内时间线与回复指向，简短自然接话。"),
    "comment_floor": ("评论楼内对话", "看清楼内时间线与回复指向，简短自然接话。"),
    "comment_draft": ("评论区回复", "结合当前语境简短自然接住对方的话头。"),
    "comment_reply": ("评论区回复", "结合当前语境简短自然接住对方的话头。"),
    "direct_message": ("平台私信", "沿当前会话时间线自然承接未回复来信。"),
    "dm": ("平台私信", "沿当前会话时间线自然承接未回复来信。"),
    "dynamic": ("公开动态", "第一人称自然分享真实看过的细节或感想。"),
    "live": ("直播弹幕互动", "结合弹幕与场内上下文自然短句接话。"),
    "private_call": ("实时语音通话", "用口语简短自然接话，保持当下人物语气。"),
    "recall": ("历史线索查证", "按客观记录与来源时间查证，区分事实与虚构。"),
}

_COMPILER: PersonaPromptCompiler | None = None


def _compiler() -> PersonaPromptCompiler:
    global _COMPILER
    if _COMPILER is None:
        _COMPILER = PersonaPromptCompiler(load_fsm_rules())
    return _COMPILER


def _clean_single_line(text: Any) -> str:
    if not isinstance(text, str):
        return ""
    return " ".join(text.split())


def situation_evidence_boundaries(character: dict[str, Any]) -> tuple[str, ...]:
    del character
    return _CORE_BOUNDARIES


def resolve_scene_mode_calibration(
    scene: str | None = None,
    scene_mode: str | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Resolve scene_mode key or legacy alias into canonical (key, label, calibration_prompt)."""
    for candidate in (scene_mode, scene):
        cleaned = _clean_single_line(candidate)
        if not cleaned:
            continue
        low = cleaned.lower()
        canonical = _SCENE_ALIASES.get(low) or _SCENE_ALIASES.get(cleaned) or _SCENE_MODE_BY_LABEL.get(cleaned) or low
        if canonical in SCENE_MODE_CALIBRATIONS:
            label, calibration = SCENE_MODE_CALIBRATIONS[canonical]
            return canonical, label, calibration
    return None, None, None


def build_metacognitive_profile(
    character: dict[str, Any],
    *,
    channel: str = "owner_chat",
    scene: str | None = None,
    scene_mode: str | None = None,
    task_intent: str | None = None,
    self_actor: dict[str, Any] | None = None,
    operating_account: dict[str, Any] | None = None,
    speaker: dict[str, Any] | None = None,
    actor_identity: dict[str, Any] | None = None,
    situation: str | None = None,
    extra_boundaries: Sequence[str] = (),
    extra_context: dict[str, Any] | None = None,
) -> MetacognitiveProfile:
    """Build a structured MetacognitiveProfile (dynamic fields kept out of Layer 0 static rendering)."""
    char = operation_character(character) if channel not in {"live", "owner_chat", "operator_chat"} else character
    profile = resident_character_profile(char)
    preferred_name = str(char.get("name") or char.get("display_name") or "").strip() or "当前角色"
    display_name = str(char.get("display_name") or "").strip() or preferred_name

    aliases = tuple(a for a in (profile.get("aliases") or ()) if a != preferred_name)
    core = char.get("core") if isinstance(char.get("core"), dict) else {}
    style = char.get("style") if isinstance(char.get("style"), dict) else {}

    self_desc = _clean_single_line(profile.get("self_description") or core.get("identity") or "")
    speaking_style = _clean_single_line(profile.get("speaking_style") or style.get("instructions") or "")

    default_scene, default_intent = CHANNEL_DEFAULTS.get(
        channel,
        (channel or "日常互动", "结合当前真实上下文，用自然的第一人称口吻回应。"),
    )
    mode_key, mode_label, _ = resolve_scene_mode_calibration(scene, scene_mode)
    cleaned_scene = _clean_single_line(scene)
    if mode_key and (cleaned_scene.lower() in SCENE_MODE_CALIBRATIONS or cleaned_scene.lower() in _SCENE_ALIASES):
        resolved_scene = mode_label or default_scene
    else:
        resolved_scene = cleaned_scene or mode_label or default_scene
    resolved_intent = _clean_single_line(task_intent) or default_intent

    owner_ctx = bilibili_owner_context(char, (self_actor or {}).get("platform"), (speaker or {}).get("uid"))
    owner_info = owner_ctx.get("bilibili_owner") if isinstance(owner_ctx.get("bilibili_owner"), dict) else {}
    owner_uid = str(owner_info.get("uid") or "").strip() or None
    owner_name = str(owner_info.get("name") or "").strip() or None

    actor = self_actor or {}
    account_uid = str(actor.get("account_uid") or (operating_account or {}).get("uid") or "").strip() or None
    account_name = (
        str(actor.get("account_display_name") or (operating_account or {}).get("name") or "").strip() or None
    )

    boundaries = list(_CORE_BOUNDARIES)
    for item in extra_boundaries:
        cleaned = _clean_single_line(item)
        if cleaned and cleaned not in boundaries:
            boundaries.append(cleaned)

    persona_rules = tuple(_clean_single_line(rule) for rule in (char.get("rules") or ()) if _clean_single_line(rule))
    context_payload = dict(extra_context or {})
    if mode_key:
        context_payload.setdefault("scene_mode", mode_key)
    if situation:
        context_payload.setdefault("situation", _clean_single_line(situation))

    return MetacognitiveProfile(
        character_id=str(char.get("id") or "default"),
        character_name=preferred_name,
        display_name=display_name,
        aliases=aliases,
        self_description=self_desc,
        speaking_style=speaking_style,
        owner_address=owner_address_label(char),
        owner_uid=owner_uid,
        owner_name=owner_name,
        account_uid=account_uid,
        account_name=account_name,
        channel=channel,
        scene=resolved_scene,
        task_intent=resolved_intent,
        epistemic_boundaries=tuple(boundaries),
        persona_rules=persona_rules,
        forbidden_self_labels=(),
        extra_context=context_payload,
    )


def _profile_to_card(profile: MetacognitiveProfile, character: dict[str, Any] | None) -> dict[str, Any]:
    if isinstance(character, dict) and character:
        return character
    return {
        "id": profile.character_id,
        "name": profile.character_name,
        "display_name": profile.display_name or profile.character_name,
        "aliases": list(profile.aliases),
        "self_description": profile.self_description,
        "speaking_style": profile.speaking_style,
        "core": {"identity": profile.self_description} if profile.self_description else {},
        "style": {"instructions": profile.speaking_style} if profile.speaking_style else {},
    }


def render_self_model_prompt(
    profile: MetacognitiveProfile,
    *,
    character: dict[str, Any] | None = None,
    include_persona_shell: bool = True,
    compact: bool = False,
) -> str:
    """Compile static Layer 0 Core Identity via PersonaPromptCompiler (zero dynamic fields)."""
    del include_persona_shell, compact
    card = _profile_to_card(profile, character)
    if profile.channel not in {"live", "owner_chat", "operator_chat"} and isinstance(character, dict):
        card = operation_character(card)
    core_text = _compiler().compile_core_identity(card)
    return re.sub("\u5de5\u574a\u53f7\u4e3b", "当前对话者", core_text)


def build_self_model_system_message(
    character: dict[str, Any],
    *,
    channel: str = "owner_chat",
    scene: str | None = None,
    scene_mode: str | None = None,
    task_intent: str | None = None,
    self_actor: dict[str, Any] | None = None,
    operating_account: dict[str, Any] | None = None,
    speaker: dict[str, Any] | None = None,
    actor_identity: dict[str, Any] | None = None,
    situation: str | None = None,
    include_persona_shell: bool = True,
    compact: bool = False,
    extra_boundaries: Sequence[str] = (),
    extra_context: dict[str, Any] | None = None,
    tier: RelationshipTier | None = None,
) -> dict[str, str]:
    """Build a static Layer 0 (+ matched Layer 1 Skill) system message via PersonaPromptCompiler."""
    del self_actor, operating_account, situation, include_persona_shell, compact, extra_boundaries
    card = operation_character(character) if channel not in {"live", "owner_chat", "operator_chat"} else character
    compiler = _compiler()
    layer0 = compiler.compile_core_identity(card)
    resolved_scene = normalize_scene_mode(scene_mode or scene, default="chat") if (scene_mode or scene) else None
    resolved_tier = tier
    if resolved_tier is None:
        for source in (
            speaker.get("relationship") if isinstance(speaker, dict) else None,
            extra_context.get("relationship") if isinstance(extra_context, dict) else None,
        ):
            if isinstance(source, dict):
                raw_tier = str(source.get("tier") or "").strip().upper()
                if raw_tier in TIER_ORDER:
                    resolved_tier = raw_tier  # type: ignore[assignment]
                    break
        if resolved_tier is None and (speaker is not None or actor_identity is not None):
            resolved_tier = "STRANGER"
    layer1 = compiler.compile_mounted_skills(
        card,
        scene_key=resolved_scene,
        tier=resolved_tier,
        channel=channel,
    )
    parts = [layer0]
    if layer1:
        parts.append(layer1)
    if cleaned_intent := _clean_single_line(task_intent):
        parts.append(f"当前任务：{cleaned_intent}")
    rendered = re.sub("\u5de5\u574a\u53f7\u4e3b", "当前对话者", "\n\n".join(parts))
    return {"role": "system", "content": rendered}


__all__ = [
    "CHANNEL_DEFAULTS",
    "DEFAULT_EPISTEMIC_BOUNDARIES",
    "PUBLIC_CHANNELS",
    "SCENE_MODE_CALIBRATIONS",
    "STRANGER_COMMENT_CHANNELS",
    "build_metacognitive_profile",
    "build_self_model_system_message",
    "render_self_model_prompt",
    "resolve_scene_mode_calibration",
    "situation_evidence_boundaries",
]
