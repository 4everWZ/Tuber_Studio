"""Public speaker bindings and the model-only projection of native mentions."""

import inspect
import re
from copy import deepcopy

from ...core.identity import resolve_actor_identity
from ...persona.context.branch_helpers import sanitize_relationship

RESPONSE_ACTOR_INSTRUCTION = (
    "self_actor 是你的账号，reply_target 是当前发言人，addressed_to 表示原话指向谁。"
    "channel_ownership 只说明作品归属，self_channel 是本账号投稿，other_creator 是他人投稿。"
    "公开场合只谈适合公开的事。"
)


def _lookup_social_relation(social_lookup, account_id: str, uid: str) -> dict | None:
    if not uid or social_lookup is None:
        return None
    if isinstance(social_lookup, dict):
        return social_lookup.get(uid)
    if callable(social_lookup):
        try:
            params = inspect.signature(social_lookup).parameters
            if len(params) == 1:
                return social_lookup(uid)
            return social_lookup(account_id, uid)
        except (TypeError, ValueError):
            return social_lookup(uid)
    return None


def _lookup_relationship_view(relationship_lookup, uid: str, default_view=None) -> dict | None:
    if isinstance(default_view, dict) and default_view:
        return default_view
    if not uid or relationship_lookup is None:
        return None
    if isinstance(relationship_lookup, dict):
        return relationship_lookup.get(uid)
    if callable(relationship_lookup):
        return relationship_lookup(uid)
    return None


