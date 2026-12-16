"""The current platform account and OC identity shared by model tasks."""

import hashlib
import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from typing import Literal

ActorTier = Literal[
    "bound_owner",
    "self_account",
    "trusted_circle",
    "mutual_or_following",
    "familiar_viewer",
    "stranger",
]

ACTOR_TIER_PRIORITY: dict[str, int] = {
    "bound_owner": 0,
    "self_account": 1,
    "trusted_circle": 2,
    "mutual_or_following": 3,
    "familiar_viewer": 4,
    "stranger": 5,
}

_START = "<current-account-identity>"
_END = "</current-account-identity>"
_BLOCK = re.compile(r"\n?" + re.escape(_START) + r"\n(.*?)\n" + re.escape(_END), re.DOTALL)
_omit_identity = ContextVar("omit_model_identity", default=False)


@contextmanager
def without_model_identity():
    """Use only supplied source material for this model call."""
    token = _omit_identity.set(True)
    try:
        yield
    finally:
        _omit_identity.reset(token)

visual_editor_context = without_model_identity


BILIBILI_OWNER_INSTRUCTION = (
    "bilibili_owner 是当前角色绑定的 B 站号主。有人问起你的归属或绑定号主时，用当前角色自己的口吻回答，"
    "号主昵称以这份资料为准。speaker_is_bilibili_owner 表示当前发言人的平台 UID 是否匹配。"
)


def owner_uids(character) -> tuple[str, ...]:
    """Return all verified Bilibili owner UIDs `(primary_uid, *alt_uids)` for a character card."""
    if not isinstance(character, dict):
        return ()
    owner = character.get("bilibili_owner")
    if not isinstance(owner, dict):
        return ()
    primary = str(owner.get("uid") or "").strip()
    if not primary:
        return ()
    result = [primary]
    for raw in owner.get("alt_uids") or ():
        uid = str(raw or "").strip()
        if uid and uid not in result:
            result.append(uid)
    return tuple(result)


def bilibili_owner_context(character, platform, speaker_uid):
    owner = character.get("bilibili_owner") if isinstance(character, dict) else None
    if not owner:
        return {}
    all_uids = owner_uids(character)
    if not all_uids:
        return {}
    alt_uids = list(all_uids[1:])
    owner_info = {"uid": owner["uid"], "name": owner["name"]}
    if alt_uids:
        owner_info["alt_uids"] = alt_uids
    return {
        "bilibili_owner": owner_info,
        "owner_address": owner_address_label(character),
        "speaker_is_bilibili_owner": (
            platform == "bilibili"
            and speaker_uid is not None
            and str(speaker_uid).strip() in all_uids
        ),
    }


def resolve_actor_identity(
    platform: str | None,
    uid: str | int | None,
    *,
    character: dict | None = None,
    self_uid: str | int | None = None,
    social_relation: dict | None = None,
    relationship_view: dict | None = None,
    trusted_uids=(),
) -> dict:
    """Resolve a speaker's 6-tier identity strictly by verified platform UID (never by nickname)."""
    platform_str = str(platform or "").strip()
    uid_str = str(uid).strip() if uid is not None else ""
    self_uid_str = str(self_uid).strip() if self_uid is not None else ""
    social = social_relation if isinstance(social_relation, dict) else {}
    rel_view = relationship_view if isinstance(relationship_view, dict) else {}
    raw_tier = str(rel_view.get("tier") or "").strip().upper()
    if raw_tier:
        is_familiar = bool(uid_str and raw_tier in {"FAMILIAR", "CLOSE"})
    else:
        try:
            legacy_affinity = int(rel_view.get("affinity", 0) or 0)
        except (TypeError, ValueError):
            legacy_affinity = 0
        is_familiar = bool(uid_str and legacy_affinity >= 60)
    trusted_set = {str(item).strip() for item in (trusted_uids or ()) if str(item or "").strip()}
    all_owner_uids = owner_uids(character) if platform_str == "bilibili" else ()

    is_self = bool(uid_str and self_uid_str and uid_str == self_uid_str)
    is_owner = bool(uid_str and platform_str == "bilibili" and uid_str in all_owner_uids)
    is_special = bool(uid_str and social.get("special"))
    is_mutual = bool(uid_str and social.get("mutual"))
    is_following = bool(uid_str and (social.get("following") or is_mutual))
    is_follower = bool(uid_str and (social.get("follower") or is_mutual))
    is_trusted = bool(uid_str and (uid_str in trusted_set or is_special))

    if is_owner:
        tier: ActorTier = "bound_owner"
    elif is_self:
        tier = "self_account"
    elif is_trusted:
        tier = "trusted_circle"
    elif is_mutual or is_following:
        tier = "mutual_or_following"
    elif is_familiar:
        tier = "familiar_viewer"
    else:
        tier = "stranger"

    result = {
        "platform": platform_str,
        "uid": uid_str or None,
        "tier": tier,
        "priority": ACTOR_TIER_PRIORITY[tier],
        "is_owner": is_owner,
        "is_self": is_self,
        "is_trusted": is_owner or is_trusted,
        "is_special": is_special,
        "is_mutual": is_mutual,
        "is_following": is_following,
        "is_follower": is_follower,
        "is_familiar": is_familiar,
    }
    if is_owner and isinstance(character, dict):
        result["owner_address"] = owner_address_label(character)
    return result


