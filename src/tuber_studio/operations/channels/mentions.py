"""Bind an explicit public mention to both a Bilibili account and caption text."""

import json
import re

import httpx

from ...infra.platforms.bilibili.mentions import UID
from ..kernel.models import MENTION_REQUESTS

__all__ = [
    "MENTION_INSTRUCTION",
    "MENTION_REQUESTS",
    "bind_mentions",
    "detect_plain_mentions",
    "draft_mentions",
    "mention_participants",
    "mention_requests",
    "rebase_mentions",
    "retained_mentions",
    "revision_payload",
]

MENTION_INSTRUCTION = (
    "想真实 @ 某人时，在正文写 @昵称，在 mentions 填原样 label 和对方公开 UID 或准确昵称 account。"
    "只想叫名字时照常写，mentions 留空。"
)


def mention_requests(value):
    if not isinstance(value, list):
        raise ValueError("提及须为列表")
    normalized = []
    for item in value:
        if not isinstance(item, dict) or set(item) != {"label", "account"}:
            raise ValueError("提及须提供正文中的 @昵称和公开账号")
        label, account = item["label"], item["account"]
        if isinstance(label, str):
            stripped = label.strip()
            label = f"@{stripped}" if stripped and not stripped.startswith("@") else stripped
        if not (isinstance(label, str) and 2 <= len(label) <= 101 and label.startswith("@")
                and isinstance(account, str) and 1 <= len(account) <= 100):
            raise ValueError("提及须提供正文中的 @昵称和公开账号")
        normalized.append({"label": label, "account": account})
    return normalized


def _ranges(text, requests):
    end = 0
    for item in requests:
        label = item["label"]
        start = text.find(label, end)
        if start < 0:
            raise ValueError(f"正文中找不到 {label}")
        end = start + len(label)
        yield item, start, end


async def bind_mentions(adapter, text, requests, participants=()):
    """Resolve explicit selections only. Keep unresolved targets on the draft."""
    bound, pending, checked = [], [], {}
    requests = mention_requests(requests)
    if not isinstance(text, str):
        raise ValueError("正文须为字符串")
    try:
        placements = list(_ranges(text, requests))
    except ValueError:
        return [], requests
    for item, start, end in placements:
        account = item["account"]
        if account not in checked:
            candidates = {
                str(person["uid"]): person["name"] for person in participants
                if UID.fullmatch(str(person.get("uid"))) and person.get("name")
                and account in (str(person["uid"]), person["name"])
            }
            try:
                if not candidates and UID.fullmatch(account):
                    profile = await adapter.public_profile(account)
                    if str(profile["uid"]) == account and profile.get("name"):
                        candidates[account] = profile["name"]
                elif not candidates:
                    candidates.update(await adapter.mention_accounts(account))
            except (ValueError, httpx.HTTPError, AttributeError):
                pass
            checked[account] = candidates
        candidates = checked[account]
        if len(candidates) != 1:
            pending.append(item | ({"candidates": [{"uid": uid, "name": name} for uid, name in candidates.items()]}
                                   if candidates else {}))
            continue
        uid, name = next(iter(candidates.items()))
        if item["label"] != "@" + name:
            pending.append(item | {"candidates": [{"uid": uid, "name": name}]})
            continue
        bound.append({"start": start, "end": end, "uid": uid, "name": name})
    return bound, pending


def rebase_mentions(text, mentions):
    requests = [{"label": "@" + item["name"], "account": item["uid"]} for item in mentions]
    return [original | {"start": start, "end": end}
            for original, (_, start, end) in zip(mentions, _ranges(text, requests), strict=True)]


def retained_mentions(text, mentions):
    """A caption edit may keep or remove previous targets. New names are plain text."""
    retained = []
    for item in mentions:
        label = "@" + item["name"]
        occurrences = list(re.finditer(rf"{re.escape(label)}(?!\w)", text))
        if not occurrences:
            continue
        if len(occurrences) > 1:
            raise ValueError("改稿中同一个 @ 昵称出现多次，请重新确认提及位置")
        match = occurrences[0]
        retained.append(item | {"start": match.start(), "end": match.end()})
    return sorted(retained, key=lambda item: item["start"])


def revision_payload(payload, text):
    revised = payload | {"text": text}
    if payload.get("mentions"):
        revised["mentions"] = rebase_mentions(text, payload["mentions"])
    return revised


def draft_mentions(row):
    saved = row.get("target") or row.get("answer_check")
    if isinstance(saved, str):
        saved = json.loads(saved)
    return saved if isinstance(saved, dict) else {}


def mention_participants(thread, video=None):
    people = [thread.get(key) or {} for key in ("source", "root", "parent")]
    people.extend(thread.get("timeline") or [])
    people.extend(thread.get("grouped_comments") or [])
    participants = [{"uid": person.get("author_uid"), "name": person.get("author_name")} for person in people]
    if video:
        participants.append({"uid": video.get("owner_uid"), "name": video.get("owner")})
    return participants


def detect_plain_mentions(text, participants):
    """Extract @name mentions matching known participants in text appearance order."""
    if not isinstance(text, str) or not text:
        return []
    matches = []
    seen = set()
    for person in participants or ():
        if not isinstance(person, dict):
            continue
        name = str(person.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        for match in re.finditer(rf"@{re.escape(name)}(?=\s|$|[，。！？、；：,.!?;:])", text):
            # A display name is a lookup key, never a unique identity. The binder
            # retains ambiguous names for review and respects explicit UID selections.
            matches.append((match.start(), {"label": f"@{name}", "account": name}))
    matches.sort(key=lambda entry: entry[0])
    return [item for _, item in matches]
