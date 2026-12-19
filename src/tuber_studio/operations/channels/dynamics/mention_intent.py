"""Keep attribution separate from a request to notify a participant in a public event."""

from __future__ import annotations

from pydantic import Field, ValidationError

from ....core.models import StrictModel
from ....infra.platforms.bilibili.mentions import UID
from ....infra.platforms.bilibili.urls import COMMENT_ID
from ...kernel.control import resolve_operation_actor
from ..mentions import bind_mentions, rebase_mentions, retained_mentions


class DynamicInvitation(StrictModel):
    source_id: str = Field(min_length=1, max_length=280, description="这次邀请所依据的已采用公开素材 ID")
    # Exact membership and label equality are checked against verified options
    # by bind_invitations. Keep nested regexes out of the generation schema.
    uid: str = Field(min_length=1, description="该素材中受邀者的公开 UID")
    label: str = Field(min_length=2, max_length=101, description="正文中的 @昵称")
    reason: str = Field(min_length=1, max_length=300, description="这件事为什么值得现在打扰当事人，请对方参与？")


def _participants(source, account_id):
    """Only the recipient of a confirmed reply qualifies on the strength of that reply."""
    kind = source.get("type")
    if kind == "operations_closeout":
        for event in source.get("events", []):
            yield from _participants(event, account_id)
    elif kind == "closeout_event":
        ref = source.get("reference") or {}
        yield {"uid": ref.get("author_uid"), "name": ref.get("author_name")}, source.get("event_kind") == "public_reply"
    elif kind == "published_reply":
        direct = (
            str(source.get("reply_account_uid") or "") == account_id
            and bool(COMMENT_ID.fullmatch(str(source.get("receipt_id") or "")))
            and bool(COMMENT_ID.fullmatch(str((source.get("original_comment") or {}).get("id") or "")))
        )
        if direct:
            yield source.get("original_author") or {}, True
    elif kind in {"public_comment", "public_incident", "watched_video", "video_watch", "public_observation", "public_episode"}:
        for person in source.get("participants") or ():
            if isinstance(person, dict):
                yield person, False
        ref = source.get("reference") or {}
        yield {"uid": ref.get("author_uid"), "name": ref.get("author_name")}, False
        video = source.get("video") or {}
        yield {"uid": video.get("owner_uid"), "name": video.get("owner")}, False


def invitation_options(service, sources, account_id, character):
    """Derive invitees from the current account, event and relationship, never from caption text."""
    account_id = str(account_id or "")
    if not UID.fullmatch(account_id):
        return []
    relationships = getattr(service.runtime, "relationships", None)
    resolved = {}
    options = {}
    for source in sources:
        if source.get("type") == "operations_closeout":
            for option in invitation_options(service, source["events"], account_id, character):
                options[option["source_id"], option["uid"]] = option
            continue
        for person, direct in _participants(source, account_id):
            uid = str(person.get("uid") or "").strip()
            name = str(person.get("name") or "").strip()
            if not name or not UID.fullmatch(uid) or uid == account_id:
                continue
            if uid not in resolved:
                relation = relationships.view(
                    character["id"], "bilibili", uid, account_id=account_id,
                ) if relationships is not None else None
                # An opted-out profile has an empty view. A new participant has a STRANGER view.
                resolved[uid] = None if relation == {} else resolve_operation_actor(
                    service.runtime, account_id, uid, character=character, relationship_view=relation,
                )
            actor = resolved[uid]
            if actor and (direct or actor["is_trusted"] or actor["is_familiar"] or actor["is_mutual"]):
                options[source["id"], uid] = {"source_id": source["id"], "uid": uid, "label": "@" + name}
    return list(options.values())


