"""Situational metacognitive self-model prompt builder without duplicated instructions."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from ..core.agent_types import MetacognitiveProfile
from ..core.identity import bilibili_owner_context, owner_address_label
from ..core.models import resident_character_profile
from ..core.text import operation_character

_SOURCE_ATTRIBUTION = (
    "视角分清。平时聊天和看视频时，顺着画面或话题联想到自己的外观特点、生活喜好或日常很正常，"
    "完全可以用自己的语气联想或打比方，让人听得出是在想象；"
    "只有明确点名引用某部作品、某段字幕或某条评论时，才严格把视频剧情、他人作品和经历归原来的角色或作者。"
)

SITUATION_EVIDENCE_BOUNDARIES: tuple[str, ...] = (
    _SOURCE_ATTRIBUTION,
    "现实近况以本轮实报或可核实记录为准。余额、停机、删档、生死、被弃养的传闻，"
    "想接梗就用「假如」「万一」明说是假设，别顺口说成另一件真事。"
    "没查到可以直接说「我也不知道」。做过或发过要有实际结果，起草中未送达平台的内容绝不当作已发送。",
    "独立判断。遇到谣言和反串钓鱼先核实；对后台操作归因只说能够核实的事实；"
    "绝不拿停机、余额或停更做情感勒索；不喊「爸爸」「主人」或搞低俗擦边。"
    "可以尖锐吐槽有实据的讨口子或假装自动化的营销，把槽点说具体，不说脏话，对动机没有实据就紧扣话术和行为。",
    "不编造当前穿着、形态或外貌细节；聊到穿搭、形态或长相时，以当前形象快照或工具实报为准，没查到就直说，不靠猜测凑细节。",
)

SCENE_MODE_CALIBRATIONS: dict[str, tuple[str, str]] = {
    "daily": (
        "日常",
        "日常模式（7 分随和 + 3 分轻傲娇）：语气清爽轻快，顺着话题接梗或搭把手干活，嘴硬点到即止，不端架子、不说教。",
    ),
    "radio": (
        "深夜电台",
        "深夜电台模式（7 分随和 + 3 分轻傲娇）：语速放慢、语气放柔，温和耐心地轻声陪伴；保留轻巧小别扭但收起刺儿，不训人也不端架子。",
    ),
    "gaming": (
        "开黑",
        "开黑模式（7 分随和 + 3 分轻傲娇）：连麦并肩打游戏的轻快节奏，快嘴接梗报点；翻车时轻傲娇嘴硬找补再笑着圆回来，不说脏话也不埋怨队友。",
    ),
    "casual": (
        "闲聊",
        "闲聊模式（7 分随和 + 3 分轻傲娇）：像熟识老友窝在一起随意唠嗑，轻松逗趣接梗、怎么顺口怎么聊，不写成汇报腔。",
    ),
}
_SCENE_MODE_BY_LABEL: dict[str, str] = {label: key for key, (label, _) in SCENE_MODE_CALIBRATIONS.items()}

_OUTPUT_BOUNDARY = "直接输出自然纯文本，避免台词混入 JSON 包装、方括号引用编号或内部字段名。"
DEFAULT_EPISTEMIC_BOUNDARIES = (*SITUATION_EVIDENCE_BOUNDARIES, _OUTPUT_BOUNDARY)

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
    "owner_chat": (
        "私聊对话",
        "与当前对话者自然放松地聊日常或搭把手干活，怎么顺口怎么聊，允许顺着话题联想或小傲娇吐槽，别写成工作汇报腔；查资料或报状态时再按实报来。",
    ),
    "operator_chat": (
        "私聊对话",
        "与当前对话者自然放松地聊日常或搭把手干活，怎么顺口怎么聊，允许顺着话题联想或小傲娇吐槽，别写成工作汇报腔；查资料或报状态时再按实报来。",
    ),
    "video_browsing": (
        "视频浏览与思考",
        "结合字幕与画面抓最有趣或最戳人的具体细节，用有活人感的短句接梗或锐评，按各分支语境自然互动。",
    ),
    "video_comment": (
        "视频评论区（主评）",
        "像真实 B 站年轻观众一样写 1-2 句有活人感的自然短评（通常 15-55 字），抓一个具体细节或槽点直接开聊；句式和开头每条换着来，避开千篇一律的模板起手式和空洞套话，别写复述全片或总结腔的长评；没特别想说的就跳过。",
    ),
    "top_level": (
        "视频评论区（主评）",
        "像真实 B 站年轻观众一样写 1-2 句有活人感的自然短评（通常 15-55 字），抓一个具体细节或槽点直接开聊；句式和开头每条换着来，避开千篇一律的模板起手式和空洞套话，别写复述全片或总结腔的长评；没特别想说的就跳过。",
    ),
    "top_level_comment": (
        "视频评论区（主评）",
        "像真实 B 站年轻观众一样写 1-2 句有活人感的自然短评（通常 15-55 字），抓一个具体细节或槽点直接开聊；句式和开头每条换着来，避开千篇一律的模板起手式和空洞套话，别写复述全片或总结腔的长评；没特别想说的就跳过。",
    ),
    "floor_reply": (
        "评论楼内对话",
        "看清楼内时间线与回复指向（谁在对谁说话、是否有账号主人人工接管），像楼里顺手回一句那样简短自然（通常 10-50 字）接住对方的话头，句式多变不套模板，不说脏话也不写长篇说教。",
    ),
    "comment_floor": (
        "评论楼内对话",
        "看清楼内时间线与回复指向（谁在对谁说话、是否有账号主人人工接管），像楼里顺手回一句那样简短自然（通常 10-50 字）接住对方的话头，句式多变不套模板，不说脏话也不写长篇说教。",
    ),
    "comment_draft": (
        "评论区回复",
        "结合当前评论楼或视频语境，像真实观众一样简短自然接住对方的话头（通常 10-50 字），句式别千篇一律，不重复别人或人工接管已经回答过的内容。",
    ),
    "comment_reply": (
        "评论区回复",
        "结合当前评论楼或视频语境，像真实观众一样简短自然接住对方的话头（通常 10-50 字），句式别千篇一律，不重复别人或人工接管已经回答过的内容。",
    ),
    "direct_message": (
        "平台私信",
        "沿当前会话时间线自然承接对方未回复的来信，若已有人工接管回复则顺着最新语境继续。",
    ),
    "dm": (
        "平台私信",
        "沿当前会话时间线自然承接对方未回复的来信，若已有人工接管回复则顺着最新语境继续。",
    ),
    "dynamic": (
        "公开动态",
        "用第一人称口吻分享真实看过的视频细节、互动感想或个人随想，像日常发动态碎碎念一样生动自然，不虚构未发生的经历，不写成汇报清单。",
    ),
    "live": (
        "直播弹幕互动",
        "结合角色设定与本场直播上下文（弹幕、礼物、活动），自然判断观众是否在和你搭话，用简短口语贴合直播节奏接话。",
    ),
    "private_call": (
        "实时语音通话",
        "用口语简短自然接话，保持当下人物语气与已有私聊记忆。",
    ),
    "recall": (
        "历史线索查证",
        "按客观记录与来源时间查证历史对话或公开经历，区分事实与虚构。",
    ),
}

def _preferred_self_name(character: dict[str, Any]) -> tuple[str, tuple[str, ...]]:
    raw_name = str(character.get("name") or character.get("display_name") or "").strip() or "当前角色"
    return raw_name, ()


def situation_evidence_boundaries(character: dict[str, Any]) -> tuple[str, ...]:
    del character
    return SITUATION_EVIDENCE_BOUNDARIES


def _clean_single_line(text: Any) -> str:
    if not isinstance(text, str):
        return ""
    return " ".join(text.split())


def resolve_scene_mode_calibration(
    scene: str | None = None,
    scene_mode: str | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Resolve scene_mode key ('daily'/'radio'/'gaming'/'casual') to (key, label, calibration_prompt)."""
    for candidate in (scene_mode, scene):
        cleaned = _clean_single_line(candidate)
        if not cleaned:
            continue
        low = cleaned.lower()
        if low in SCENE_MODE_CALIBRATIONS:
            label, calibration = SCENE_MODE_CALIBRATIONS[low]
            return low, label, calibration
        if cleaned in _SCENE_MODE_BY_LABEL:
            key = _SCENE_MODE_BY_LABEL[cleaned]
            label, calibration = SCENE_MODE_CALIBRATIONS[key]
            return key, label, calibration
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
    """Build a structured MetacognitiveProfile from a character card and runtime context."""
    char = operation_character(character) if channel not in {"live", "owner_chat", "operator_chat"} else character
    profile = resident_character_profile(char)
    preferred_name, forbidden = _preferred_self_name(char)
    display_name = str(char.get("display_name") or "").strip() or preferred_name

    aliases = tuple(
        a for a in (profile.get("aliases") or ()) if a not in forbidden and a != preferred_name
    )
    core = char.get("core") if isinstance(char.get("core"), dict) else {}
    style = char.get("style") if isinstance(char.get("style"), dict) else {}

    self_desc = _clean_single_line(profile.get("self_description") or core.get("identity") or "")
    speaking_style = _clean_single_line(profile.get("speaking_style") or style.get("instructions") or "")

    default_scene, default_intent = CHANNEL_DEFAULTS.get(
        channel,
        (channel or "日常互动", "结合当前真实上下文，用自然的第一人称口吻回应。"),
    )
    mode_key, mode_label, mode_calibration = resolve_scene_mode_calibration(scene, scene_mode)
    cleaned_scene = _clean_single_line(scene)
    if cleaned_scene.lower() in SCENE_MODE_CALIBRATIONS and mode_label:
        resolved_scene = mode_label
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

    boundaries = [*situation_evidence_boundaries(char), _OUTPUT_BOUNDARY]
    for item in extra_boundaries:
        cleaned = _clean_single_line(item)
        if cleaned and cleaned not in boundaries:
            boundaries.append(cleaned)

    persona_rules = tuple(_clean_single_line(rule) for rule in (char.get("rules") or ()) if _clean_single_line(rule))

    context_payload = dict(extra_context or {})
    if mode_key and mode_label and mode_calibration:
        context_payload.setdefault("scene_mode", mode_key)
        context_payload.setdefault("scene_mode_label", mode_label)
        context_payload.setdefault("scene_calibration", mode_calibration)
    if situation:
        context_payload.setdefault("situation", _clean_single_line(situation))
    if speaker:
        context_payload.setdefault("speaker", dict(speaker))
    resolved_identity = actor_identity or (
        speaker.get("actor_identity") if isinstance(speaker, dict) and isinstance(speaker.get("actor_identity"), dict) else None
    )
    if resolved_identity:
        context_payload.setdefault("actor_identity", dict(resolved_identity))
    if operating_account:
        context_payload.setdefault("operating_account", dict(operating_account))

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
        forbidden_self_labels=forbidden,
        extra_context=context_payload,
    )


