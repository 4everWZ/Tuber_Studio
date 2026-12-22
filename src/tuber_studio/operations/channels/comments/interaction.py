"""Bind one verified public discussion to the shared social decision service."""

from ....core.channel_plugins import BUILTIN_VISUAL_CHANNEL_PROFILES, VIDEO_COMMENT_CHANNEL
from ....core.identity import runtime_identity, without_model_identity
from ....core.meter import budgeted_json
from ....core.store import dump
from ....persona.interaction import PUBLIC_CONTRIBUTION_REVIEW, Interaction, PublicContributionReview
from ....persona.memory.relationship_world import interaction_view
from ...kernel.control import social_lookup_for_account, trusted_uids_for_host
from ...kernel.inputs import bind_response_actors
from ...kernel.models import ResponseDecision
from ...kernel.public_expression import public_history
from ...kernel.response_actors import partner_invitation
from .timeline import resource_key


def public_profile(runtime, account, position):
    channel = "bilibili_dynamic" if position == "dynamic" else VIDEO_COMMENT_CHANNEL
    hub = getattr(runtime, "plugins", None)
    if hub is None:
        return BUILTIN_VISUAL_CHANNEL_PROFILES[channel]
    registry = hub.get_registry("channel")
    if registry:
        return registry.read_visual_profile(channel, account_id=str(account), position=position)


def like_permitted(runtime, account, *, dynamic=False):
    profile = public_profile(runtime, account, "dynamic" if dynamic else "reply")
    return bool(account and profile and profile.supports_like)


def dislike_permitted(runtime, account, *, adapter=None, dynamic=False):
    """Require verified channel support plus a concrete adapter dislike action; never fabricate."""
    if dynamic or not account:
        return False
    profile = public_profile(runtime, account, "reply")
    if not (profile and profile.supports_dislike):
        return False
    resolved = adapter if adapter is not None else getattr(getattr(runtime, "browsing", None), "adapter", None)
    return bool(resolved and callable(getattr(resolved, "dislike_comment", None)))


def participation(thread, account):
    """Use platform participants only. A visible comment is not a direct invitation."""
    address = thread.get("addressing") or {}
    if address.get("is_explicitly_mentioned"):
        return "direct"
    if address.get("conversation_nature") == "third_party_dialogue":
        return "third_party"
    source = thread.get("source") or {}
    if not account or not source.get("author_uid") or not source.get("comment_id"):
        return "unknown"
    if address.get("source_mentions") or address.get("source_parent_verified") is False:
        return "unknown"
    if address.get("is_reply_to_self"):
        return "direct"
    root = address.get("source_root_comment_id") or (thread.get("target") or {}).get("root")
    if not root or str(root) != str(source["comment_id"]) or address.get("source_parent_comment_id"):
        return "unknown"
    return "own" if str(thread.get("resource_author_uid") or "") == account else "discussion"


def public_turn(store, row, thread, *, allow_public, allow_like, dynamic, allow_dislike=False):
    source = thread.get("source") or {}
    target = thread.get("target") or {}
    resource = resource_key(target) or target.get("bvid") or target.get("oid")
    event = source.get("comment_id")
    root = target.get("root") or event
    account = str(row.get("account_id") or "")
    role = participation(thread, account)
    actor = str(source.get("author_uid") or "")
    parent = thread.get("parent") or {}
    parent_id = source.get("parent_comment_id") or (thread.get("addressing") or {}).get("source_parent_comment_id")
    if (role != "direct" or str(parent.get("author_uid") or "") != account
            or str(parent.get("comment_id") or "") != str(parent_id or "")):
        parent_id = ""
    params = dict(
        channel="bilibili_dynamic" if str(resource).startswith("dynamic:") else VIDEO_COMMENT_CHANNEL,
        account=account, resource=str(resource or ""),
        history=public_history(store, account, row["character_id"], resource, across_resources=role == "discussion",
                               parent_id=parent_id, root_id=root),
        character=row["character_id"], actor=actor, thread=f"{resource}/{root}",
        event=str(event or ""), text=source.get("text") or "",
        relationship=thread.get("confirmed_relationship"),
        personal_invitation=role == "direct" and partner_invitation(thread),
        participation=role, addressed=role in {"direct", "own"},
        allowed=(("reply",) if allow_public else ())
        + (("like",) if allow_like else ())
        + (("dislike",) if allow_dislike else ()),
        preview=bool(row.get("preview") or not actor or not resource or not row.get("account_id")),
    )
    service = Interaction(store)
    return service, params, dynamic


