"""Native ContextTree + multi-turn Responses tool runner for video browsing & comment floors."""

from __future__ import annotations

import json
import re
import time
from typing import Any
from uuid import uuid4

from ...core.identity import captured_identity, owner_address_label, owner_uids
from ...core.meter import GenerationMeter
from ...core.models import content_hash, tool_function
from ...core.store import dump
from ...core.text import assess_avalon_risk, operation_output_diagnostics
from ...persona.context.branch_helpers import sanitize_relationship
from ...persona.context.temporal import (
    build_activity_recency_hint,
    build_volatile_tail,
    format_volatile_clock,
)
from ...persona.control_specs import always_on_activity_enabled
from ...persona.memory.activity_state import AlwaysOnActivityService
from ...persona.runtime.bootstrap import schedule_runtime_post_turn
from .comment_evidence import (
    material_evidence_segments,
    require_comment_evidence,
    viewing_issue,
)
from .comment_topics import TOPIC_INSTRUCTION
from .control import canonical_intent
from .generation import generate_with_recovery, hold_comment_body
from .l2_bridge import (
    ContextNode,
    append_branch_turn,
    build_base_node,
    create_context_tree,
    fork_comment_floor_branch,
    fork_top_level_comment_branch,
    render_openai_messages,
)
from .models import (
    COMMENT_REPLY_OBJECTIVE,
    CommentReplySubmission,
    ResponseDecision,
    VideoCommentSubmission,
    comment_reply_tool,
)
from .response_actors import project_comment_context
from .session import OperationTurnResult, run_tool_session
from .tools import ALL_OPERATION_TOOL_NAMES, OperationToolSession, detect_internal_protocol_leak

_THIRD_PARTY_UP_REF_RE = re.compile(r"(?i)(?:up主|up 主|作者|博主|主播|\bup\b)")
_THIRD_PARTY_UP_LEADING_RE = re.compile(r"^\s*(?:up主|up 主|作者|博主|主播|\bup\b)(?:\s|[，,：:！!？?呢啊吧呀的]|$)", re.IGNORECASE)
_THIRD_PARTY_COMPLAINT_CUES: tuple[str, ...] = (
    "怎么",
    "为啥",
    "为什么",
    "还不",
    "不更",
    "催更",
    "拖更",
    "鸽",
    "糊弄",
    "敷衍",
    "骗",
    "标题党",
    "恰饭",
    "水视频",
    "什么时候更",
    "多久更",
    "求更",
    "快更",
    "取关",
    "拉黑",
    "吐槽",
    "骂",
    "吐了",
    "太差",
    "恶心",
)


def _third_party_skip_reason(
    context: dict[str, Any],
    bound: dict[str, Any],
    character: dict[str, Any],
    comment_reply: bool,
) -> tuple[str, str] | None:
    """Skip clear third-party dialogue or complaints aimed at another UP before calling LLM."""
    if not comment_reply:
        return None
    addressing = (bound.get("thread") or {}).get("addressing") or {}
    actor_identity = bound.get("actor_identity") or {}
    if actor_identity.get("is_owner") or addressing.get("owner_summon"):
        return None
    if addressing.get("is_explicitly_mentioned") or addressing.get("is_reply_to_self"):
        return None
    if addressing.get("conversation_nature") == "third_party_dialogue":
        return ("no_interest", "该评论属于第三方对话且未提及当前账号，结构性跳过")
    video_author = (bound.get("actor_roles") or {}).get("video_author") or {}
    if video_author and not video_author.get("is_self"):
        source = context.get("source") or {}
        target = context.get("target") or {}
        source_text = str(source.get("text") or target.get("source_text") or "").strip()
        char_name = str(character.get("name") or "").strip()
        if not source_text or (char_name and char_name in source_text):
            return None
        va_name = str(video_author.get("name") or "").strip()
        mentions_up = bool(_THIRD_PARTY_UP_REF_RE.search(source_text)) or (
            len(va_name) >= 2 and va_name in source_text
        )
        if mentions_up and (
            _THIRD_PARTY_UP_LEADING_RE.search(source_text)
            or any(cue in source_text for cue in _THIRD_PARTY_COMPLAINT_CUES)
            or (len(va_name) >= 2 and va_name in source_text and ("？" in source_text or "?" in source_text))
        ):
            return ("no_interest", "该评论在吐槽或催促第三方 UP 主且未指向本账号，结构性跳过")
    return None