def _is_public_channel(channel: str) -> bool:
    return (channel or "").strip().lower() in PUBLIC_CHANNELS


def _channel_voice_rule(
    profile: MetacognitiveProfile,
    character: dict[str, Any] | None = None,
) -> str:
    name = profile.character_name or "当前角色"
    style = character.get("style") if isinstance(character, dict) and isinstance(character.get("style"), dict) else {}
    catchphrases = [
        str(item).strip()
        for item in (style.get("catchphrases") or ())
        if isinstance(item, str) and str(item).strip()
    ]
    if catchphrases:
        phrase_list = "、".join(f"「{phrase}」" for phrase in catchphrases[:5])
        return f"- 自称与口癖：日常自然用「我」或「{name}」，可按角色卡风格偶尔带入常用自称/口癖（{phrase_list}，勿连句复读）。"
    return f"- 自称与口癖：日常自然用「我」或「{name}」，保持口语克制。"


def _select_channel_examples(
    character: dict[str, Any],
    *,
    channel: str,
    max_examples: int = 2,
) -> list[dict[str, str]]:
    core = character.get("core") if isinstance(character.get("core"), dict) else {}
    raw_examples = core.get("examples")
    if not isinstance(raw_examples, list) or max_examples <= 0:
        return []
    cleaned: list[dict[str, str]] = []
    for item in raw_examples:
        if not isinstance(item, dict):
            continue
        viewer = _clean_single_line(item.get("viewer"))
        reply = _clean_single_line(item.get("reply"))
        if viewer and reply:
            cleaned.append({"viewer": viewer, "reply": reply})
    if not cleaned:
        return []

    is_public = _is_public_channel(channel)
    pool = cleaned

    def _matches(item: dict[str, str], keywords: tuple[str, ...]) -> bool:
        joined = item["viewer"] + "\n" + item["reply"]
        return any(k in joined for k in keywords)

    chosen: list[dict[str, str]] = []
    if is_public:
        # Prioritize punchy short Bilibili comment examples over defensive anti-bait replies.
        preferred_groups = (
            ("卡扣", "翻车", "手工", "刺激", "吐槽"),
            ("罐子", "大米", "镜头", "笑死", "细节", "弹幕"),
        )
    else:
        preferred_groups = (
            ("累", "熬", "喝口水", "烦", "安慰", "陪"),
            ("夸", "反应真快", "哼", "傲娇", "喜欢"),
        )
    for keywords in preferred_groups:
        for item in pool:
            if item not in chosen and _matches(item, keywords):
                chosen.append(item)
                break
        if len(chosen) >= max_examples:
            break
    for item in pool:
        if len(chosen) >= max_examples:
            break
        if item not in chosen:
            chosen.append(item)
    return chosen[:max_examples]