def bind_invitations(service, content, requests, sources, account_id, character):
    """Bind a whole set atomically. An ambiguous placement never silently selects a different @."""
    if not isinstance(requests, list):
        raise ValueError("动态邀请须为列表")
    if not requests:
        return []
    try:
        invitations = [DynamicInvitation.model_validate(item) for item in requests]
    except ValidationError as error:
        raise ValueError("动态邀请缺少有效的来源、UID、正文称呼或邀请理由") from error
    options = invitation_options(service, sources, account_id, character)
    targets = {(item["source_id"], item["uid"]): item["label"] for item in options}
    bound = []
    seen = set()
    for invitation in invitations:
        uid, label = invitation.uid, invitation.label
        if not invitation.reason.strip() or targets.get((invitation.source_id, uid)) != label:
            raise ValueError("动态邀请未能核对本次话题的当事人、互动关系或邀请理由")
        if uid in seen or content.count(label) != 1:
            raise ValueError("同一位当事人只能邀请一次，请核对正文中的 @ 昵称")
        seen.add(uid)
        end = content.index(label) + len(label)
        if end < len(content) and (content[end].isalnum() or content[end] == "_"):
            raise ValueError("动态邀请的 @ 昵称与正文不一致")
        bound.append({"uid": uid, "name": label[1:]})
    bound.sort(key=lambda person: content.index("@" + person["name"]))
    return rebase_mentions(content, bound)


async def draft_mention_selection(service, data, sources):
    """Shared by native, compatibility and resumed drafts, with fresh relationship checks."""
    selection = {"mentions": [], "pending_mentions": []}
    if data["action"] != "post":
        return selection
    selected = [source for source in sources if source["id"] in data["source_ids"]]
    invitations = data.get("invitations", [])
    review = data.get("mention_review", "")
    if invitations != [] or review:
        if not review:
            try:
                mentions = bind_invitations(
                    service, data["content"], invitations, selected, service._source_account(), service._character(),
                )
                return selection | {"mentions": mentions, "invitations": invitations, "mention_origin": "invitation"}
            except ValueError as error:
                review = str(error)
        return selection | {"mention_review": review, "requested_invitations": invitations}
    if not data.get("mentions"):
        return selection
    # Old JSON decisions/checkpoints may nominate accounts without an invitation.
    # Preserve the resolution for the reviewer, but never promote it to a notification.
    participants = [person for source in selected for person, _ in _participants(source, service._source_account())]
    mentions, pending = await bind_mentions(service.account.adapter, data["content"], data["mentions"], participants)
    selection["pending_mentions"] = [item for item in pending if item.get("candidates")]
    for item in mentions:
        selection["pending_mentions"].append({
            "label": "@" + item["name"], "account": item["uid"],
            "candidates": [{"uid": item["uid"], "name": item["name"]}],
        })
    if demoted := [item for item in pending if not item.get("candidates")]:
        selection["demoted_mentions"] = demoted
    return selection


def retained_selection(content, presentation):
    """Deleting an invitation in the editor also deletes its evidence binding."""
    mentions = retained_mentions(content, presentation.get("mentions", []))
    recipients = {item["uid"] for item in mentions}
    return {
        "mentions": mentions,
        "invitations": [item for item in presentation.get("invitations", []) if item["uid"] in recipients],
    }


def validate_dynamic_mentions(service, row):
    """Recheck the exact reviewed recipients before approval or a new platform submission."""
    presentation = row.get("presentation") or {}
    if presentation.get("pending_mentions"):
        raise ValueError("请先选择这条动态要 @ 的账号")
    if review := presentation.get("mention_review"):
        raise ValueError(review)
    mentions = presentation.get("mentions", [])
    invitations = presentation.get("invitations", [])
    if not mentions and not invitations:
        return
    if presentation.get("mention_origin") == "operator" and not invitations:
        expected = rebase_mentions(row["content"], mentions)
    else:
        expected = bind_invitations(
            service, row["content"], invitations, row["sources"], row.get("account_id"), service._character(),
        )
    if mentions != expected:
        raise ValueError("动态提及对象或正文已变化，请重新选择要 @ 的账号")