def _recent_account_context(engine: Any, account_id: str, bvid: str) -> tuple[list[str], int]:
    """Return recent 10 drafts/comments for cliché dedup and same-BV recent count."""
    if not account_id:
        return [], 0
    active_statuses = "('pending_review','approved','publishing','publish_uncertain','published')"
    recent_rows = engine.browsing.store.all(
        f"SELECT text FROM browsing_intents "
        f"WHERE account_id=? AND status IN {active_statuses} AND COALESCE(text, '') != '' "
        "ORDER BY COALESCE(updated_at, created_at, 0) DESC LIMIT 10",
        (account_id,),
    )
    recent_texts = [str(item.get("text") or "") for item in recent_rows if item.get("text")]
    same_bv_count = 0
    if bvid:
        bv_rows = engine.browsing.store.all(
            f"SELECT target FROM browsing_intents WHERE account_id=? AND status IN {active_statuses} AND target LIKE ?",
            (account_id, f"%{bvid}%"),
        )
        for item in bv_rows:
            raw_target = item.get("target")
            if not isinstance(raw_target, str):
                continue
            try:
                parsed = json.loads(raw_target)
            except Exception:
                continue
            if str(parsed.get("bvid") or "") == bvid:
                same_bv_count += 1
    return recent_texts, same_bv_count


def _handoff_eligibility(engine: Any, row: dict[str, Any], thread: dict[str, Any], comment_reply: bool) -> dict[str, Any]:
    if not comment_reply:
        return {"eligible": False, "blocked_reason": "not_comment_reply", "message": "非评论回复场景，不可转入私信。"}
    if not (row.get("config") or {}).get("comment_handoff_enabled"):
        return {"eligible": False, "blocked_reason": "handoff_disabled", "message": "当前运营策略未启用评论转私信。"}
    policy = engine.browsing.messages.policy()
    if not (policy.get("enabled") and policy.get("allow_comment_handoff")):
        return {"eligible": False, "blocked_reason": "dm_handoff_disabled", "message": "私信模块未启用评论转入。"}
    source = thread.get("source") or {}
    recipient = (thread.get("target") or {}).get("recipient") or source.get("author_uid")
    confirmed_invitation = engine._channel("confirmed_invitation")
    invitation = confirmed_invitation(thread, row.get("account_id"), recipient)
    if invitation is None:
        return {
            "eligible": False,
            "blocked_reason": "no_confirmed_invitation",
            "message": "原评论没有面向本账号的明确私信邀请，无法转入私信。",
        }
    return {
        "eligible": True,
        "recipient_uid": str(recipient or ""),
        "source_comment_id": str(source.get("comment_id") or ""),
        "source_quote": str(invitation.get("quote") or ""),
        "contact_trigger": str(invitation.get("kind") or "explicit_request"),
    }


