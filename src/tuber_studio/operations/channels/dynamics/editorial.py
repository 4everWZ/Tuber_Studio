"""Pre-drafting editorial intent/topic selection shared across native and structured dynamics."""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import Field, ValidationError

from ....core.identity import identity_messages
from ....core.meter import budgeted_json
from ....core.models import StrictModel, content_hash, tool_function
from ....core.text import operation_character, operation_output_diagnostics
from ....infra.inference.api_providers import APIProvider
from ....infra.inference.responses_provider import ResponsesClient
from ....persona.characters.front_persona import expressive_persona
from ...kernel.feedback import coordinator_for
from ...kernel.generation import generate_with_recovery
from ...kernel.session import _call_single_turn, _normalize_calls, _uses_mock_transport
from ...kernel.tools import operation_tool_definitions
from .mention_intent import invitation_options
from .rhythm import editorial_context

EDITORIAL_INTENT_MAX_TOKENS = 1024
_MAX_SAFE_INTEGER = (1 << 53) - 1
_GENERIC_POST_REASONS = frozenset({"分享近期经历与互动", "分享当下随想与观察"})
_RULE_PREGATE_EXACT = frozenset({
    "尚未达到角色动态最小发布间隔",
    "角色已达到24小时动态发布上限",
    "尚未达到动态最小发布间隔",
    "已有待发动态，暂不拟稿",
    "直播队列繁忙，延后动态评估",
    "运营已停止，取消动态评估",
    "人物版本或公开来源已变化，取消动态评估",
    "暂缓动态评估",
})
_RULE_PREGATE_PREFIXES = (
    "当前处于动态夜间静默时段",
    "渠道每小时发送额度已占满",
    "渠道24 小时发送额度已占满",
    "账号每小时发送额度已占满",
    "账号24 小时发送额度已占满",
)
_RULE_DEDUP_EXACT = frozenset({
    "近期已有相同正文，跳过重复分享",
    "所选素材近期已有动态或待发稿，跳过重复分享",
})

EDITORIAL_GATE_GUIDANCE = (
    "现在先独立做发布前的意愿与选题判断，不要在这一步起草动态正文。"
    "看过视频、读过评论或当前可以发布，都不构成发动态的理由。"
    "如果没有真正想表达的新观点、具体细节、当下感受或新进展，就直接选 wait 保持沉默，"
    "或者对素材选 collect 积累、merge 合并进旧灵感、shelve 搁置不再主动推荐。"
    "确实有具体切入点时再选 draft：单个视频只要有独立新视角就可以，多个素材有关联也可以合并，"
    "零视频的日常观察、生活小事或独立随想同样可以留空 source_ids 选 draft。"
    "请参考 role_rhythm.style_patterns 和 opening_reuse：若近期已送达动态反复使用同类开场或复述加总结骨架，"
    "要主动换一种切入方式，不要套固定模板，也不要为凑数硬写。"
)

_APPROACH_LABELS = {
    "direct_detail": "直接从具体细节或现象切入，不必先汇报看了什么",
    "question": "以真正好奇的问题切入",
    "reflection": "从当下感受、联想或反差切入",
    "continuation": "接续已有公开经历的新进展或新发现",
    "daily_moment": "写眼前的生活片刻或随想，不强行挂靠观看记录",
}

_EDITORIAL_FOCUS = (
    "先想想此刻真想跟关注你的人说什么，有自己的发现、感受或新进展就分享，篇幅由你决定。"
    "近期题材、开场或篇章结构集中时，主动换个切入点或先积累想法，不要每次都先宣布看了什么再复述总结。"
    "小动作、夸张和联想可以自然写。视频片段时码仅表示起始位置，不是视频总时长，总时长未记录时不要臆造。"
    "素材用来支持这个想法，来源和署名资料由工坊保存。确实需要交代当事人或出处时再在正文提及。"
)
_EVERYDAY_TOPICS = "兴趣、创作、日常观察、角色小故事、心情或一句随想都能独立成稿，不必从视频或评论说起。"