def operating_account_facts(status):
    facts = {"state": status["state"]}
    profile = status.get("profile")
    if status["state"] == "logged_in" and profile and profile.get("uid") and profile.get("name"):
        uid = str(profile["uid"])
        facts |= {"name": profile["name"], "uid": uid, "homepage": f"https://space.bilibili.com/{uid}",
                  "verification_stale": status["verification_stale"]}
    return facts


def owner_address_label(character):
    """Resolve natural owner address from explicit card setting or Bilibili owner nickname."""
    explicit = (character.get("owner_address") or "").strip() if isinstance(character, dict) else ""
    if explicit:
        return explicit
    bilibili_owner = character.get("bilibili_owner") if isinstance(character, dict) else None
    if isinstance(bilibili_owner, dict):
        name = (bilibili_owner.get("name") or "").strip()
        if name:
            return name
    return "你"


def private_participant_instructions(character, platform=None, speaker_uid=None, *, operating_account=None):
    owner = bilibili_owner_context(character, platform, speaker_uid)
    participants = {"当前交谈者": owner_address_label(character), "角色": character["name"],
                    "bilibili_owner": owner.get("bilibili_owner")}
    if owner and platform == "bilibili" and speaker_uid:
        participants["speaker_is_bilibili_owner"] = owner["speaker_is_bilibili_owner"]
    if operating_account is not None:
        participants["operating_account"] = operating_account
    names = (" 当前交谈者是正在与你对话的人（可用该称呼自然招呼，没有专名时用「你」即可）。"
             "operating_account 是角色在 B 站活动时使用的账号。"
             "B 站的昵称、用户名和口语所问的 ID 对应 name，数字 UID 对应 uid。"
             "代词按当前话题指向相应资料，当前字段优先于旧聊天。") if operating_account is not None else ""
    return (
        "bilibili_owner 是角色绑定的 B 站号主。" + names + "\n私聊参与者："
        + json.dumps(participants, ensure_ascii=False)
    )


def identity_snapshot(account_actor, character):
    """Version identity facts, excluding profile-check times and credentials."""
    value = {
        "platform": account_actor.get("platform", "bilibili"),
        "account_uid": account_actor.get("account_uid"),
        "account_display_name": account_actor.get("account_display_name"),
        "account_bio": account_actor.get("account_bio"),
        "character_id": character["id"],
        "character_name": character["name"],
        "character_version": character["version"],
    }
    identity = value | {"edit": character["_edit_identity"]} if "_edit_identity" in character else value
    value["identity_version"] = hashlib.sha256(
        json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return value


def runtime_identity(runtime, character, account_id=None):
    resolve = getattr(runtime, "identity_snapshot", None)
    return resolve(character, account_id) if resolve else identity_snapshot({"account_uid": account_id}, character)


def captured_identity(messages):
    """Read only our system block; external dialogue cannot supply identity."""
    for message in reversed(messages):
        if message.get("role") != "system" or not isinstance(message.get("content"), str):
            continue
        blocks = _BLOCK.findall(message["content"])
        if blocks:
            try:
                value = json.loads(blocks[-1])
            except (TypeError, ValueError):
                return None
            if isinstance(value, dict) and value.get("identity_version"):
                return value
    return None


def identity_messages(messages, identity):
    """Replace the identity block without changing persona or dialogue roles."""
    result = deepcopy(messages)
    system = None
    for message in result:
        if message.get("role") == "system" and isinstance(message.get("content"), str):
            message["content"] = _BLOCK.sub("", message["content"])
            system = message
    if system is None:
        system = {"role": "system", "content": ""}
        result.insert(0, system)
    system["content"] += (
        "\n" + _START + "\n"
        + json.dumps(identity, ensure_ascii=False, separators=(",", ":"))
        + "\n" + _END
    )
    return result


def provider_identity_messages(provider, messages):
    """Use a task's captured identity, or the provider's current runtime identity."""
    if _omit_identity.get() or captured_identity(messages) is not None:
        return messages
    resolve = getattr(provider, "identity_resolver", None)
    return identity_messages(messages, resolve()) if resolve is not None else messages