def bind_response_actors(
    data,
    self_actor,
    *,
    character=None,
    social_lookup=None,
    relationship_lookup=None,
    trusted_uids=(),
):
    """Describe actors without changing original source/citation identities."""
    result = deepcopy(data)
    result["self_actor"] = deepcopy(self_actor)
    own_uid = str(self_actor.get("account_uid") or "")
    platform = str(self_actor.get("platform") or "bilibili")
    resolved_character = character
    if resolved_character is None and isinstance(self_actor.get("bilibili_owner"), dict):
        resolved_character = {
            "bilibili_owner": self_actor["bilibili_owner"],
            "owner_address": self_actor.get("owner_address"),
        }

    speaker_identities: dict[str, dict] = {}

    def resolve_uid(uid, *, rel_view=None):
        uid_str = str(uid or "").strip()
        if not uid_str:
            return resolve_actor_identity(
                platform,
                None,
                character=resolved_character,
                self_uid=own_uid or None,
                trusted_uids=trusted_uids,
            )
        if uid_str in speaker_identities and not rel_view:
            return speaker_identities[uid_str]
        social_rel = _lookup_social_relation(social_lookup, own_uid, uid_str)
        resolved_rel = _lookup_relationship_view(relationship_lookup, uid_str, rel_view)
        ident = resolve_actor_identity(
            platform,
            uid_str,
            character=resolved_character,
            self_uid=own_uid or None,
            social_relation=social_rel,
            relationship_view=resolved_rel,
            trusted_uids=trusted_uids,
        )
        speaker_identities[uid_str] = ident
        return ident

    def relation(uid):
        uid = str(uid or "")
        return "unknown" if not uid or not own_uid else "self" if uid == own_uid else "other"

    ownership_rel = "unknown"
    for key in ("video_source", "dynamic_source"):
        if isinstance(result.get(key), dict):
            source = result[key]
            rel = relation(source.get("owner_uid"))
            source["uploader_relation_to_self"] = rel
            if source.get("owner_uid"):
                resolve_uid(source.get("owner_uid"))
            if ownership_rel == "unknown":
                ownership_rel = rel

    channel_ownership = (
        "self_channel"
        if ownership_rel == "self"
        else "other_creator"
        if ownership_rel == "other"
        else "unknown"
    )
    result["channel_ownership"] = channel_ownership

    raw_aliases = (
        self_actor.get("aliases")
        or self_actor.get("character_aliases")
        or (resolved_character.get("aliases") if isinstance(resolved_character, dict) else None)
        or ()
    )
    clean_aliases = list(
        dict.fromkeys(
            str(alias).strip()
            for alias in raw_aliases
            if isinstance(alias, str) and str(alias).strip()
        )
    )
    self_account_role = {
        "uid": own_uid or None,
        "name": self_actor.get("account_display_name") or self_actor.get("character_name") or "",
        "role": "你自己（当前账号）",
    }
    if clean_aliases:
        self_account_role["aliases"] = clean_aliases

    thread = result.get("thread")
    roles = {
        "self_account": self_account_role,
        "channel_ownership": channel_ownership,
    }
    if isinstance(result.get("video_source"), dict):
        video = result["video_source"]
        roles["video_author"] = {
            "uid": str(video.get("owner_uid") or "") or None,
            "name": video.get("owner") or "",
            "is_self": video.get("uploader_relation_to_self") == "self",
        }
    if not isinstance(thread, dict):
        result["actor_roles"] = roles
        if speaker_identities:
            result["speaker_identities"] = speaker_identities
        return result
    target = thread.get("target") or {}
    if thread.get("resource_type") == "article" and thread.get("public_text"):
        result["article_context"] = {"article_id": target["oid"], "text": thread["public_text"], "coverage": thread.get("article_coverage")}
    if thread.get("resource_type") == "dynamic" and not target.get("bvid") and not result.get("dynamic_evidence"):
        if text := thread.get("public_text"):
            result["dynamic_context"] = {"dynamic_id": target.get("dynamic_id"), "text": text}
    source = thread.get("source") or {}
    addressing = thread.setdefault("addressing", {})
    addressing["source_relation_to_self"] = relation(source.get("author_uid"))
    addressed = {}

    def add(uid, name, basis):
        uid = str(uid or "")
        if not uid:
            return
        actor = addressed.setdefault(
            uid, {"uid": uid, "name": name or None, "relation_to_self": relation(uid), "basis": []}
        )
        if not actor["name"] and name:
            actor["name"] = name
        if basis not in actor["basis"]:
            actor["basis"].append(basis)

    mentions = addressing.get("source_mentions") or []
    for mention in mentions:
        if isinstance(mention, dict):
            add(mention.get("uid"), mention.get("name"), "mention")
    parent = thread.get("parent") or {}
    if parent and str(parent.get("comment_id") or "") != str(source.get("comment_id") or ""):
        add(parent.get("author_uid"), parent.get("author_name") or parent.get("display_name"), "reply_parent")
    known_names = {
        str(a.get("name") or "").strip().casefold()
        for a in addressed.values()
        if str(a.get("name") or "").strip()
    }
    self_display = str(self_actor.get("account_display_name") or "").strip().casefold()
    source_text = str(source.get("text") or "")
    for match in re.finditer(r"(?:^|[\s，,。！？!?:：；;(（\[【])@([A-Za-z0-9_\-\u4e00-\u9fff·]{1,40})", source_text):
        handle = match.group(1).strip()
        lowered = handle.casefold()
        if not handle or lowered in known_names or (self_display and lowered == self_display):
            continue
        key = f"plain:{lowered}"
        actor = addressed.setdefault(
            key, {"uid": None, "name": handle, "relation_to_self": "other", "basis": []}
        )
        if "plain_mention" not in actor["basis"]:
            actor["basis"].append("plain_mention")
        known_names.add(lowered)
    addressing["addressed_to"] = list(addressed.values())
    is_explicitly_mentioned = any(
        a.get("relation_to_self") == "self" and "mention" in a.get("basis", [])
        for a in addressed.values()
    )
    is_reply_to_self = any(
        a.get("relation_to_self") == "self" and "reply_parent" in a.get("basis", [])
        for a in addressed.values()
    )
    has_third_party = any(a.get("relation_to_self") == "other" for a in addressed.values())
    mentions_other = any(
        a["relation_to_self"] == "other" and ("mention" in a["basis"] or "plain_mention" in a["basis"])
        for a in addressed.values()
    )
    has_any_mention = bool(mentions) or any("plain_mention" in a.get("basis", []) for a in addressed.values())
    addressing["is_explicitly_mentioned"] = is_explicitly_mentioned
    addressing["is_reply_to_self"] = is_reply_to_self
    addressing["has_third_party_mention"] = has_third_party
    addressing["conversation_nature"] = (
        "direct_interaction_with_self"
        if (is_explicitly_mentioned or (is_reply_to_self and not has_any_mention))
        else "third_party_dialogue"
        if (mentions_other if has_any_mention else has_third_party)
        else "general_public_comment"
    )
    addressing.pop("owner_summon", None)
    if source:
        speaker_rel = result.get("confirmed_relationship") or thread.get("confirmed_relationship")
        speaker_identity = resolve_uid(source.get("author_uid"), rel_view=speaker_rel)
        if is_explicitly_mentioned and speaker_identity.get("is_owner"):
            addressing["owner_summon"] = True
            addressing["conversation_nature"] = "direct_interaction_with_self"
        result["actor_identity"] = speaker_identity
        result["reply_target"] = deepcopy(source) | {
            "relation_to_self": relation(source.get("author_uid")),
            "addressed_to": deepcopy(addressing["addressed_to"]),
            "actor_identity": speaker_identity,
        }
        if speaker_identity["is_owner"]:
            result["reply_target"]["verified_role"] = "与你搭档的绑定号主"
        else:
            result["reply_target"].pop("verified_role", None)
        roles["current_speaker"] = {
            "uid": str(source.get("author_uid") or "") or None,
            "name": source.get("author_name") or source.get("display_name") or "",
            "is_self": relation(source.get("author_uid")) == "self",
        }
    if parent and str(parent.get("comment_id") or "") != str(source.get("comment_id") or ""):
        if parent.get("author_uid"):
            resolve_uid(parent.get("author_uid"))
        roles["replying_to"] = {
            "comment_id": str(parent.get("comment_id") or "") or None,
            "uid": str(parent.get("author_uid") or "") or None,
            "name": parent.get("author_name") or parent.get("display_name") or "",
            "is_self": relation(parent.get("author_uid")) == "self",
        }
    result["actor_roles"] = roles
    for key in ("root", "parent"):
        if isinstance(thread.get(key), dict):
            thread[key]["relation_to_self"] = relation(thread[key].get("author_uid"))
            if thread[key].get("author_uid"):
                resolve_uid(thread[key].get("author_uid"))
    for key in ("timeline", "items"):
        for item in thread.get(key, []):
            if isinstance(item, dict):
                uid = item.get("author_uid") or item.get("platform_user_id") or item.get("user_id")
                item["relation_to_self"] = relation(uid)
                if uid:
                    resolve_uid(uid)
    if speaker_identities:
        result["speaker_identities"] = speaker_identities
    return result


