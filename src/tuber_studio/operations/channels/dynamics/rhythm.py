"""Read the role's delivered cadence separately from its rolling safety ledger."""

import json
import re
import time
from collections import Counter

from ....core.errors import SendLimitReached
from ....core.expression import words
from ....persona.interaction import Interaction
from .dedup import check_quiet_gate


def _field(raw, field):
    try:
        return str((json.loads(raw or "{}") or {}).get(field) or "")
    except (ValueError, AttributeError):
        return ""


def _opening_reuse(rows):
    """Coarse opening repetition from verified captions, without exposing past prose."""
    openings = Counter()
    for row in rows:
        first_clause = re.split(r"[，,。！？；：\n!?;:]", row["content"] or "", maxsplit=1)[0]
        opening = words(first_clause)
        if len(opening) >= 5:
            openings[opening[:5]] += 1
    return {"sample": sum(openings.values()), "repeated": sum(count - 1 for count in openings.values())}


def rhythm(store, character_id, policy, *, account="", now=None, include_style=False):
    now = time.time() if now is None else now
    cutoff = now - 86400
    horizon = now - max(86400, policy["min_post_interval_seconds"])
    columns = "id,account_id,receipt,send_payload,attempted_at,status,published_at,sources,created_at"
    if include_style:
        columns += ",content"
    rows = store.all(
        f"SELECT {columns} FROM dynamic_posts WHERE character_id=? AND duplicate_of IS NULL AND "
        "(attempted_at>? OR published_at>? OR status='publishing') ORDER BY id",
        (character_id, horizon, horizon),
    )
    deliveries, attempts, mapped = {}, {}, {}
    # Receipt-bearing copies first. A legacy uncertain copy can carry the same
    # original token without its later reconciliation.
    rows.sort(key=lambda row: row["status"] != "published")
    for row in rows:
        token = _field(row["send_payload"], "token")
        remote = _field(row["receipt"], "dynamic_id")
        key = ("receipt", remote) if remote.isascii() and remote.isdecimal() and remote.strip("0") else ("token", token or row["id"])
        if token:
            key = mapped.setdefault(token, key)
        at = row["attempted_at"]
        if row["status"] == "published" and row["published_at"] and key[0] == "receipt":
            deliveries.setdefault(key, row)
            at = at or row["published_at"]
        if at:
            attempts.setdefault(key, at)
    account_count = 0
    for write in store.all(
        "SELECT account_id,character_id,token,started_at,resolved_status FROM operation_write_attempts "
        "WHERE channel='dynamics' AND (character_id=? OR account_id=?) AND (started_at>? OR resolved_status='sending')",
        (character_id, account, horizon),
    ):
        if account and write["account_id"] == account and write["started_at"] > cutoff:
            account_count += 1
        if write["character_id"] == character_id:
            key = mapped.get(write["token"], ("token", write["token"]))
            attempts.setdefault(key, write["started_at"])
            if write["resolved_status"] == "sending" and attempts[key] <= cutoff:
                attempts[key] = now  # Still occupied. Never infer a failed submission from age.
    recent = [row for row in deliveries.values() if row["published_at"] > cutoff]
    kinds = Counter()
    for row in recent:
        try:
            events = json.loads(row["sources"] or "[]")
            kinds.update({event.get("event_kind") or event["type"]
                          for s in events for event in (s.get("events") or [s])})
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
    ordered = sorted((at for at in attempts.values() if at > cutoff), reverse=True)
    last = max(attempts.values(), default=0)
    maximum = policy["max_posts_per_day"]
    blocks = []
    if last and (due := last + policy["min_post_interval_seconds"]) > now and policy["min_post_interval_seconds"]:
        blocks.append(("尚未达到角色动态最小发布间隔", due))
    if maximum and len(ordered) >= maximum:
        blocks.append(("角色已达到24小时动态发布上限", ordered[maximum - 1] + 86400))
    reason, due = max(blocks, key=lambda pair: pair[1], default=(None, None))
    return {
        "delivered_24h": len(recent), "attempts_24h": len(ordered), "account_attempts_24h": account_count,
        "last_delivery": max((row["published_at"] for row in recent), default=None),
        "delivered_hour": sum(row["published_at"] > now - 3600 for row in recent),
        "source_kinds": dict(kinds), "blocked_reason": reason, "reconsider_at": due,
        **({"opening_reuse": _opening_reuse(recent)} if include_style else {}),
    }


def editorial_context(service):
    char = service._character()
    account = getattr(service, "_source_account", lambda: "")()
    state = rhythm(service.store, char["id"], service.policy(), account=account, include_style=True)
    result = {
        k: state[k] for k in ("delivered_24h", "last_delivery", "delivered_hour", "source_kinds", "opening_reuse")
    }
    habits = (
        Interaction(service.store).ledger.habits(account, char["id"])
        if account and getattr(service.store, "db", None) is not None
        else {}
    )
    if habits:
        result["recent_style_counts"] = habits
    return result


def assert_quota(service, policy, *, autonomous=False):
    state = rhythm(service.store, service._character()["id"], policy)
    if state["blocked_reason"]:
        raise SendLimitReached(state["blocked_reason"], state["reconsider_at"])
    if autonomous:
        browsing = getattr(service.runtime, "browsing", None)
        tz = browsing.policy().get("business_timezone") if callable(getattr(browsing, "policy", None)) else None
        if gate := check_quiet_gate(policy, tz or "Asia/Shanghai"):
            raise SendLimitReached(gate["reason"], time.time() + gate["next_evaluation_seconds"])