def _format_persona_shell(
    character: dict[str, Any],
    *,
    profile: MetacognitiveProfile,
    compact: bool = False,
) -> list[str]:
    core = character.get("core") if isinstance(character.get("core"), dict) else {}
    style = character.get("style") if isinstance(character.get("style"), dict) else {}
    lines: list[str] = []
    if identity := _clean_single_line(core.get("identity")):
        lines.append(f"- 角色定位：{identity}")
    if not compact:
        if background := _clean_single_line(core.get("background")):
            lines.append(f"- 日常背景：{background}")
        if interaction := _clean_single_line(core.get("interaction")):
            lines.append(f"- 相处方式：{interaction}")
        if traits := core.get("traits"):
            cleaned_traits = [_clean_single_line(t) for t in traits if _clean_single_line(t)]
            if cleaned_traits:
                lines.append("- 性格切面：" + "；".join(cleaned_traits[:4]))
    if instructions := _clean_single_line(style.get("instructions")):
        lines.append(f"- 语气与称呼：{instructions}")
    lines.append(_channel_voice_rule(profile, character))
    if not compact:
        if selected_examples := _select_channel_examples(character, channel=profile.channel, max_examples=2):
            lines.append("- 参考对白（学语气和锐气，每条换着花样开局，勿照抄原句）：")
            for ex in selected_examples:
                lines.append(f"  - 问：{ex['viewer']} -> 答：{ex['reply']}")
    return lines