def partner_invitation(thread):
    """Only the current sender's verified mention can carry partner attention."""
    address = thread.get("addressing") or {}
    return address.get("owner_summon") is True and address.get("is_explicitly_mentioned") is True


def project_comment_context(bound, *, native=False):
    """Keep delivery, public recall and interpersonal evidence distinct in both transports."""
    thread = bound.get("thread") or {}
    source = thread.get("source") or {}
    if not source:
        return bound
    presentation = _separate_mention(bound, native=native)
    floor = dict(presentation["thread"])
    address = dict(floor.get("addressing") or {})
    address.pop("owner_summon", None)  # Routing metadata does not describe a motive.
    if "addressing" in floor:
        floor["addressing"] = address
    relation = floor.get("confirmed_relationship")
    if relation:
        floor["confirmed_relationship"] = sanitize_relationship(relation, include_profile=False)
    interaction = dict(floor.get("interaction") or {})
    # Other conversations still participate in backend duplicate checks.
    points = interaction.get("spoken_points") or []
    if points:
        interaction["spoken_points"] = [point for point in points if point.get("scope") != "other_work"]
    if interaction:
        floor["interaction"] = interaction

    if not address and not floor.get("work_invitation"):
        return presentation | {"thread": floor}

    # Only verified ancestry can establish prior exchanges.
    timeline = {
        str(item["comment_id"]): item for item in floor.get("timeline") or ()
        if isinstance(item, dict) and item.get("comment_id")
    }
    uid = str(source.get("author_uid") or "")
    current = str(source.get("comment_id") or "")
    previous = []
    visited = {current}
    cursor = address.get("source_parent_comment_id") if address.get("source_parent_verified") is True else None
    while cursor and str(cursor) in timeline and str(cursor) not in visited:
        key = str(cursor)
        visited.add(key)
        item = timeline[key]
        if uid and str(item.get("author_uid") or "") == uid:
            previous.append(key)
        cursor = item.get("parent_comment_id") if item.get("parent_verified") is True else None
    # Keep the root as public context, even when the chain is incomplete.
    for root in (address.get("source_root_comment_id"), (floor.get("root") or {}).get("comment_id"),
                 (floor.get("target") or {}).get("root")):
        if root:
            visited.add(str(root))
    visited.update(str(item.get("comment_id")) for item in floor.get("grouped_comments") or ())
    for name in ("timeline", "items"):
        if name in floor:
            floor[name] = [item for item in floor[name] or () if str(item.get("comment_id")) in visited]
    floor["exchange"] = {
        "earlier_turns_by_speaker": previous[::-1],
        "reply_to_account": bool(address.get("is_reply_to_self") and address.get("source_parent_verified") is True),
        "shared_work": bool(floor.get("work_invitation")),
    }
    if partner_invitation(thread) and (bound.get("actor_identity") or {}).get("is_owner"):
        floor["exchange"]["personal_invitation"] = (
            "搭档主动叫你一起看，优先考虑把你在意的细节、感受或不同意见告诉对方。"
            "一起看本身就有意义，不必有新知识，也可以安静看完。"
        )
    return presentation | {"thread": floor}