def _source_author(src: dict[str, Any]) -> tuple[str, str]:
    """Return `(uid, name)` for the primary external/source author on a material item."""
    orig = src.get("original_comment") or {}
    original_author = src.get("original_author") or {}
    ref = src.get("reference") or {}
    participants = src.get("participants") or ()
    first_participant = next((item for item in participants if isinstance(item, dict)), {})
    for uid, name in (
        (original_author.get("uid"), original_author.get("name")),
        (orig.get("author_uid") or orig.get("platform_user_id"), orig.get("author_name") or orig.get("author")),
        (ref.get("author_uid"), ref.get("author_name")),
        (first_participant.get("uid"), first_participant.get("name")),
    ):
        if uid or name:
            return str(uid or "").strip(), str(name or "").strip()
    return "", ""


def editorial_materials(sources: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Supply facts for composition with separate attribution metadata.

    Durable source records remain intact for receipts, linking and invitations.
    The same projection is used by native and structured drafting providers.
    """
    materials, credits = [], []
    for source in sources:
        material = {key: value for key, value in source.items() if key not in {"participants", "original_author"}}
        _, name = _source_author(source)
        video = source.get("video")
        if video:
            name = str(video.get("owner") or name).strip()
            material["video"] = {key: value for key, value in video.items() if key not in {"owner", "owner_uid"}}
        if ref := source.get("reference"):
            material["reference"] = {key: value for key, value in ref.items() if key != "author_name"}
        if original := source.get("original_comment"):
            material["original_comment"] = {
                key: value for key, value in original.items() if key not in {"author", "author_name"}
            }
        if name:
            if source.get("type") in {"watched_video", "video_watch"} or source.get("event_kind") == "watched_video":
                role = "视频作者"
            elif source.get("type") == "published_reply" or source.get("event_kind") == "public_reply":
                role = "原评论作者"
            else:
                role = "原素材作者"
            credits.append({"source_id": source["id"], "role": role, "name": name})
        materials.append(material)
    return {"public_sources": materials, "source_credits": credits}


def dynamic_decision_messages(character, recent_posts, public_sources, *, current_time):
    """Build the structured compatibility prompt used by older operation providers."""
    payload = {
        "character": expressive_persona(operation_character(character)),
        "current_time": current_time,
        "recent_public_posts": [{"published_at": post.get("published_at")} for post in recent_posts],
        **editorial_materials(public_sources),
    }
    return [
        {
            "role": "system",
            "content": (
                f"{_EDITORIAL_FOCUS}{_EVERYDAY_TOPICS}"
                "public_incident是公开经历和原评论。published_reply 的 text 是带回执的回复，"
                "original_comment 是来评，reply_account_uid 对应回复账号。source_credits 保存出处署名。"
                "public_comment 是读到的评论，watched_video 是读到的视频内容。"
                "public_memory是角色故事摘录，runtime_event是运行记录，operator_note是号主确认的经历。"
                "有虚构标记的角色故事沿设定表达。"
                "几条素材在讲同一件事时可以一起聊。points 记录要点和对应的 source_ids。"
                "适合用多镜头展示的内容可以留给视频。暂时没想说的就选 wait。"
                "双轨发布：涉及具体视频、评论或事件时，将用到素材写入 source_ids 并附 link_source_ids（未填时系统自动补充最多 2 条可用链接）；"
                "纯个人随想、独立锐评或日常感悟无关特定视频时，source_ids 可留空 []。"
                "确实想请当事人来聊时，在 invitations 填这次的受邀人和缘由。"
                "分享选post，content写正文。暂缓wait、积累collect、合并merge、搁置shelve时content留空，想保留的来源填source_ids。"
                "reason说明决定，next_evaluation_seconds是下次评估间隔。"
            ),
        },
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False, sort_keys=True)},
    ]


class DynamicEditorialIntent(StrictModel):
    decision: Literal["draft", "wait", "collect", "merge", "shelve"] = Field(
        description=(
            "意愿与选题判断：draft 表示确实有具体新观点、细节或感受值得进入起草；"
            "wait 表示此刻保持沉默不发；collect 积累素材；merge 合并进旧灵感；shelve 搁置素材。"
        ),
    )
    reason: str = Field(min_length=1, max_length=500, description="真实表达动机或沉默/归档理由，不写空泛套话")
    source_ids: list[str] = Field(
        default_factory=list,
        max_length=12,
        description="本次选中的公开素材 ID；独立生活随想或 wait 可填 []；collect/merge/shelve 须非空",
    )
    angle: str = Field(
        default="",
        max_length=300,
        description="仅 decision=draft 时填写本次真正想讲的具体切入点、新观点或感受；非 draft 须填 ''",
    )
    opening_approach: Literal["", "direct_detail", "question", "reflection", "continuation", "daily_moment"] = Field(
        default="",
        description="仅 decision=draft 时可选：切入方式，用于避开近期重复的开场与篇章结构；非 draft 填 ''",
    )
    next_evaluation_seconds: int = Field(
        default=1800,
        ge=1,
        le=_MAX_SAFE_INTEGER,
        description="建议下次再评估的间隔秒数",
    )


DYNAMIC_EDITORIAL_TOOL = tool_function(
    "decide_dynamic_editorial",
    "发布前独立判断此刻是否真的值得发动态及选用什么切入点，不起草正文。"
    "可以直接沉默(wait)、积累(collect)、合并(merge)、搁置(shelve)，或确认具体切入点后进入起草(draft)。",
    DynamicEditorialIntent,
)


def editorial_intent_schema(sources: list[dict[str, Any]]) -> dict[str, Any]:
    """Structured JSON schema matching DynamicEditorialIntent for non-native providers."""
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["decision", "reason", "source_ids", "angle", "opening_approach", "next_evaluation_seconds"],
        "properties": {
            "decision": {"type": "string", "enum": ["draft", "wait", "collect", "merge", "shelve"]},
            "reason": {"type": "string", "minLength": 1, "maxLength": 500},
            "source_ids": {
                "type": "array",
                "maxItems": len(sources),
                "items": {"type": "string", **({"enum": [source["id"] for source in sources]} if sources else {})},
            },
            "angle": {"type": "string", "maxLength": 300},
            "opening_approach": {
                "type": "string",
                "enum": ["", "direct_detail", "question", "reflection", "continuation", "daily_moment"],
            },
            "next_evaluation_seconds": {"type": "integer", "minimum": 1, "maximum": _MAX_SAFE_INTEGER},
        },
    }


def validate_editorial_intent(
    raw: Any,
    sources: list[dict[str, Any]],
    *,
    default_interval: int = 1800,
) -> dict[str, Any]:
    """Strictly validate Stage 1 editorial intent against authorized candidate sources."""
    if not isinstance(raw, dict):
        raise ValueError("动态意愿判断格式无效")
    normalized_input = dict(raw)
    if normalized_input.get("next_evaluation_seconds") is None:
        normalized_input["next_evaluation_seconds"] = int(default_interval)
    try:
        intent = DynamicEditorialIntent.model_validate(normalized_input)
    except ValidationError as error:
        raise ValueError("动态意愿判断字段或动作无效") from error

    reason = intent.reason.strip()
    if not reason:
        raise ValueError("动态意愿判断理由无效")
    ids = list(intent.source_ids)
    if len(ids) != len(set(ids)):
        raise ValueError("动态意愿判断来源列表存在重复")
    allowed = {source["id"] for source in sources}
    if not set(ids) <= allowed:
        raise ValueError("动态意愿判断引用了未授权来源")

    angle = intent.angle.strip()
    if intent.decision == "draft":
        if not angle:
            raise ValueError("决定起草时须明确具体切入点或新观点")
    else:
        if angle or intent.opening_approach:
            raise ValueError("非起草决定不得附带起草切入点")
        if intent.decision in {"collect", "merge", "shelve"} and not ids:
            raise ValueError("请关联灵感的来源")

    return {
        "decision": intent.decision,
        "reason": reason,
        "source_ids": [] if intent.decision == "wait" else ids,
        "angle": angle,
        "opening_approach": intent.opening_approach,
        "next_evaluation_seconds": int(intent.next_evaluation_seconds),
    }


def editorial_brief_prompt(intent: dict[str, Any]) -> str:
    """Format the confirmed Stage 1 editorial plan for Stage 2 drafting."""
    lines = [
        "【已确认的表达意图（进入起草阶段）】",
        f"- 表达切入点：{intent['angle']}",
        f"- 选题理由：{intent['reason']}",
    ]
    if intent.get("source_ids"):
        lines.append(f"- 计划围绕的素材 ID：{', '.join(intent['source_ids'])}（实际引用时须逐条附回执）")
    else:
        lines.append("- 本次为独立生活/随想表达，无需强行挂靠视频或评论素材。")
    if approach := _APPROACH_LABELS.get(intent.get("opening_approach") or ""):
        lines.append(f"- 切入方式：{approach}")
    lines.append("请直接围绕这个切入点自然起草，不必汇报自己看了什么；若落笔时觉得站不住脚，仍可主动暂缓。")
    return "\n".join(lines)


def editorial_summary(intent: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(intent, dict) or "decision" not in intent:
        return None
    return {
        "decision": intent["decision"],
        "reason": intent.get("reason", ""),
        "source_ids": list(intent.get("source_ids") or ()),
        "angle": intent.get("angle", ""),
        "opening_approach": intent.get("opening_approach", ""),
    }


def editorial_intent_messages(
    character: dict[str, Any],
    recent_posts: list[dict[str, Any]],
    public_sources: list[dict[str, Any]],
    *,
    current_time: str,
    editorial_materials_fn: Any,
    role_rhythm: dict[str, Any] | None = None,
    related_posts: list[dict[str, Any]] = (),
    activity_summary: str = "",
    deferred_ideas: list[Any] | None = None,
    editorial_intent: str = "",
    invitees: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Build Stage 1 structured editorial screening messages sharing the public projection."""
    payload: dict[str, Any] = {
        "character": expressive_persona(operation_character(character)),
        "current_time": current_time,
        "recent_public_posts": [{"published_at": post.get("published_at")} for post in recent_posts],
        **editorial_materials_fn(public_sources),
    }
    if activity_summary:
        payload["activity_state"] = activity_summary
    if deferred_ideas:
        payload["deferred_ideas"] = deferred_ideas
    if role_rhythm is not None:
        payload["role_rhythm"] = role_rhythm
    if invitees:
        payload["invitation_options"] = invitees
    if related_posts is not None:
        payload["related_posts"] = related_posts
    if editorial_intent:
        payload["editorial_context_note"] = editorial_intent
    return [
        {
            "role": "system",
            "content": (
                EDITORIAL_GATE_GUIDANCE
                + "请仅输出符合决定契约的 JSON：decision、reason、source_ids、angle、opening_approach、next_evaluation_seconds。"
                + "不要写动态正文。若素材中的视频给出了片段起始位置，不要把它当成视频总时长。"
                + (f" 补充语境：{editorial_intent}" if editorial_intent else "")
            ),
        },
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False, sort_keys=True)},
    ]