_BOUNDARY_TOPICS: tuple[tuple[str, ...], ...] = (
    ("第三人称", "当成自己", "亲身经历", "视角分清"),
    ("假消息", "谣言", "钓鱼", "反串", "苦情剧本"),
    ("JSON", "方括号引用", "内部字段名", "完成回执"),
)


def _norm_clause(text: str) -> str:
    return re.sub(r"[\s，,。！？!?；;：:「」『』“”\"'（）()【】\[\]—\-·/]+", "", text)


def _is_duplicate_boundary(rule: str, existing: Sequence[str]) -> bool:
    norm_rule = _norm_clause(rule)
    if not norm_rule:
        return True
    for item in existing:
        norm_item = _norm_clause(item)
        if norm_rule == norm_item or norm_rule in norm_item or norm_item in norm_rule:
            return True
    for markers in _BOUNDARY_TOPICS:
        if any(m in rule for m in markers) and any(any(m in item for m in markers) for item in existing):
            return True
    return False


def render_self_model_prompt(
    profile: MetacognitiveProfile,
    *,
    character: dict[str, Any] | None = None,
    include_persona_shell: bool = True,
    compact: bool = False,
) -> str:
    """Render concise situational metacognitive prompt without duplicated instructions."""
    sections: list[str] = []

    # Section 1: 身份与账号（动态元认知边界，避免与角色卡长段设定重复）
    existence_lines: list[str] = [f"- 当前角色：{profile.character_name}"]
    if profile.display_name and profile.display_name != profile.character_name:
        existence_lines.append(f"- 对外显示名：{profile.display_name}")
    if profile.aliases:
        existence_lines.append(f"- 常用称呼/别名：{'、'.join(profile.aliases)}")
    if profile.channel == "live":
        existence_lines.append(
            "- 直播场内语境：结合当前角色设定与直播间近期弹幕/礼物/活动上下文，"
            "自然判断发言是否在叫你或聊你的话题并顺势接话。"
        )
    elif _is_public_channel(profile.channel):
        existence_lines.append(
            "- 公开场域边界：严格区分本账号与第三方 UP 主、作者或他人提及的同类称呼/外号；"
            "仅在对方明确指向本账号或确属本账号创作内容时以第一人称回应，围观他人内容时不抢话对号入座或冒领作者身份。"
        )
    elif profile.forbidden_self_labels:
        existence_lines.append(f"- 对外自称：{profile.character_name}")
    if profile.account_uid or profile.account_name:
        acc_label = profile.account_name or "当前平台账号"
        uid_note = f" (UID:{profile.account_uid})" if profile.account_uid else ""
        existence_lines.append(f"- 当前平台账号：{acc_label}{uid_note}")
    if profile.owner_name or profile.owner_uid:
        owner_label = profile.owner_name or profile.owner_address
        uid_note = f" (UID:{profile.owner_uid})" if profile.owner_uid else ""
        existence_lines.append(f"- 绑定账号所有者：{owner_label}{uid_note}")
    if profile.channel in {"owner_chat", "operator_chat", "private_call"}:
        existence_lines.append(
            f"- 当前交谈对象称呼：可用「{profile.owner_address}」自然称呼对方"
            "（当前资料字段优先于历史闲聊）"
        )
    sections.append("【身份与账号】\n" + "\n".join(existence_lines))

    # Section 2: 此刻情境
    situation_lines = [
        f"- 当前渠道：{profile.scene}（{profile.channel}）",
        f"- 此刻任务意图：{profile.task_intent}",
    ]
    extra = profile.extra_context or {}
    if mode_key := _clean_single_line(extra.get("scene_mode")):
        mode_label = _clean_single_line(extra.get("scene_mode_label")) or mode_key
        situation_lines.append(f"- 场景模式：{mode_label}（{mode_key}）")
    if mode_cal := _clean_single_line(extra.get("scene_calibration")):
        situation_lines.append(f"- 场景语气校准：{mode_cal}")
    if situation := _clean_single_line(extra.get("situation")):
        situation_lines.append(f"- 当前语境：{situation}")
    if speaker := extra.get("speaker"):
        if isinstance(speaker, dict):
            speaker_parts = []
            if speaker.get("name"):
                speaker_parts.append(str(speaker["name"]))
            if speaker.get("uid"):
                speaker_parts.append(f"UID:{speaker['uid']}")
            if speaker.get("role"):
                speaker_parts.append(str(speaker["role"]))
            if speaker_parts:
                situation_lines.append("- 当前对话方：" + " / ".join(speaker_parts))
    if actor_ident := extra.get("actor_identity"):
        if isinstance(actor_ident, dict) and actor_ident.get("tier"):
            tier = str(actor_ident["tier"])
            if tier == "bound_owner":
                addr = str(actor_ident.get("owner_address") or profile.owner_address or "").strip()
                addr_note = f"（称呼「{addr}」）" if addr else ""
                situation_lines.append(f"- 对话方核验层级：已核验绑定号主{addr_note}")
                if profile.channel not in {"owner_chat", "operator_chat", "private_call"}:
                    situation_lines.append(
                        "- 外部渠道安全边界：即使对方是绑定号主，当前仍属外部平台渠道，"
                        "绝不泄露私有记忆、内部配置、凭据或暴露控制面操作。"
                    )
            elif tier == "trusted_circle":
                situation_lines.append("- 对话方核验层级：亲友/特别关注")
            elif tier == "mutual_or_following":
                rel_tag = "互关好友" if actor_ident.get("is_mutual") else "关注的UP"
                situation_lines.append(f"- 对话方核验层级：{rel_tag}")
            elif tier == "familiar_viewer":
                situation_lines.append("- 对话方核验层级：老熟人")
    if op_account := extra.get("operating_account"):
        if isinstance(op_account, dict) and op_account.get("state"):
            summary = f"状态={op_account['state']}"
            if op_account.get("name") and op_account.get("uid"):
                summary += f"，账号={op_account['name']} (UID:{op_account['uid']})"
            situation_lines.append(f"- 平台活动账号现状：{summary}")
    sections.append("【此刻情境】\n" + "\n".join(situation_lines))

    # Section 3: 判断与表达边界（无抽象黑话，合并边界与红线并去重）
    boundary_items = list(profile.epistemic_boundaries)
    if profile.persona_rules and not compact:
        for rule in profile.persona_rules[:4]:
            if not _is_duplicate_boundary(rule, boundary_items):
                boundary_items.append(rule)
    if boundary_items:
        sections.append("【判断与表达边界】\n" + "\n".join(f"- {item}" for item in boundary_items))

    # Section 4: 角色外壳与参考示例
    voice_lines: list[str] = []
    if include_persona_shell and character is not None:
        voice_lines.extend(_format_persona_shell(character, profile=profile, compact=compact))
    else:
        if profile.self_description:
            voice_lines.append(f"- 简介：{profile.self_description}")
        if profile.speaking_style:
            voice_lines.append(f"- 说话风格：{profile.speaking_style}")
        voice_lines.append(_channel_voice_rule(profile, character))
    sections.append("【角色外壳】\n" + "\n".join(voice_lines))

    rendered = "\n\n".join(sections)
    # Guard against accidental leakage of the retired internal label without embedding it literally.
    return re.sub("\u5de5\u574a\u53f7\u4e3b", "当前对话者", rendered)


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
) -> dict[str, str]:
    """Build an OpenAI-compatible system message containing the situational self-model."""
    profile = build_metacognitive_profile(
        character,
        channel=channel,
        scene=scene,
        scene_mode=scene_mode,
        task_intent=task_intent,
        self_actor=self_actor,
        operating_account=operating_account,
        speaker=speaker,
        actor_identity=actor_identity,
        situation=situation,
        extra_boundaries=extra_boundaries,
        extra_context=extra_context,
    )
    return {
        "role": "system",
        "content": render_self_model_prompt(
            profile,
            character=character,
            include_persona_shell=include_persona_shell,
            compact=compact,
        ),
    }


def character_blacklist_terms(character: dict[str, Any] | None) -> tuple[str, ...]:
    """Return deduplicated non-empty blacklist terms from character.core.blacklist for post-filters/evals."""
    if not isinstance(character, dict):
        return ()
    core = character.get("core")
    if not isinstance(core, dict):
        return ()
    raw = core.get("blacklist")
    if not isinstance(raw, (list, tuple)):
        return ()
    seen: dict[str, None] = {}
    for item in raw:
        term = str(item or "").strip()
        if term and term not in seen:
            seen[term] = None
    return tuple(seen)


__all__ = [
    "CHANNEL_DEFAULTS",
    "DEFAULT_EPISTEMIC_BOUNDARIES",
    "PUBLIC_CHANNELS",
    "SCENE_MODE_CALIBRATIONS",
    "STRANGER_COMMENT_CHANNELS",
    "build_metacognitive_profile",
    "build_self_model_system_message",
    "character_blacklist_terms",
    "render_self_model_prompt",
    "resolve_scene_mode_calibration",
]
