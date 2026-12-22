"""Native ContextTree + multi-turn Responses drafting for imported/thread comments."""

from __future__ import annotations

import time
from typing import Any

from ....core.identity import owner_address_label, owner_uids, runtime_identity
from ....core.models import Reply, content_hash
from ....core.text import operation_output_diagnostics, validate_comment_body
from ....persona.context.branch_helpers import sanitize_relationship
from ....persona.context.temporal import (
    build_activity_recency_hint,
    format_volatile_clock,
)
from ....persona.control_specs import always_on_activity_enabled
from ....persona.memory.activity_state import AlwaysOnActivityService
from ....persona.memory.association import work_cues
from ....persona.memory.projection import automatic_public_memory
from ....persona.runtime.bootstrap import schedule_runtime_post_turn
from ...kernel.comment_evidence import (
    comment_material,
    comment_video_context,
    material_evidence_segments,
    require_comment_evidence,
    viewing_issue,
)
from ...kernel.control import canonical_intent, social_lookup_for_account, trusted_uids_for_host
from ...kernel.generation import generate_with_recovery, hold_comment_body
from ...kernel.inputs import bind_response_actors
from ...kernel.l2_bridge import (
    build_base_node,
    create_context_tree,
    fork_comment_floor_branch,
    render_openai_messages,
)
from ...kernel.models import COMMENT_REPLY_OBJECTIVE, CommentReplySubmission, comment_reply_tool
from ...kernel.response_actors import project_comment_context
from ...kernel.session import run_tool_session, should_use_native_turns
from ...kernel.tools import OperationToolSession, sanitize_spoken_text
from ..mentions import bind_mentions, detect_plain_mentions, mention_participants
from .materials import has_unavailable_comment_materials
from .timeline import comment_source, comment_thread


def _comment_video_material(browsing, bvid, account_id, character_id, evidence):
    """Reuse evidence for this video and verified account."""
    if not browsing or not bvid or not account_id:
        return None
    if evidence.get("account_id") == account_id:
        for key in evidence.get("material_keys", ()):
            material = browsing.evidence.load(key)
            if material.get("metadata", {}).get("bvid") == bvid:
                allowed = {s["id"] for s in evidence["segments"]} if "segments" in evidence else None
                return comment_material(material, {"target": {"bvid": bvid}}, allowed)
    material = browsing.repo.watch_material({"account_id": account_id, "character_id": character_id}, bvid)
    return material if (material or {}).get("metadata", {}).get("bvid") == bvid else None


def should_use_native_comment_turns(service: Any) -> bool:
    """Use native ContextTree + tool calling unless a test monkeypatched legacy hooks directly."""
    return should_use_native_turns(service.runtime, allow_runtime_hooks=("generate_reply",))