def _uses_real_responses_transport(runtime: Any) -> bool:
    client = getattr(runtime, "operation_responses", None) or getattr(runtime, "responses_client", None)
    if client is not None:
        return isinstance(client, ResponsesClient)
    llm = getattr(runtime, "operation_llm", None)
    return bool(llm is not None and isinstance(llm, APIProvider) and not _uses_mock_transport(llm))


def load_editorial_checkpoint(store: Any, continuation_id: str | None) -> dict[str, Any] | None:
    """Read a persisted Stage 1 editorial decision step from operation_continuation_steps."""
    if not continuation_id or store is None:
        return None
    if not store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='operation_continuation_steps'"):
        return None
    row = store.one(
        "SELECT resume_value FROM operation_continuation_steps WHERE continuation_id=? "
        "AND phase='editorial_gate' AND resume_value IS NOT NULL ORDER BY id DESC LIMIT 1",
        (continuation_id,),
    )
    if not row:
        return None
    try:
        parsed = json.loads(row["resume_value"])
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) and "decision" in parsed else None


def save_editorial_checkpoint(coordinator: Any, continuation_id: str | None, editorial: dict[str, Any]) -> None:
    """Persist Stage 1 editorial decision as its own durable continuation step."""
    if coordinator is None or not continuation_id:
        return
    row = coordinator.get(continuation_id)
    if row is None:
        return
    coordinator._step(
        row,
        "editorial_gate",
        "completed",
        context=editorial_summary(editorial),
        resume_value=editorial,
    )


