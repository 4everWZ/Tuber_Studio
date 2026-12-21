"""Optional public sharing with the channel's bound owner on a video comment."""

from ....core.channel_plugins import VIDEO_COMMENT_CHANNEL
from ....core.identity import owner_uids
from ..mentions import bind_mentions, detect_plain_mentions
from .delivery import read_comment_identity


def _target(browsing, character):
    hub = getattr(browsing.runtime, "plugins", None)
    registry = hub.get_registry("channel") if hub else None
    if (registry and callable(getattr(registry, "public_share_target", None))
            and registry.delivery_capabilities(VIDEO_COMMENT_CHANNEL).structured_mentions):
        return registry.public_share_target(VIDEO_COMMENT_CHANNEL, character)
    return None


def _already_addressed(browsing, row, resource, uid):
    return bool(browsing.store.one(
        "SELECT 1 FROM browsing_intents i, json_each(i.target, '$.mentions') mention "
        "WHERE i.account_id=? AND i.character_id=? AND json_extract(i.target,'$.bvid')=? "
        "AND json_extract(mention.value,'$.uid')=? AND i.id<>? "
        "AND i.status IN ('pending_review','approved','publishing','publish_uncertain','published') LIMIT 1",
        (row["account_id"], row["character_id"], resource, uid, row.get("id", "")),
    ))


def owner_share_candidate(browsing, row, character, resource):
    """A candidate is only a public account binding. No profile call is made until selected."""
    if not resource or not browsing.policy().get("public_owner_mentions_enabled"):
        return None
    target = _target(browsing, character)
    if target and not _already_addressed(browsing, row, resource, target.uid):
        return target.model_dump()
    return None


async def bind_video_mentions(browsing, row, character, resource, text, requests, participants, candidate):
    """Bind the chosen owner using a real public identity read; retain unapproved drafts."""
    target = _target(browsing, character)
    known = [*participants, target.model_dump()] if target else list(participants)
    if requests is None:
        requests = detect_plain_mentions(text, known)
    # A text-only @ may be interpreted by the platform. Do not let an omitted
    # structured field bypass the public owner permission or trigger a notification.
    if target and detect_plain_mentions(text, [target.model_dump()]) and not any(
        item["account"] in (target.uid, target.name) for item in requests
    ):
        requests = [*requests, {"label": "@" + target.name, "account": target.uid}]
    if not requests:
        return {}
    mentions, pending = await bind_mentions(browsing.adapter, text, requests, known)
    selection = {"mentions": mentions, "pending_mentions": pending}
    owners = set(owner_uids(character))
    if target:
        owners.add(target.uid)
    owner = [item for item in mentions if item["uid"] in owners]
    if not owner:
        return selection
    current = owner_share_candidate(browsing, row, character, resource)
    if len(owner) == 1 and target and owner[0]["uid"] == target.uid and candidate and candidate == current:
        try:
            verified = await read_comment_identity(browsing, target.uid)
        except ValueError:
            verified = None
        if verified == candidate and owner_share_candidate(browsing, row, character, resource) == candidate:
            return selection | {"owner_share": candidate}
    selection["mentions"] = [item for item in mentions if item not in owner]
    selection["pending_mentions"] = [*pending, *(
        {"label": "@" + item["name"], "account": item["uid"]} for item in owner
    )]
    return selection


def validate_owner_share(browsing, row, character, *, automatic=False):
    """Recheck live permission at publication, including manually reviewed autonomous drafts."""
    target = row["target"]
    if target.get("delegation_id") or not target.get("bvid"):
        return None
    captured = target.get("owner_share")
    bound = _target(browsing, character)
    owners = set(owner_uids(character))
    if bound:
        owners.add(bound.uid)
    native = [item for item in target.get("mentions", ()) if item["uid"] in owners]
    account = captured or (bound.model_dump() if bound else None)
    plain = bool(account and detect_plain_mentions(row["text"], [account]))
    if not captured and not (automatic and (native or plain) and row["kind"] == "top_level"):
        return None
    # An operator may edit an autonomous draft to remove the mention entirely.
    if captured and not any(item["uid"] == captured["uid"] for item in target.get("mentions", ())):
        if not native and not plain:
            return None
    current = owner_share_candidate(browsing, row, character, target["bvid"])
    if (not captured or captured != current or len(native) != 1
            or native[0]["uid"] != captured["uid"] or native[0]["name"] != captured["name"]):
        raise ValueError("公开提及号主的授权、身份或原视频提及记录已变化")
    return captured


async def verify_owner_share(browsing, row, character, *, automatic=False):
    captured = validate_owner_share(browsing, row, character, automatic=automatic)
    if captured and await read_comment_identity(browsing, captured["uid"]) != captured:
        raise ValueError("公开提及对象资料已变化，须重新核对")
    validate_owner_share(browsing, row, character, automatic=automatic)