def _separate_mention(bound, *, native):
    """Separate a verified standalone mention from prose, leaving citation data intact."""
    thread = bound.get("thread") or {}
    addressing = thread.get("addressing") or {}
    uid = str((bound.get("self_actor") or {}).get("account_uid") or "")
    source = thread.get("source") or {}
    raw = str(source.get("text") or "").strip()
    if not uid or not thread.get("work_invitation") or not source.get("comment_id"):
        return bound
    if not any(
        isinstance(m, dict) and str(m.get("uid")) == uid and m.get("name")
        and raw == "@" + str(m["name"]).strip()
        for m in addressing.get("source_mentions") or ()
    ):
        return bound
    presentation = deepcopy(bound)
    floor = presentation["thread"]
    floor["mention_only"] = True
    rows = [presentation.get("reply_target"), floor.get("source"), floor.get("root"), floor.get("parent")]
    for key in ("timeline", "items", "grouped_comments", "comments"):
        rows.extend(floor.get(key) or [])
    for item in rows:
        if isinstance(item, dict) and str(item.get("comment_id")) == str(source["comment_id"]):
            for key in ("text", "content"):
                if str(item.get(key) or "").strip() == raw:
                    item[key] = "【仅提及本账号，无附言】" if native else ""
            item.pop("mentions", None)
    if native:
        # Imported comments may bind the same actors again after projection.
        floor["addressing"]["source_mentions"] = [
            {"uid": m["uid"]} for m in addressing.get("source_mentions") or () if isinstance(m, dict) and m.get("uid")
        ]
    else:
        floor["addressing"].pop("source_mentions", None)
    for container in (floor["addressing"], presentation.get("reply_target") or {}):
        for actor in container.get("addressed_to") or ():
            if actor.get("relation_to_self") == "self":
                actor.pop("name", None)
    return presentation
