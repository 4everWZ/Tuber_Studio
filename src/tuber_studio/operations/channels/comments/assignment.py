"""Bind an owner request to the existing review, quota and receipt lifecycle."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from uuid import uuid4

import httpx
from pydantic import Field

from ....core.channel_plugins import VIDEO_COMMENT_CHANNEL
from ....core.errors import SendLimitReached
from ....core.identity import owner_uids
from ....core.models import StrictModel, content_hash
from ....core.skill_plugins import OwnerTurn
from ....core.text import operation_character, operation_output_diagnostics, validate_comment_body
from ....infra.platforms.bilibili.urls import COMMENT_ID, public_discussion_url
from ....persona.characters.front_persona import expressive_persona
from ...kernel.comment_topics import TOPIC_INSTRUCTION, topic_history
from ...kernel.delegation import SingleUseGrant
from ...kernel.models import CommentTopic, ResponseDecision
from ..mentions import bind_mentions
from .delivery import public_comment_target, read_comment_identity, read_comment_source


@dataclass(frozen=True)
class CommentOrder:
    bvid: str
    floor: str | None
    literal: str
    mention: str
    draft: bool


class _Composition(StrictModel):
    content: str = Field(min_length=1, description="公开评论正文，只写实际要说的话")
    topic: CommentTopic | None = None


def receipt_view(browsing, reference):
    """Project live receipts, never infer public visibility from submission alone."""
    row = browsing.repo.decode(browsing.store.one("SELECT * FROM browsing_intents WHERE id=?", (reference,)))
    if not row or not row["target"].get("delegation_id"):
        return None
    receipt = row.get("receipt") or {}
    rpid = str(receipt.get("rpid") or "")
    accepted = bool(COMMENT_ID.fullmatch(rpid))
    mentioned = [str(item["uid"]) for item in row["target"].get("mentions", ())]
    verified = bool(mentioned and receipt.get("mention_status") == "verified"
                    and [str(uid) for uid in receipt.get("mention_uids", ())] == mentioned)
    status = row["status"]
    if status in {"publishing", "publish_uncertain"}:
        message = "平台已受理，正在核对原回执。" if accepted else "提交结果待核对，只查原请求。"
    elif status == "published" and accepted:
        message = "评论已收到平台回执。"
    elif status == "rejected":
        message = "这条评论已取消。"
    elif status == "pending_review":
        message = "这条评论留在工作台待审核。"
        if row.get("error") in _HOLD_REASONS.values():
            message += row["error"]
    elif status == "approved":
        message = "这条评论已审核，等待提交。"
    else:
        message = "本次评论未确认送达，请查看运营记录。"
    if accepted:
        if mentioned:
            message += "已回读确认提及。" if verified else "提及尚未核实。"
        message += {"public_visible": "已核实公开可见。", "self_only": "当前仅自己可见。",
                    "shadow_deleted": "公开回查未找到这条评论。"}.get(
            row["visibility"], "公开可见性待核实。",
        )
        message += "\n" + public_discussion_url(row["target"]["bvid"], rpid)
    return {
        "reply_text": message + "\n" + row["text"],
        "tool_receipt": {"action": "comment", "intent_id": reference, "status": status,
                         "accepted": accepted, "mention_verified": verified, "visibility": row["visibility"]},
    }


async def _compose(browsing, row, order, model, video, target, character):
    """Keep private context out of public writing. Compare topics outside the transaction."""
    history = [] if order.floor else topic_history(browsing, row, order.bvid)
    material = browsing.repo.watch_material(row, order.bvid) if not order.floor else None
    if material and str(material["metadata"].get("aid")) != target["oid"]:
        material = None
    segments = browsing._segments(material) if material else []
    if order.literal and (not segments or order.draft):
        return order.literal, None, []
    public = {
        "title": video.get("title"), "original_comment": target.get("source_text"),
        "segments": [{"id": s["id"], "text": s["text"]} for s in segments],
        "previous": history,
    }
    options = {"background": True, "max_tokens": browsing.runtime.settings.data["omni"]["operations_max_tokens"]}
    if order.literal:
        # Classification and authorship have different inputs and outputs. The text
        # being classified is immutable, so no persona, generation or rewriting here.
        body = order.literal
        topic = await model(
            "核验已定稿评论 comment 的话题。先比较 comment 与 previous 中每条已发正文的意思。"
            "同一观点换说法为 same，同一话题有新事实为 supplement，完全不同或首次为 independent。"
            "从 segments 定位直接支持 comment 的原句，返回其 id 和逐字引文。无法判断时用 uncertain。",
            {"comment": body, "previous": history, "segments": public["segments"]}, CommentTopic, **options,
        )
    else:
        public["character"] = expressive_persona(operation_character(character))
        result = await model(
            "根据所给的公开材料写一条自然的评论。没有片段时只能依据标题或原评。提及由工坊处理。"
            + (TOPIC_INSTRUCTION if segments else ""), public, _Composition, **options,
        )
        body, topic = result.content, result.topic
    if not topic or not segments:
        return body, None, []
    key, _ = await browsing.evidence._store(material)
    return body, topic, [key]


async def _recipient(browsing, character, mention, body):
    if not mention:
        return body, []
    owners = owner_uids(character)
    uid = (owners[0] if owners else "") if mention == "我" else mention
    if not COMMENT_ID.fullmatch(uid):
        raise ValueError("未绑定主账号")
    person = await read_comment_identity(browsing, uid)
    if str(person.get("uid")) != uid or not person.get("name"):
        raise ValueError("无法核实提及对象")
    label = "@" + person["name"]
    text = body + " " + label
    bound, pending = await bind_mentions(None, text, [{"label": label, "account": uid}], [person])
    if pending or len(bound) != 1 or bound[0]["uid"] != uid:
        raise ValueError("提及没有唯一绑定")
    return text, bound


def _retain(text, reason):
    return {"reply_text": reason + "，未发送。\n" + text, "tool_receipt": {"action": "draft", "status": "held"}}


_HOLD_REASONS = {
    "emergency": "运营急停中。",
    "mentions_unavailable": "当前渠道无法发送真实提及。",
    "unsupported": "渠道预检未通过。",
    "destination": "续谈需要改到原楼，请先确认。",
    "limit": "已达到评论额度。",
}


def _bind(browsing, grant, row, target, response, keys, hold):
    kind = "top_level" if target["parent"] == "0" else "reply_public"
    with browsing.store.db as db:
        db.execute("BEGIN IMMEDIATE")
        grant.check_origin()
        if grant.previous(browsing.store):
            raise ValueError("这条委派已登记")
        intent = browsing.publication._intent(
            row, kind, target, response, keys, response.evidence_ids, transaction_owned=True, source_pipeline="manual",
        )
        if not intent:
            return None, False
        # Moving a proposed root to an older floor changes its recipient.
        if intent["kind"] != kind:
            hold = "destination"
        if hold and not intent["error"]:
            db.execute("UPDATE browsing_intents SET error=? WHERE id=?", (_HOLD_REASONS[hold], intent["id"]))
        allowed = not hold and not intent["error"] and intent["text"] == response.text
        grant.bind(db, intent, authorized=allowed)
        return intent["id"], allowed


async def assign_comment(browsing, turn: OwnerTurn, order: CommentOrder, model):
    turn.verify()
    account = turn.scope[0]
    if not account:
        return {"reply_text": "需要先核验当前运营账号，未提交评论。"}
    credential = browsing.credential_signature()

    def verify():
        turn.verify()
        if credential != browsing.credential_signature():
            raise ValueError("运营账号凭据已变更")

    grant = SingleUseGrant(
        turn.request_id, uuid4().hex, content_hash([turn.scope, turn.conversation]),
        content_hash(turn.instruction), verify,
    )
    if previous := grant.previous(browsing.store):
        ref = previous["intent_id"]
        if not ref:
            return {"reply_text": "这次委派已取消，未发送。"}
        return (receipt_view(browsing, ref) or {"reply_text": "已有处理记录，未再次发送。"}) | {"receipt_ref": ref}
    cancelled = False
    try:
        return await _execute(browsing, turn.scope, order, model, grant)
    except asyncio.CancelledError:
        cancelled = True
        raise
    finally:
        grant.release(browsing.store, cancelled=cancelled)


async def _execute(browsing, scope, order, model, grant):
    account, character_id, version = scope[:3]
    character = browsing.store.character(character_id, version)
    policy = browsing.operations.policy()
    row = {"id": grant.assignment, "account_id": account, "character_id": character_id,
           "character_version": version, "epoch": policy["epoch"], "preview": True}
    await browsing._current_account(account)
    try:
        video, target = await read_comment_source(browsing, order.bvid, order.floor, scope=scope)
    except (ValueError, httpx.HTTPError):
        return _retain(order.literal, "没能核实原视频或指定楼层")
    target["delegation_id"] = grant.assignment
    if target.get("recipient") == account:
        return {"reply_text": "目标是本账号自己的留言，请先核对原话题和要补充的新信息。"}
    body, topic, keys = await _compose(browsing, row, order, model, video, target, character)
    if "@" in body or "＠" in body or operation_output_diagnostics(body)["needs_review"]:
        return _retain(body, "这份原稿需要先核对")
    body = validate_comment_body(body, recipient_name=target.get("recipient_name", ""))
    try:
        text, bound = await _recipient(browsing, character, order.mention, body)
    except (ValueError, httpx.HTTPError):
        return _retain(body, "没有核实要提及的账号")
    if order.draft:
        return _retain(text, "仅起草")
    target["mentions"] = bound
    registry = browsing.runtime.plugins.get_registry("channel")
    hold = "emergency" if policy["emergency"] else None
    if not hold:
        preflight = await registry.preflight(VIDEO_COMMENT_CHANNEL, public_comment_target(target), text) if registry else None
        if not preflight or preflight.status != "ready":
            hold = "mentions_unavailable" if preflight and preflight.reason == "mentions_unavailable" else "unsupported"
    response = ResponseDecision(
        action="reply_public", text=text, reason="user_requested", topic=topic,
        evidence_ids=[topic.evidence_id] if topic and topic.evidence_id else [],
    )
    ref, granted = _bind(browsing, grant, row, target, response, keys, hold)
    if not ref:
        return _retain(text, "已有相关评论或待核对记录，未能确认独立新话题")
    try:
        if granted:
            await browsing.publication.publish(ref, grant=grant)
    except SendLimitReached:
        browsing.store.execute(
            "UPDATE browsing_intents SET error=? WHERE id=? AND status='pending_review' AND error IS NULL",
            (_HOLD_REASONS["limit"], ref),
        )
    except (ValueError, httpx.HTTPError, TimeoutError):
        # Rejection, quota and uncertainty belong to the shared publication transaction.
        pass
    return receipt_view(browsing, ref) | {"receipt_ref": ref}
