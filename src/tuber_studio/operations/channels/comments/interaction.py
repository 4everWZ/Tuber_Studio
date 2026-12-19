"""Bind one verified public discussion to the shared social decision service."""

from ....core.channel_plugins import BUILTIN_VISUAL_CHANNEL_PROFILES, VIDEO_COMMENT_CHANNEL
from ....persona.interaction import Interaction
from ...kernel.models import ResponseDecision
from ...kernel.public_expression import public_history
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


def public_turn(store, row, thread, *, allow_public, allow_like, dynamic):
    source = thread.get("source") or {}
    target = thread.get("target") or {}
    resource = resource_key(target) or target.get("bvid") or target.get("oid")
    event = source.get("comment_id")
    root = target.get("root") or event
    account = str(row.get("account_id") or "")
    role = participation(thread, account)
    actor = str(source.get("author_uid") or "")
    params = dict(
        channel="bilibili_dynamic" if str(resource).startswith("dynamic:") else VIDEO_COMMENT_CHANNEL,
        account=account, resource=str(resource or ""),
        history=public_history(store, account, row["character_id"], resource, across_resources=role == "discussion"),
        character=row["character_id"], actor=actor, thread=f"{resource}/{root}",
        event=str(event or ""), text=source.get("text") or "",
        relationship=thread.get("confirmed_relationship"),
        participation=role, addressed=role in {"direct", "own"},
        allowed=(("reply",) if allow_public else ()) + (("like",) if allow_like else ()),
        preview=bool(row.get("preview") or not actor or not resource or not row.get("account_id")),
    )
    service = Interaction(store)
    return service, params, dynamic


def apply_public_turn(turn, response):
    if response.action not in {"skip", "reply_public", "like_comment", "like_dynamic"}:
        return response
    service, params, dynamic = turn
    if response.action == "like_dynamic":
        params = params | {"allowed": ("like",) if dynamic else (), "channel": "bilibili_dynamic"}
    action = {"skip": "silence", "reply_public": "reply"}.get(response.action, "like")
    result = service.decide(**params, proposed=action, reply=response.text, signals=response.interaction, defer=True)
    if result.action == "reply" and not params["preview"]:
        response._interaction_id = result.id
    if result.action == "silence" and response.action != "skip":
        closed = ResponseDecision(action="skip", reason="no_interest", explanation=result.reason)
        closed._comment_materials = response._comment_materials
        closed._generation_id = response._generation_id
        return closed
    return response