async def run_native_editorial_gate(
    runtime: Any,
    tree: Any,
    branch_id: str,
    tool_session: Any,
    *,
    public_sources: list[dict[str, Any]],
    draft_tool_def: dict[str, Any],
    maximum: int,
    default_interval: int,
    native_checkpoint: dict[str, Any] | None,
    editorial_checkpoint: dict[str, Any] | None,
    save_editorial: Any,
    guard: Any,
) -> dict[str, Any]:
    """Run Stage 1 native editorial screening before Stage 2 drafting.

    Returns a dict with:
      - `status`: `"stop"` (early wait/collect/merge/shelve), `"draft"` (proceed to Stage 2),
        or `"compat_direct"` (single-turn test stub bypassed Stage 1 directly with draft/skip/text).
      - `editorial`: validated Stage 1 intent dict (for `"stop"` / `"draft"`).
      - `payload`: final payload dict when `status == "stop"`.
      - `seed_round`: recorded first round when `status == "compat_direct"`.
    """
    if isinstance(editorial_checkpoint, dict) and "decision" in editorial_checkpoint:
        if editorial_checkpoint["decision"] != "draft":
            return {
                "status": "stop",
                "editorial": editorial_checkpoint,
                "payload": _native_stop_payload(editorial_checkpoint),
            }
        return {"status": "draft", "editorial": editorial_checkpoint}
    if isinstance(native_checkpoint, dict) and native_checkpoint.get("rounds"):
        return {"status": "draft", "editorial": None}

    if guard is not None:
        guard()
    real_wire = _uses_real_responses_transport(runtime)
    if real_wire and public_sources:
        stage_tools = [DYNAMIC_EDITORIAL_TOOL]
        tool_choice: Any = "required"
    elif real_wire:
        compat_search = operation_tool_definitions(format="responses", include=("search_web",))
        stage_tools = [DYNAMIC_EDITORIAL_TOOL, *compat_search, draft_tool_def]
        tool_choice = {"type": "function", "name": DYNAMIC_EDITORIAL_TOOL["name"]}
    else:
        stage_tools = [DYNAMIC_EDITORIAL_TOOL, draft_tool_def]
        tool_choice = "required" if public_sources else "auto"
    stage_budget = min(int(maximum), EDITORIAL_INTENT_MAX_TOKENS)
    turn, transport_used = await _call_single_turn(
        runtime,
        tree,
        branch_id,
        stage_tools,
        tool_choice=tool_choice,
        parallel_tool_calls=False,
        max_output_tokens=stage_budget,
        thinking=True,
        tool_session=tool_session,
        validate=guard,
    )
    raw_text = turn.text or ""
    raw_usage = (turn.raw or {}).get("usage") if isinstance(turn.raw, dict) else None
    calls = _normalize_calls(turn.calls)

    editorial_call = next((call for call in calls if call.name == DYNAMIC_EDITORIAL_TOOL["name"]), None)
    if editorial_call is not None:
        if len(calls) != 1:
            raise ValueError("动态意愿判断与其他动作同轮返回，已中止本轮")
        editorial = validate_editorial_intent(
            editorial_call.arguments, public_sources, default_interval=default_interval,
        )
        if save_editorial is not None:
            save_editorial(editorial)
        if editorial["decision"] != "draft":
            return {"status": "stop", "editorial": editorial, "payload": _native_stop_payload(editorial)}
        return {"status": "draft", "editorial": editorial}

    # Compatibility handoff for legacy single-turn stubs or plain-text responses:
    # reuse the already-fetched first turn inside Stage 2 without making a second request.
    recorded = {
        "text": raw_text,
        "usage": raw_usage,
        "transport": transport_used,
        "calls": [{"call_id": call.call_id, "name": call.name, "arguments": call.arguments} for call in calls],
        "results": {},
    }
    return {"status": "compat_direct", "editorial": None, "seed_round": recorded}