def _build_browsing_tree(
    engine: Any,
    row: dict[str, Any],
    *,
    character: dict[str, Any],
    bound: dict[str, Any],
    material: dict[str, Any] | None,
    context: dict[str, Any],
    kind: str,
    recent: list[dict[str, Any]],
    comment_materials: list[dict[str, Any]],
    allow_public: bool,
    allow_comment_like: bool,
    dynamic_source: dict[str, Any] | None,
    video_actions: bool,
) -> tuple[Any, str]:
    self_actor = dict(bound.get("self_actor") or {})
    own_uid = str(self_actor.get("account_uid") or "")
    target = context.get("target") or {}
    comment_reply = kind == "reply_public" and not dynamic_source
    base_video = None if comment_reply else material
    extra_base_blocks: list[str] = []
    if bound.get("own_public_experiences"):
        exp_lines = [
            f"- {item.get('text') or ''}"
            for item in bound["own_public_experiences"]
            if str(item.get("text") or "").strip()
        ]
        if exp_lines:
            extra_base_blocks.append("过往公开互动经历：\n" + "\n".join(exp_lines))

    browsing = getattr(engine, "browsing", None)
    store = getattr(browsing, "store", None)
    runtime = getattr(browsing, "runtime", None)
    tz_name = str(
        (browsing.policy().get("business_timezone") if browsing and callable(getattr(browsing, "policy", None)) else None)
        or "Asia/Taipei"
    )
    activity_summary = ""
    if always_on_activity_enabled(store) and store is not None:
        activity_svc = getattr(runtime, "activity_state", None) or AlwaysOnActivityService(store)
        activity_summary = activity_svc.prompt_summary(
            character["id"],
            scope="public",
            account_id=str(row.get("account_id") or ""),
            tz_name=tz_name,
        )
    local_clock = format_volatile_clock(tz_name=tz_name)
    activity_recency = build_activity_recency_hint(
        store,
        account_id=str(row.get("account_id") or ""),
        character_id=str(character.get("id") or ""),
        tz_name=tz_name,
    )
    unavailable_materials = any(
        isinstance(item, dict) and item.get("status") == "unavailable"
        for item in (comment_materials or ())
    )

    base = build_base_node(
        character,
        channel="video_browsing",
        self_actor=self_actor,
        operating_account=self_actor,
        actor_identity=bound.get("actor_identity"),
        memories=bound.get("unified_public_memories") or (),
        memory_scope="public",
        activity_state=activity_summary,
        memories_in_user=True,
        video_material=base_video,
        extra_base_blocks=tuple(extra_base_blocks),
    )
    tree = create_context_tree(base)

    if dynamic_source:
        dyn_text = str(dynamic_source.get("text") or "").strip()
        forwarded_card = (
            dynamic_source.get("orig")
            or dynamic_source.get("origin")
            or dynamic_source.get("forwarded_card")
            or dynamic_source.get("card")
        )
        missing_forwarded_body = isinstance(forwarded_card, dict) and not str(
            forwarded_card.get("text")
            or forwarded_card.get("content")
            or forwarded_card.get("body")
            or forwarded_card.get("desc")
            or ""
        ).strip()
        dynamic_unreadable = bool(
            dynamic_source.get("media_unreadable")
            or not dyn_text
            or missing_forwarded_body
        )
        lines = [
            f"当前动态（dynamic_id {dynamic_source.get('dynamic_id')}）：{dyn_text or '[转发卡片/无正文]'}",
            "请判断这条动态是否值得搭话。你可以调用 search_web / recall_history / save_memory，"
            "如果想回应，依据实际读到的动态内容表达；"
            "如果觉得不合适发言，请调用 skip_reply。",
        ]
        branch = tree.add_node(
            ContextNode(
                node_id=f"branch:dynamic_reply:{uuid4().hex[:12]}",
                kind="branch",
                parent_id=base.node_id,
                scope=f"dynamic:{dynamic_source.get('dynamic_id') or ''}",
                channel="dynamic_reply",
                title="动态互动分支",
            )
        )
        branch = append_branch_turn(tree, branch.node_id, {"role": "user", "content": "\n\n".join(lines)})
        if tail := build_volatile_tail(
            unreadable_media=dynamic_unreadable,
            local_clock=local_clock,
            activity_recency=activity_recency,
            include_rule_anchor=True,
        ):
            branch = append_branch_turn(tree, branch.node_id, {"role": "user", "content": tail})
        return tree, branch.node_id

    if comment_reply:
        # Native turns carry excerpts in the floor itself. The structured packet
        # moves them into a separate evidence block, so keep the native context.
        addressing = (bound.get("thread") or {}).get("addressing") or {}
        context = project_comment_context(bound | {"thread": context | {"addressing": addressing}}, native=True)["thread"]
        source = context.get("source") or {}
        root_id = str(target.get("root") or source.get("thread_id") or source.get("comment_id") or "")
        resource = engine._channel("resource_key")(target) or ""
        confirmed_ids = engine._channel("confirmed_bot_comment_ids")(
            engine.browsing.store, str(row.get("account_id") or ""), str(row["character_id"]), resource, root_id
        )
        uploader_uid = context.get("resource_author_uid") or (bound.get("video_source") or {}).get("owner_uid")
        owner_uid = str((character.get("bilibili_owner") or {}).get("uid") or "") or None
        extra_ctx: dict[str, Any] = {}
        if context.get("work_images"):
            extra_ctx["work_images"] = context["work_images"]
        if bound.get("article_context"):
            extra_ctx["article_context"] = bound["article_context"]
        if bound.get("dynamic_context"):
            extra_ctx["dynamic_context"] = bound["dynamic_context"]
        if context.get("video_context"):
            extra_ctx["video_context"] = context["video_context"]
        if context.get("interaction"):
            extra_ctx["interaction"] = context["interaction"]
        if discrete_rel := sanitize_relationship(context.get("confirmed_relationship"), include_profile=False):
            extra_ctx["relationship"] = discrete_rel
        if comment_materials:
            extra_ctx["comment_attachments"] = engine._channel("model_comment_materials")(comment_materials)
        if context.get("grouped_comments"):
            extra_ctx["grouped_comments"] = [
                {"comment_id": g.get("comment_id"), "text": g.get("text") or g.get("content") or ""}
                for g in context["grouped_comments"]
            ]
        if bound.get("actor_roles"):
            extra_ctx["actor_roles"] = bound["actor_roles"]
        objective = (
            COMMENT_REPLY_OBJECTIVE
            if allow_public
            else "当前只允许观察或跳过（不可公开发言），决定不回复请调用 skip_reply。"
        )
        if context.get("exchange"):
            extra_ctx["exchange"] = context["exchange"]
        if material:
            objective += " 如评论涉及视频具体细节但片段没写清，可调用 read_video_segment 核查。"
        if allow_comment_like:
            objective += "（当前评论也可由程序按互动策略决定点赞，如不发言请调用 skip_reply。）"
        timeline = list(context.get("timeline") or context.get("items") or ())
        addressing = context.get("addressing") or None
        video_author = (bound.get("actor_roles") or {}).get("video_author") or None
        branch = fork_comment_floor_branch(
            tree,
            root_id=root_id,
            timeline=timeline,
            reply_target=source,
            self_uid=own_uid or None,
            confirmed_bot_comment_ids=confirmed_ids,
            uploader_uid=str(uploader_uid or "") or None,
            owner_uid=owner_uid,
            owner_uids=owner_uids(character),
            owner_address=owner_address_label(character),
            speaker_identities=bound.get("speaker_identities"),
            objective=objective,
            extra_context=extra_ctx or None,
            addressing=addressing,
            video_author=video_author,
            local_clock=local_clock,
            activity_recency=activity_recency,
            unreadable_media=unavailable_materials,
            include_rule_anchor=True,
        )
        return tree, branch.node_id

    # Video top_level (or video_actions) branch
    objectives = []
    if allow_public:
        objectives.append(
            "根据已读内容决定是否想发主评。涉及作品事实时以字幕和画面为据。"
        )
        objectives.append("发主评请用 submit_video_comment。" + TOPIC_INSTRUCTION)
        if share_target := bound.get("public_share_target"):
            objectives.append(
                "若此片有具体趣味值得让号主看到，可以自主决定是否真实提及这位公开账号："
                + dump(share_target) + "。" + engine._channel("mention_instruction")
            )
        if history := bound.get("topic_history"):
            objectives.append("本视频的主评记录（最近的在前）：" + dump(history))
    else:
        objectives.append("本次仅观看与评估，不可发表公开留言；处理完互动偏好后请调用 skip_reply。")
    if video_actions:
        objectives.append("如果想表达喜欢或不喜欢这个视频（点赞／收藏态度），可调用 like_video。")
        objectives.append("如果只想先看评论区再聊，可调用 skip_reply(reason='read_comments', ...)。")
        objectives.append("如果看完但不打算留言，可调用 skip_reply(reason='finish', ...)。")
    elif allow_public:
        objectives.append("如果不需要发主评，请调用 skip_reply。")
    if base.degraded:
        objectives.append("注意：完整字幕较长，上方仅显示分P目录；需要细看某一段请调用 read_video_segment。")
    branch = fork_top_level_comment_branch(
        tree,
        objective="\n".join(objectives),
        local_clock=local_clock,
        activity_recency=activity_recency,
        include_rule_anchor=True,
    )
    return tree, branch.node_id