async def generate_native_comment_reply(
    service: Any,
    row: dict[str, Any],
    character: dict[str, Any],
    event: dict[str, Any],
    relationship: dict[str, Any],
    account_id: str | None,
    *,
    materials: list[dict[str, Any]] = (),
    resolved_video: tuple[dict | None, dict] | None = None,
) -> tuple[Reply | None, dict[str, Any]]:
    """Build Video Base -> Comment Floor Branch and run native multi-turn tool loop."""
    runtime = service.runtime
    store = service.store
    self_actor = runtime.identity_snapshot(character, account_id)
    unified = getattr(runtime, "unified_memory", None)
    timeline_data = comment_thread(
        store,
        row["video_id"],
        row["thread_id"],
        account_id=account_id,
        character_id=character["id"],
    )
    timeline_comments = timeline_data.get("comments") or []
    confirmed_ids = {str(item["comment_id"]) for item in timeline_comments if item.get("publication") == "confirmed"}
    browsing = getattr(runtime, "browsing", None)
    source = comment_source(row)
    if resolved_video is None:
        video_material = _comment_video_material(
            browsing, row.get("video_id"), account_id, character["id"], event.get("video_evidence") or {}
        )
        video_context = comment_video_context(video_material, {"source": source, "target": {"bvid": row["video_id"]}})
    else:
        video_material, video_context = resolved_video
    projection = automatic_public_memory(
        runtime, (str(account_id or ""), character["id"], character["version"]), "comment",
        cues=work_cues(source.get("text"), video_context), work=row["video_id"],
        emotion=(relationship or {}).get("current_emotion"),
    )
    owner_uid = str((character.get("bilibili_owner") or {}).get("uid") or "") or None
    metadata = (video_material or {}).get("metadata") or {}
    uploader_uid = metadata.get("owner_uid") or timeline_data.get("resource_author_uid")
    thread = event.get("comment_context") or {"source": source, "addressing": event.get("addressing") or {}}
    bound_data = {"thread": thread}
    if uploader_uid or metadata.get("owner"):
        bound_data["video_source"] = {"owner_uid": uploader_uid, "owner": metadata.get("owner")}
    social_lookup = social_lookup_for_account(browsing or runtime, account_id)
    trusted_uids = trusted_uids_for_host(browsing or runtime)
    speaker_uid_str = str(source.get("author_uid") or "")
    rel_lookup = {speaker_uid_str: relationship} if speaker_uid_str and relationship else None
    bound = bind_response_actors(
        bound_data,
        self_actor,
        character=character,
        social_lookup=social_lookup,
        relationship_lookup=rel_lookup,
        trusted_uids=trusted_uids,
    )
    actor_roles = bound["actor_roles"]
    thread = project_comment_context(bound | {"thread": thread | {
        "timeline": timeline_comments, "target": {"root": row["thread_id"]},
    }}, native=True)["thread"]
    timeline_comments = thread["timeline"]
    if thread.get("mention_only"):
        source = thread["source"]
        timeline_comments = [
            item | {"text": source["text"]} if str(item["comment_id"]) == str(source["comment_id"]) else item
            for item in timeline_comments
        ]

    tz_name = str(
        (browsing.policy().get("business_timezone") if browsing and callable(getattr(browsing, "policy", None)) else None)
        or "Asia/Taipei"
    )
    activity_summary = ""
    if always_on_activity_enabled(store):
        activity_svc = getattr(runtime, "activity_state", None) or AlwaysOnActivityService(store)
        activity_summary = activity_svc.prompt_summary(
            character["id"],
            scope="public",
            account_id=str(account_id or ""),
            tz_name=tz_name,
        )
    local_clock = format_volatile_clock(tz_name=tz_name)
    activity_recency = build_activity_recency_hint(
        store,
        account_id=str(account_id or ""),
        character_id=str(character.get("id") or ""),
        tz_name=tz_name,
    )
    unreadable_media = has_unavailable_comment_materials(materials)

    base = build_base_node(
        character,
        channel="comment_reply",
        self_actor=self_actor,
        operating_account=self_actor,
        actor_identity=bound.get("actor_identity"),
        memories=projection.context_items,
        memory_scope="public",
        activity_state=activity_summary,
        memories_in_user=True,
        video_material=None,
    )
    tree = create_context_tree(base)

    extra_ctx: dict[str, Any] = {"video_context": video_context}
    if thread.get("exchange"):
        extra_ctx["exchange"] = thread["exchange"]
    if event.get("interaction"):
        extra_ctx["interaction"] = event["interaction"]
    if discrete_rel := sanitize_relationship(relationship, include_profile=False):
        extra_ctx["relationship"] = discrete_rel
    extra_ctx["actor_roles"] = actor_roles
    if materials:
        extra_ctx["comment_materials"] = materials

    branch = fork_comment_floor_branch(
        tree,
        root_id=str(row["thread_id"]),
        timeline=timeline_comments,
        reply_target=source,
        self_uid=str(account_id or "") or None,
        confirmed_bot_comment_ids=confirmed_ids,
        uploader_uid=str(uploader_uid or "") or None,
        owner_uid=owner_uid,
        owner_uids=owner_uids(character),
        owner_address=owner_address_label(character),
        speaker_identities=bound.get("speaker_identities"),
        objective=COMMENT_REPLY_OBJECTIVE,
        extra_context=extra_ctx or None,
        addressing=bound["thread"]["addressing"],
        video_author=actor_roles.get("video_author"),
        local_clock=local_clock,
        activity_recency=activity_recency,
        unreadable_media=unreadable_media,
        include_rule_anchor=True,
    )

    tool_names = ["search_web", "skip_reply"]
    if projection.enabled:
        tool_names.extend(("save_memory", "recall_history"))
    if video_material:
        tool_names.append("read_video_segment")

    tool_session = OperationToolSession(
        channel="comment_reply",
        character=character,
        account_id=str(account_id or ""),
        store=store,
        unified_memory=unified,
        settings=service.settings,
        material=video_material,
        self_uid=str(account_id or "") or None,
        resource=str(row.get("video_id") or "") or None,
        root_id=str(row.get("thread_id") or "") or None,
        visual_allowed=False,
        web_search_allowed=True,
    )

    generation_identity = runtime_identity(runtime, character, account_id or None)
    rendered = render_openai_messages(tree, branch.node_id)
    comment_id = str(row.get("id") or row["comment_id"])
    binding = {
        "task": "comments",
        "account_id": account_id,
        "character": {"id": character["id"], "version": character["version"]},
        "comment_id": comment_id,
        "thread_id": row["thread_id"],
        "self_identity": generation_identity,
        "source_sha256": content_hash(event),
        "video_context": content_hash(video_context),
        **projection.audit,
    }

    def guard():
        runtime.validate_memory_delivery(projection.audit)

    async def invoke_native(_packet, *, web_fetch=None):
        res = await run_tool_session(
            runtime,
            tree,
            branch.node_id,
            tool_session,
            tool_names=tool_names,
            spoken_kind="comments",
            terminal_tool=comment_reply_tool(),
            guard=guard,
            max_output_tokens=service.settings.data["omni"].get("operations_max_tokens", 1024),
        )
        if res.terminal_issue:
            raise ValueError(res.terminal_issue)
        submitted = CommentReplySubmission.model_validate(res.terminal_arguments) if res.terminal_arguments else None
        return {"action": res.action, "text": res.text, "skip_reason": res.skip_reason, "tool_calls": res.tool_calls,
                "read_segments": tool_session.read_segments,
                "mentions": [item.model_dump() for item in submitted.mentions]
                if submitted and "mentions" in submitted.model_fields_set else None,
                "interaction": submitted.interaction.model_dump() if submitted else None}

    def validate_result(payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("action") == "skip":
            return payload
        require_comment_evidence(
            payload.get("interaction"), thread, video_context,
            [*(payload.get("read_segments") or ()), *material_evidence_segments(materials)],
        )
        cleaned = validate_comment_body(sanitize_spoken_text(payload.get("text") or ""))
        return payload | {"text": cleaned}

    def diagnose_result(payload: dict[str, Any]) -> str | None:
        if payload.get("action") == "skip":
            return None
        cleaned = str(payload.get("text") or "")
        hold_comment_body(payload, cleaned, recipient_name=row.get("display_name") or "")
        if issue := viewing_issue(cleaned, video_context, video_tool_read=bool(payload.get("read_segments"))):
            return issue
        if operation_output_diagnostics(cleaned)["needs_review"]:
            return "正文包含大量重复内容，保留原文待审"
        return None

    result, _ = await generate_with_recovery(
        runtime,
        channel="generation.comments",
        identity=content_hash(binding),
        binding=binding,
        character=character,
        messages=rendered,
        generate=invoke_native,
        validate=validate_result,
        diagnose=diagnose_result,
        max_tokens=service.settings.data["omni"].get("operations_max_tokens", 1024),
        guard=guard,
        context_data={"source": rendered[-1]["content"]},
        reuse_completed=False,
        allow_web_fetch=False,
    )

    guard()
    if result.get("action") == "skip":
        return None, {
            "generation_identity": generation_identity,
            "skipped": True,
            "reason": result.get("skip_reason") or "skip",
            "tool_calls": result.get("tool_calls") or [],
            "timestamp": time.time(),
        }

    text = result["text"]
    participants = mention_participants({"source": source, "timeline": timeline_comments})
    detected = result.get("mentions")
    if detected is None:
        detected = detect_plain_mentions(text, participants)
    mentions: list[dict[str, Any]] = []
    pending_mentions: list[dict[str, Any]] = []
    if detected:
        mentions, pending_mentions = await bind_mentions(service.account.adapter, text, detected, participants)

    diag = operation_output_diagnostics(text)
    if issue := viewing_issue(text, video_context, video_tool_read=bool(result.get("read_segments"))):
        diag.update(needs_review=True, viewing_issue=issue)
    reply = Reply(spoken_text=text, interaction=result.get("interaction"))
    schedule_runtime_post_turn(
        runtime,
        channel="comment_reply",
        character_id=str(character["id"]),
        platform=str(row.get("platform") or "bilibili"),
        uid=str(row.get("platform_user_id") or source.get("author_uid") or "") or None,
        display_name=str(row.get("display_name") or source.get("author_name") or ""),
        account_id=str(account_id or ""),
        user_text=str(event.get("text") or row.get("content") or ""),
        assistant_text=text,
        source_id=canonical_intent(
            row.get("platform") or "bilibili", row.get("video_id"), row.get("comment_id") or row.get("id"), character["id"],
        ),
    )
    check = {
        **projection.audit,
        "generation_identity": generation_identity,
        "output": diag,
        "video_context": video_context,
        "read_segments": result.get("read_segments") or [],
        "tool_calls": result.get("tool_calls") or [],
        "sources": [],
        **({"mentions": mentions, "pending_mentions": pending_mentions} if mentions or pending_mentions else {}),
    }
    return reply, check