def _revalidation_turn(runtime, store, row, thread):
    account, role = row["account_id"], row["character_id"]
    character = store.character(role, row["character_version"])
    identity = runtime_identity(runtime, character, account)
    browsing = getattr(runtime, "browsing", None)
    addressed = bind_response_actors({"thread": thread}, identity, character=character,
                                     social_lookup=social_lookup_for_account(browsing, account) if browsing else None,
                                     trusted_uids=trusted_uids_for_host(browsing, row.get("config")) if browsing else ())['thread']
    source = addressed.get("source") or {}
    addressed["confirmed_relationship"] = interaction_view(
        runtime, character, account, source.get("platform") or "bilibili", str(source.get("author_uid") or ""),
        channel="comment_reply",
    )
    service, params, _ = public_turn(store, row | {"preview": True}, addressed,
                                     allow_public=True, allow_like=False, dynamic=False)
    return service, params


def revalidate_public_reply(runtime, store, row, thread, *, decision, text):
    """Reassess the exact generated candidate without consuming the event again."""
    if not decision:
        return  # Earlier operator-approved and explicitly delegated drafts retain their original authorization.
    service, params = _revalidation_turn(runtime, store, row, thread)
    if decision != service.event_id(**params):
        raise ValueError("参与判断与当前评论来源不匹配，保留草稿待审核")
    signals = service.bound_proposal(store, decision, text, account=params["account"], character=params["character"])
    if signals is None:
        raise ValueError("发送前候选的原始参与判断已变化，保留草稿待审核")
    review = service.cached_review(decision, text)
    if review is None and service.review_needed(
        **params, proposed="reply", reply=text, signals=signals, exclude_decision=decision
    ):
        raise ValueError("发送前缺少可核验的独立复核结论，保留草稿待审核")
    outcome = service.decide(**params, proposed="reply", reply=text, signals=signals, defer=True,
                             exclude_decision=decision, review=review)
    if outcome.action != "reply":
        raise ValueError("发送前不再适合参与，保留草稿待审核：" + outcome.reason)


async def review_refreshed_reply(runtime, store, row, thread, *, previous_decision, text, signals):
    service, params = _revalidation_turn(runtime, store, row, thread)
    if previous_decision != service.event_id(**params):
        raise ValueError("原参与判断与当前评论来源不匹配")
    review = await service.review_public_contribution(
        lambda data: generate_contribution_review(runtime, data),
        **(params | {"preview": False}),
        proposed="reply",
        reply=text,
        signals=signals,
        exclude_decision=previous_decision,
    )
    outcome = service.decide(**params, proposed="reply", reply=text, signals=signals, defer=True,
                             exclude_decision=previous_decision, review=review)
    if outcome.action != "reply":
        raise ValueError("身份更新后选择暂不发送：" + outcome.reason)
    return service, outcome


async def generate_contribution_review(runtime, data):
    messages = [{"role": "system", "content": PUBLIC_CONTRIBUTION_REVIEW},
                {"role": "user", "content": dump(data)}]
    with without_model_identity():
        return await budgeted_json(runtime.operation_llm, messages, PublicContributionReview.model_json_schema(),
                                   max_tokens=256)


async def apply_public_turn(turn, response, *, reviewer=None):
    if response.action not in {"skip", "reply_public", "like_comment", "like_dynamic", "dislike_comment"}:
        return response
    service, params, dynamic = turn
    if response.action in {"like_comment", "like_dynamic", "dislike_comment"} and response.text.strip():
        closed = ResponseDecision(action="skip", reason="no_interest", explanation="单赞或单踩不能携带正文")
        closed._comment_materials = response._comment_materials
        closed._generation_id = response._generation_id
        closed._generation_identity = response._generation_identity
        closed._memory_audit = response._memory_audit
        return closed
    if response.action == "like_dynamic":
        params = params | {"allowed": ("like",) if dynamic else (), "channel": "bilibili_dynamic",
                           "reaction_text": dynamic["text"] if dynamic else ""}
    action = {
        "skip": "silence",
        "reply_public": "reply",
        "dislike_comment": "dislike",
    }.get(response.action, "like")
    review = await service.review_public_contribution(
        reviewer, **params, proposed=action, reply=response.text, signals=response.interaction,
    ) if reviewer else None
    params = {key: value for key, value in params.items() if key != "source_materials"}
    result = service.decide(**params, proposed=action, reply=response.text, signals=response.interaction,
                            defer=True, review=review)
    if result.action == "reply" and not params["preview"]:
        response._interaction_id = result.id
    if result.action == "silence" and response.action != "skip":
        closed = ResponseDecision(action="skip", reason="no_interest", explanation=result.reason)
        closed._comment_materials = response._comment_materials
        closed._generation_id = response._generation_id
        closed._generation_identity = response._generation_identity
        closed._memory_audit = response._memory_audit
        return closed
    if result.action in {"like", "dislike"}:
        response.explanation = result.reason
        response.text = ""
    return response