async def run_native_browsing_response(
    engine: Any,
    row: dict[str, Any],
    material: dict[str, Any] | None,
    context: dict[str, Any],
    allowed: set[str] | frozenset[str],
    kind: str,
    metrics: dict[str, Any] | None,
    *,
    data: dict[str, Any],
    bound: dict[str, Any],
    recent: list[dict[str, Any]],
    comment_materials: list[dict[str, Any]],
    allow_public: bool,
    allow_comment_like: bool,
    dynamic_source: dict[str, Any] | None,
    video_actions: bool,
    source_links: tuple[str, ...],
) -> ResponseDecision:
    """Execute native ContextTree + Responses tool loop and bind deterministic provenance."""
    character = engine.browsing.store.character(row["character_id"], row["character_version"])
    memory_audit = bound.pop("_memory_audit", None)
    comment_reply = kind == "reply_public" and not dynamic_source
    target = context.get("target") or {}
    source = context.get("source") or {}
    root_id = str(target.get("root") or source.get("comment_id") or "")
    resource = str(
        engine._channel("resource_key")(target)
        or ((material or {}).get("metadata") or {}).get("bvid")
        or ""
    )

    bvid = str(target.get("bvid") or "").strip()
    if skip := _third_party_skip_reason(context, bound, character, comment_reply):
        reason_code, explanation = skip
        decision = ResponseDecision(
            action="skip",
            reason=reason_code,
            explanation=explanation,
            text="",
            evidence_ids=[],
            video_preference=None,
            preference_reason="",
        )
        decision._memory_audit = memory_audit
        decision._generation_identity = None
        decision._generation_id = None
        decision._comment_materials = comment_materials
        decision._turn_result = None
        return decision

    _, same_bv_recent_count = _recent_account_context(
        engine, str(row.get("account_id") or ""), bvid
    )

    tree, branch_id = _build_browsing_tree(
        engine,
        row,
        character=character,
        bound=bound,
        material=material,
        context=context,
        kind=kind,
        recent=recent,
        comment_materials=comment_materials,
        allow_public=allow_public,
        allow_comment_like=allow_comment_like,
        dynamic_source=dynamic_source,
        video_actions=video_actions,
    )

    def allow_web_url_str(raw_url: str, tgt: dict[str, Any]) -> bool:
        bvid = str(tgt.get("bvid") or "").casefold()
        if not bvid or "bilibili.com" not in raw_url.casefold():
            return True
        return bvid not in raw_url.casefold()

    async def inspect_frames_cb(request: dict[str, Any]) -> dict[str, Any]:
        if not material or not engine.browsing.evidence.has_visual_provider():
            return {"ok": False, "reason": "visual_unavailable", "message": "视觉服务当前不可用。"}
        # Look up matching segments around requested time window so existing evidence collector can sample real frames.
        s0 = float(request.get("start_seconds") or 0.0)
        s1 = float(request.get("end_seconds") or s0)
        req_part = request.get("part")
        pages = {
            str(p.get("cid")): p.get("page") or idx
            for idx, p in enumerate((material.get("metadata") or {}).get("parts") or (), 1)
        }
        matched_ids: list[str] = []
        for part in material.get("parts") or ():
            if part.get("visual"):
                continue
            cid = str(part.get("cid") or "")
            if req_part is not None and int(pages.get(cid, 1)) != int(req_part):
                continue
            for seg in part.get("segments") or ():
                if float(seg.get("end") or 0.0) >= s0 and float(seg.get("start") or 0.0) <= s1:
                    matched_ids.append(str(seg["id"]))
        if not matched_ids and comment_reply:
            return {"ok": False, "reason": "no_matching_segment", "message": "该分 P 和时段没有可核查的片段。"}
        if not matched_ids:
            all_segs = engine.browsing._segments(material)
            if all_segs:
                matched_ids = [all_segs[0]["id"]]
        if hasattr(engine.browsing.evidence, "sample_frames"):
            sampled = await engine.browsing.evidence.sample_frames(
                material, matched_ids, row=row, question=request.get("reason") or ""
            )
            return {"ok": True, "segments": sampled, "observations": "\n".join(s.get("text", "") for s in sampled)}
        return {"ok": False, "reason": "visual_deferred", "message": "本次上下文仅提供现有字幕，可直接结合字幕回应或跳过。"}

    handoff_elig = _handoff_eligibility(engine, row, context, comment_reply)
    follow_enabled = bool((row.get("config") or {}).get("follow_draft_enabled", False))
    omitted_tools: set[str] = set()
    scope = (str(row.get("account_id") or ""), character["id"], character["version"])
    if not engine.browsing.runtime.daily_memory.preference(scope)["enabled"]:
        omitted_tools.update(("recall_history", "save_memory"))
    if comment_reply and not material:
        omitted_tools.update(("read_video_segment", "inspect_video_frames"))
    elif comment_reply and (
        not callable(getattr(engine.browsing.evidence, "sample_frames", None))
        or not engine.browsing.evidence.has_visual_provider() or material.get("visual_source_ids")
    ):
        omitted_tools.add("inspect_video_frames")
    if not handoff_elig.get("eligible"):
        omitted_tools.add("queue_dm_handoff")
    if not video_actions:
        omitted_tools.add("like_video")
    if not follow_enabled:
        omitted_tools.add("propose_follow")
    exposed_tools = tuple(name for name in ALL_OPERATION_TOOL_NAMES if name not in omitted_tools)
    tool_session = OperationToolSession(
        channel="video_browsing",
        character=character,
        account_id=str(row.get("account_id") or ""),
        store=engine.browsing.store,
        unified_memory=getattr(engine.browsing.runtime, "unified_memory", None),
        settings=engine.browsing.settings,
        material=material,
        self_uid=str((bound.get("self_actor") or {}).get("account_uid") or "") or None,
        resource=resource or None,
        root_id=root_id or None,
        video_engagement_enabled=bool(video_actions),
        visual_allowed=bool(material and engine.browsing.evidence.has_visual_provider() and not (material or {}).get("visual_source_ids")),
        web_search_allowed=True,
        handoff_eligibility=handoff_elig,
        account_stats=getattr(engine.browsing.runtime, "account_stats", None),
        embodiment_service=getattr(engine.browsing.runtime, "embodiment", None),
        browsing=engine.browsing,
        policy=dict(row.get("config") or {}),
        web_url_allowed=lambda url: allow_web_url_str(str(url), target),
        inspect_frames_fn=inspect_frames_cb,
    )

    profile_uid = source.get("author_uid")
    relations = engine.browsing.runtime.relationships
    profile_revision = relations.profile_revision(row["account_id"], row["character_id"], "bilibili", profile_uid)

    def guard():
        engine.browsing._check_round(row)
        engine.browsing.runtime.validate_memory_delivery(memory_audit)
        if profile_revision != relations.profile_revision(row["account_id"], row["character_id"], "bilibili", profile_uid):
            raise ValueError("等待模型期间用户档案已更新")
        src_id = data.get("source_identity")
        if src_id and engine.browsing.publication.has_manual_draft(row, src_id["resource"], src_id["comment_id"]):
            raise ValueError("等待模型期间同源评论已有候选，合并处理")

    output_tokens = max(1024, int((row.get("config") or {}).get("decision_max_tokens") or 1024))

    async def invoke_native(packet_or_unused, *, web_fetch=None):
        wait = time.monotonic()
        async with engine.browsing.runtime.offline_generation():
            if metrics is not None:
                metrics["lock_wait_seconds"] = metrics.get("lock_wait_seconds", 0.0) + (time.monotonic() - wait)
            engine.browsing.check_step(row)
            guard()
            with GenerationMeter(engine.browsing.repo, row["id"]):
                res = await run_tool_session(
                    engine.browsing.runtime,
                    tree,
                    branch_id,
                    tool_session,
                    tool_names=exposed_tools,
                    spoken_kind="top_level" if kind == "top_level" else "reply_public",
                    terminal_tool=tool_function(
                        "submit_video_comment", "提交正文及与此前主评的关系和原片依据。", VideoCommentSubmission,
                    ) if kind == "top_level" and allow_public else comment_reply_tool() if comment_reply and allow_public else None,
                    require_tool=lambda: bool(data.get("topic_history")),
                    max_output_tokens=output_tokens,
                    guard=guard,
                )
                if res.terminal_issue:
                    raise ValueError(res.terminal_issue)
                submission = (VideoCommentSubmission.model_validate(res.terminal_arguments)
                              if kind == "top_level" and res.terminal_arguments is not None else None)
                reply = (CommentReplySubmission.model_validate(res.terminal_arguments)
                         if comment_reply and res.terminal_arguments is not None else None)
                selected = submission or reply
                return {
                    "topic": submission.topic.model_dump() if submission else None,
                    "interaction": reply.interaction.model_dump() if reply else None,
                    "mentions": [item.model_dump() for item in selected.mentions]
                    if selected and "mentions" in selected.model_fields_set else None,
                    "action": res.action,
                    "text": res.text,
                    "skip_reason": res.skip_reason,
                    "skip_explanation": res.skip_explanation,
                    "handoff": res.handoff,
                    "video_engagement": res.video_engagement,
                    "provenance": res.provenance,
                    "read_segments": [*tool_session.read_segments, *tool_session.inspected_frames] if comment_reply else [],
                    "tool_calls": res.tool_calls,
                    "usage": res.usage,
                    "elapsed_ms": res.elapsed_ms,
                    "transport": res.transport,
                }

    rendered = render_openai_messages(tree, branch_id)
    binding = {
        "task": "generation",
        "account_id": row["account_id"],
        "character": {"id": row["character_id"], "version": row["character_version"]},
        "schema": "ResponseDecision",
        "protocol": "native-multiturn-tools-v2",
        "self_identity": captured_identity(rendered),
        "source_sha256": content_hash({"kind": kind, "resource": resource, "root_id": root_id, "source": source}),
        "model": engine.browsing.model_signature(),
    }
    if profile_revision is not None:
        binding["profile_revision"] = profile_revision
    if kind == "top_level":
        binding["topic_context"] = content_hash((data.get("topic_history"), data.get("evidence"), data.get("public_share_target")))
    if comment_reply:
        binding["video_context"] = content_hash(context.get("video_context"))
    if memory_audit:
        binding["memory_audit"] = memory_audit
    identity = content_hash(binding)

    def validate_result(payload: dict[str, Any]) -> dict[str, Any]:
        turn = OperationTurnResult(
            action=str(payload.get("action") or "speak"),
            text=str(payload.get("text") or ""),
            skip_reason=str(payload.get("skip_reason") or ""),
            skip_explanation=str(payload.get("skip_explanation") or ""),
            handoff=payload.get("handoff"),
            video_engagement=payload.get("video_engagement"),
            provenance=list(payload.get("provenance") or ()),
            tool_calls=list(payload.get("tool_calls") or ()),
            usage=dict(payload.get("usage") or {}),
            elapsed_ms=float(payload.get("elapsed_ms") or 0.0),
            transport=str(payload.get("transport") or "responses"),
        )
        if turn.action == "speak" and not allow_public:
            raise ValueError("本次未开放公开留言，可调用 skip_reply")
        read_segments = payload.get("read_segments") or []
        if comment_reply and turn.action == "speak":
            require_comment_evidence(
                payload.get("interaction"), context, context.get("video_context") or {},
                [*read_segments, *material_evidence_segments(comment_materials)],
            )
        return turn.model_dump() | {
            "topic": payload.get("topic"), "interaction": payload.get("interaction"), "read_segments": read_segments,
            "mentions": payload.get("mentions"),
        }

    spoken_kind = "top_level" if kind == "top_level" else "reply_public"

    def diagnose_result(payload: dict[str, Any]) -> str | None:
        if str(payload.get("action") or "speak") != "speak":
            return None
        text = str(payload.get("text") or "")
        recipient_name = source.get("author_name") or ""
        hold_comment_body(payload, text, recipient_name=recipient_name)
        if comment_reply and (issue := viewing_issue(
            text, context.get("video_context") or {},
            video_tool_read=bool(payload.get("read_segments")),
        )):
            return issue
        if leak := detect_internal_protocol_leak(text):
            return leak
        if rep := engine.repetition_reason(text, recent, context):
            return rep
        avalon = assess_avalon_risk(text, kind=spoken_kind, same_bv_recent_count=same_bv_recent_count)
        if avalon["flagged"]:
            return f"触发公开评论风险预检（{'、'.join(avalon['reasons'])}），保留原稿转人工审核"
        diag = operation_output_diagnostics(text)
        if diag["needs_review"]:
            if diag.get("sampling_jargon"):
                return f"正文疑似包含采样或裸秒数时间戳等机器痕迹（{'、'.join(diag['sampling_jargon'][:3])}），保留原稿转人工审核"
            return "正文包含大量重复内容；结合表达意图选择保留、修订或暂缓"
        return None

    turn_payload, _ = await generate_with_recovery(
        engine.browsing.runtime,
        channel="generation.browsing",
        identity=identity,
        binding=binding,
        character=character,
        messages=rendered,
        generate=invoke_native,
        validate=validate_result,
        diagnose=diagnose_result,
        max_tokens=output_tokens,
        guard=guard,
        parent_round_id=row["id"],
        deadline=row.get("deadline"),
        context_data={"instruction": rendered[0]["content"], "source": rendered[-1]["content"]},
        reuse_completed=False,
        allow_web_fetch=False,
    )
    turn_result = (
        turn_payload
        if isinstance(turn_payload, OperationTurnResult)
        else OperationTurnResult(
            action=str(turn_payload.get("action") or "speak"),
            text=str(turn_payload.get("text") or ""),
            skip_reason=str(turn_payload.get("skip_reason") or ""),
            skip_explanation=str(turn_payload.get("skip_explanation") or ""),
            handoff=turn_payload.get("handoff"),
            video_engagement=turn_payload.get("video_engagement"),
            provenance=list(turn_payload.get("provenance") or ()),
            tool_calls=list(turn_payload.get("tool_calls") or ()),
            usage=dict(turn_payload.get("usage") or {}),
            elapsed_ms=float(turn_payload.get("elapsed_ms") or 0.0),
            transport=str(turn_payload.get("transport") or "responses"),
        )
    )

    engine.browsing.runtime.validate_memory_delivery(memory_audit)
    engagement = turn_result.video_engagement or {}
    if video_actions:
        if engagement:
            vpref = "like" if engagement.get("should_like") else "not_interested"
            vreason = str(engagement.get("reason") or "根据视频内容判断")
        elif turn_result.action == "speak":
            vpref = "like"
            vreason = "对视频内容产生共鸣并留评"
        else:
            vpref = "neutral"
            vreason = str(turn_result.skip_explanation or "看完视频后的自然判断")
    else:
        vpref = None
        vreason = ""

    # Populate canonical provenance strictly in Python
    prov: list[str] = []
    if comment_reply and source.get("comment_id"):
        prov.append("public:" + str(source["comment_id"]))
        if turn_result.action == "speak":
            prov.extend(s["id"] for s in (context.get("video_context") or {}).get("segments", []))
    for item in turn_result.provenance:
        if item not in prov:
            prov.append(item)
    if dynamic_source and dynamic_source.get("dynamic_id"):
        dyn_id = "dynamic:" + str(dynamic_source["dynamic_id"])
        if dyn_id not in prov:
            prov.append(dyn_id)
    if not prov and turn_result.action == "speak" and material:
        prov = [s["id"] for s in engine.browsing._segments(material) if s["id"] in allowed]

    if turn_result.action == "handoff_private" and turn_result.handoff:
        decision = ResponseDecision(
            action="handoff_private",
            reason="user_requested",
            explanation="原评论请求私聊，" + turn_result.handoff["source_quote"],
            contact_purpose=turn_result.handoff["source_quote"],
            contact_trigger=handoff_elig.get("contact_trigger", "explicit_request"),
            evidence_ids=["public:" + str(source["comment_id"])] if source.get("comment_id") else [],
            video_preference=vpref,
            preference_reason=vreason,
        )
    elif turn_result.action == "skip":
        s_reason = turn_result.skip_reason.lower()
        mapped_action = "read_comments" if "read_comments" in s_reason else "finish" if "finish" in s_reason else "skip"
        reason_code = (
            "light_interaction"
            if mapped_action == "read_comments"
            else "nothing_to_add"
            if s_reason == "nothing_to_add"
            else "no_interest"
            if s_reason in {"no_interest", "skip", "finish"}
            else "cooldown"
            if "cooldown" in s_reason or "wait" in s_reason
            else "insufficient_evidence"
            if "insufficient" in s_reason or "wait" in s_reason
            else "no_interest"
        )
        decision = ResponseDecision(
            action=mapped_action,
            reason=reason_code,
            explanation=turn_result.skip_explanation or turn_result.skip_reason or "跳过本次回复",
            text="",
            evidence_ids=[],
            video_preference=vpref,
            preference_reason=vreason,
        )
    else:
        covered = (
            [str(item["comment_id"]) for item in context.get("grouped_comments", [])]
            if context.get("grouped_comments")
            else []
        )
        decision = ResponseDecision(
            action="reply_public",
            reason="specific_detail",
            interaction=turn_payload.get("interaction") if isinstance(turn_payload, dict) else None,
            topic=turn_payload.get("topic") if isinstance(turn_payload, dict) else None,
            explanation="基于当前上下文自然表达",
            text=turn_result.text,
            evidence_ids=prov,
            covered_comments=covered,
            video_preference=vpref,
            preference_reason=vreason,
        )
        # Resolve plain-text @mentions against real floor participants.
        mention_participants = engine._channel("mention_participants")
        bind_mentions = engine._channel("bind_mentions")
        participants = mention_participants(context, bound.get("video_source"))
        selection = turn_payload.get("mentions") if isinstance(turn_payload, dict) else None
        if kind == "top_level":
            decision._mention_selection = await engine._channel("bind_video_mentions")(
                engine.browsing, row, character, resource, decision.text.strip(), selection,
                participants, data.get("public_share_target"),
            )
        elif selection is None:
            selection = engine._channel("detect_plain_mentions")(decision.text, participants)
        if kind != "top_level" and selection:
            mentions, pending = await bind_mentions(
                engine.browsing.adapter,
                decision.text.strip(),
                selection,
                participants,
            )
            decision._mention_selection = {"mentions": mentions, "pending_mentions": pending}

        avalon_risk = assess_avalon_risk(
            decision.text,
            kind=spoken_kind,
            same_bv_recent_count=same_bv_recent_count,
        )
        if avalon_risk["flagged"]:
            existing_selection = dict(getattr(decision, "_mention_selection", None) or {})
            existing_selection.setdefault("mentions", [])
            existing_selection.setdefault("pending_mentions", [])
            existing_selection["avalon_risk"] = avalon_risk
            decision._mention_selection = existing_selection

    if comment_reply and decision.action == "reply_public" and decision.text:
        schedule_runtime_post_turn(
            engine.browsing.runtime,
            channel="comment_reply",
            character_id=str(row["character_id"]),
            platform="bilibili",
            uid=str(source.get("author_uid") or "") or None,
            display_name=str(source.get("author_name") or ""),
            account_id=str(row.get("account_id") or ""),
            user_text=str(source.get("text") or ""),
            assistant_text=decision.text,
            source_id=canonical_intent("bilibili", resource, source["comment_id"], row["character_id"])
            if source.get("comment_id") else None,
        )

    decision._memory_audit = memory_audit
    decision._generation_identity = binding["self_identity"]
    saved_generation = engine.browsing.runtime.continuations.find("generation.browsing", identity)
    decision._generation_id = saved_generation["id"] if saved_generation else None
    decision._comment_materials = comment_materials
    decision._turn_result = turn_result
    return decision