def _native_stop_payload(editorial: dict[str, Any]) -> dict[str, Any]:
    if editorial["decision"] == "wait":
        return {
            "action": "skip",
            "text": "",
            "skip_reason": "editorial_wait",
            "skip_explanation": editorial["reason"],
            "tool_calls": [],
            "terminal_arguments": None,
            "terminal_issue": "",
            "read_sources": [],
            "read_materials": [],
            "next_evaluation_seconds": editorial["next_evaluation_seconds"],
            "editorial_decision": editorial,
        }
    return {
        "action": editorial["decision"],
        "reason": editorial["reason"],
        "content": "",
        "source_ids": list(editorial["source_ids"]),
        "points": [],
        "link_source_ids": [],
        "mentions": [],
        "illustration": "none",
        "next_evaluation_seconds": editorial["next_evaluation_seconds"],
        "read_sources": [],
        "editorial_decision": editorial,
    }


async def evaluate_structured_dynamic(
    service: Any,
    *,
    char: dict[str, Any],
    generation_identity: dict[str, Any],
    evaluation_account: str,
    recent_posts: list[dict[str, Any]],
    related_posts: list[dict[str, Any]],
    public_sources: list[dict[str, Any]],
    sources: list[dict[str, Any]],
    current_time: str,
    topic: str = "",
    manual: bool = False,
    default_interval: int = 1800,
    guard: Any = None,
    evaluation_id: str,
    task_context: dict[str, Any],
    resume_binding: dict[str, Any] | None = None,
    editorial_intent: str = "",
    allow_web_fetch: bool = True,
    dynamic_decision_messages_fn: Any,
    dynamic_activity_summary_fn: Any,
    editorial_materials_fn: Any,
    unbound_source_review_fn: Any,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Run structured dynamic evaluation with separated Stage 1 editorial screening."""
    browsing = getattr(service.runtime, "browsing", None)
    tz_name = str(
        (browsing.policy().get("business_timezone") if browsing and callable(getattr(browsing, "policy", None)) else None)
        or "Asia/Taipei"
    )
    activity_summary = dynamic_activity_summary_fn(service, char["id"], evaluation_account, tz_name)
    deferred_ideas = task_context.get("reconsideration", {}).get("ideas")
    role_rhythm = editorial_context(service)
    invitees = invitation_options(service, public_sources, evaluation_account, char)

    draft_messages = dynamic_decision_messages_fn(char, recent_posts, [], current_time=current_time)
    draft_messages = identity_messages(draft_messages, generation_identity)
    payload = json.loads(draft_messages[1]["content"])
    if activity_summary:
        payload["activity_state"] = activity_summary
    if deferred_ideas:
        payload["deferred_ideas"] = deferred_ideas
    payload.update(editorial_materials_fn(public_sources))
    payload["role_rhythm"] = role_rhythm
    if invitees:
        payload["invitation_options"] = invitees
    payload["related_posts"] = related_posts
    if editorial_intent:
        payload["editorial_context_note"] = editorial_intent
    draft_messages[1]["content"] = json.dumps(payload, ensure_ascii=False, sort_keys=True)

    run_editorial_gate = not manual and not topic
    intent_messages = identity_messages(
        editorial_intent_messages(
            char,
            recent_posts,
            public_sources,
            current_time=current_time,
            editorial_materials_fn=editorial_materials_fn,
            role_rhythm=role_rhythm,
            related_posts=related_posts,
            activity_summary=activity_summary,
            deferred_ideas=deferred_ideas,
            editorial_intent=editorial_intent,
            invitees=invitees,
        ),
        generation_identity,
    )

    maximum = service.settings.data["omni"].get("operations_max_tokens", 8192)
    binding = resume_binding or {
        "task": "generation",
        "character": {"id": char["id"], "version": char["version"]},
        "source_sha256": content_hash(public_sources),
        "self_identity": generation_identity,
        "evaluation_id": evaluation_id,
        "context": task_context,
        "packet": draft_messages,
        "topic": topic,
        "manual": manual,
    }
    coordinator = coordinator_for(service.runtime, service.runtime.store, service.runtime.operations)

    async def invoke_model(packet, schema):
        return await budgeted_json(service.runtime.operation_llm, packet, schema, max_tokens=maximum)

    async def invoke(packet, *, web_fetch=None):
        row = coordinator.find("generation.dynamics", evaluation_id)
        editorial_plan = load_editorial_checkpoint(service.store, row["id"]) if row else None

        if run_editorial_gate and not isinstance(editorial_plan, dict):
            if guard is not None:
                guard()
            raw_intent = await budgeted_json(
                service.runtime.operation_llm,
                intent_messages,
                editorial_intent_schema(public_sources),
                max_tokens=min(int(maximum), EDITORIAL_INTENT_MAX_TOKENS),
            )
            if isinstance(raw_intent, dict) and "action" in raw_intent and "decision" not in raw_intent:
                return raw_intent
            editorial_plan = validate_editorial_intent(
                raw_intent, public_sources, default_interval=default_interval,
            )
            if row:
                save_editorial_checkpoint(coordinator, row["id"], editorial_plan)
            if editorial_plan["decision"] != "draft":
                return {
                    "action": editorial_plan["decision"],
                    "reason": editorial_plan["reason"],
                    "content": "",
                    "source_ids": list(editorial_plan["source_ids"]),
                    "points": [],
                    "next_evaluation_seconds": editorial_plan["next_evaluation_seconds"],
                    "editorial_decision": editorial_plan,
                }

        stage2_packet = packet
        if isinstance(editorial_plan, dict) and editorial_plan.get("decision") == "draft":
            stage2_packet = [dict(msg) for msg in packet]
            user_payload = json.loads(stage2_packet[1]["content"])
            user_payload["editorial_brief"] = editorial_summary(editorial_plan)
            stage2_packet[1]["content"] = json.dumps(user_payload, ensure_ascii=False, sort_keys=True)
            stage2_packet[0]["content"] = (
                stage2_packet[0]["content"] + "\n" + editorial_brief_prompt(editorial_plan)
            )

        schema = service.decision_schema(public_sources)
        raw_draft = (
            await web_fetch.complete(stage2_packet, schema, invoke_model)
            if web_fetch is not None
            else await invoke_model(stage2_packet, schema)
        )
        if isinstance(editorial_plan, dict) and isinstance(raw_draft, dict):
            raw_draft = dict(raw_draft)
            raw_draft["editorial_decision"] = editorial_plan
            if raw_draft.get("action") == "post":
                draft_reason = str(raw_draft.get("reason") or "").strip()
                if not draft_reason or draft_reason in _GENERIC_POST_REASONS:
                    raw_draft["reason"] = editorial_plan["reason"]
        return raw_draft

    def validate(value):
        editorial_plan = value.get("editorial_decision") if isinstance(value, dict) else None
        cleaned = {k: v for k, v in value.items() if k != "editorial_decision"} if isinstance(value, dict) else value
        parsed = service._parse(cleaned, public_sources)
        if isinstance(editorial_plan, dict):
            parsed["editorial_decision"] = editorial_plan
        return parsed

    def diagnose(value):
        if value["action"] == "post" and (
            review := unbound_source_review_fn(value["content"], public_sources, value["source_ids"])
        ):
            return review
        return (
            "正文包含大量重复内容，保留原文待审"
            if value["action"] == "post" and operation_output_diagnostics(value["content"])["needs_review"]
            else None
        )

    return await generate_with_recovery(
        service.runtime,
        channel="generation.dynamics",
        identity=evaluation_id,
        binding=binding,
        character=char,
        messages=binding["packet"],
        generate=invoke,
        validate=validate,
        max_tokens=maximum,
        guard=guard,
        diagnose=diagnose,
        context_data={"public_sources": sources},
        reuse_completed=True,
        allow_web_fetch=allow_web_fetch,
    )


def classify_wait_kind(decision: dict[str, Any], continuation: dict[str, Any] | None) -> str | None:
    """Distinguish editorial willingness wait/disposition from rule gates, dedup, and checkpoints."""
    action = str(decision.get("action") or "")
    if action in {"collect", "merge", "shelve"}:
        return "editorial"
    state = str((continuation or {}).get("state") or "")
    if continuation is not None and state in {"checkpoint", "waiting", "abandoned"} and action in {"wait", "error"}:
        return "checkpoint"
    if action != "wait":
        return None
    reason = str(decision.get("reason") or "").strip()
    if reason in _RULE_DEDUP_EXACT:
        return "rule_dedup"
    if continuation is None and (reason in _RULE_PREGATE_EXACT or reason.startswith(_RULE_PREGATE_PREFIXES)):
        return "rule_gate"
    if continuation is not None:
        return "editorial"
    return "unknown"


def extract_editorial_intent(store: Any, continuation_id: str | None) -> dict[str, Any] | None:
    """Read persisted Stage 1 editorial decision metadata from a continuation row, if any."""
    if not continuation_id or store is None:
        return None
    if saved := load_editorial_checkpoint(store, continuation_id):
        return editorial_summary(saved)
    if not store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='operation_continuations'"):
        return None
    row = store.one("SELECT current_output FROM operation_continuations WHERE id=?", (continuation_id,))
    if not row or not row.get("current_output"):
        return None
    try:
        parsed = json.loads(row["current_output"]) if isinstance(row["current_output"], str) else row["current_output"]
    except (TypeError, ValueError):
        return None
    if isinstance(parsed, dict) and isinstance(parsed.get("editorial_decision"), dict):
        return editorial_summary(parsed["editorial_decision"])
    return None
