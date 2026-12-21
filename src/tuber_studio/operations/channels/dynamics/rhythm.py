"""Read the role's delivered cadence separately from its rolling safety ledger."""

import json
import re
import time
from collections import Counter

from ....core.errors import SendLimitReached
from ....core.expression import words
from ....persona.interaction import Interaction
from .dedup import check_quiet_gate

_STYLE_WINDOW_SECONDS = 7 * 86400
_STYLE_SAMPLE_LIMIT = 8
_CLAUSE_SPLIT_RE = re.compile(r"[，,。！？；：\n!?;:]+")
_SENTENCE_SPLIT_RE = re.compile(r"[。！？\n!?]+")
_INTERACTION_OPENING_RE = re.compile(
    r"^(?:评论区|楼里|刚刚?有人|刚才有人|有人|看到有人|有条评论|收到|聊到|回复里|留言里|被.{0,8}(?:问|夸|说|提醒))"
)
_CONSUMPTION_OPENING_RE = re.compile(
    r"^(?:刚|刚刚|刚才|今天|今晚|今早|昨晚|方才|顺手|随手|无意(?:间|中)?|不小心|正好|刚好|特意|又|刚巧)?"
    r"(?:刷到|蹲到|看到|看完|听完|听到|读完|读到|翻到|翻完|点开|打开|撞见|碰到|遇到|补完|重温|逛到|围观了|路过看到|看了|听了|刷了|读了)"
)
_SELF_STATE_OPENING_RE = re.compile(
    r"^(?:今天|今晚|今早|昨晚|刚刚|刚才|突然|忽然|差点|本来|其实|忙完|醒来|准备|打算|想起|想到|觉得|感觉|我)"
)
_PIVOT_CUE_RE = re.compile(
    r"(?:结果|不过|但是|但|却|原来|竟然|居然|反而|仔细|细看|细听|才发现|没想到|其实|难怪|倒是|好在|可惜)"
)
_CLOSING_PIVOT_RE = re.compile(
    r"^(?:结果|不过|但是|但|反而|好在|幸好|可惜|看来|果然|难怪|总之|算了|罢了|还是|还好)"
)
_CLOSING_PROMPT_RE = re.compile(r"(?:你们|大家|有没有|觉得呢|怎么看|是不是|对不对|猜猜)$")


def _field(raw, field):
    try:
        return str((json.loads(raw or "{}") or {}).get(field) or "")
    except (ValueError, AttributeError):
        return ""


def _has_private_lineage(row):
    for field in ("sources", "context_sources"):
        raw = row.get(field)
        if not raw:
            continue
        try:
            items = json.loads(raw) if isinstance(raw, str) else raw
        except (ValueError, TypeError):
            continue
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and (
                    item.get("type") == "daily_chat" or str(item.get("id") or "").startswith("daily-chat:")
                ):
                    return True
    return False


def _opening_reuse(rows):
    """Coarse opening repetition from verified captions, without exposing past prose."""
    openings = Counter()
    for row in rows:
        first_clause = re.split(r"[，,。！？；：\n!?;:]", row["content"] or "", maxsplit=1)[0]
        opening = words(first_clause)
        if len(opening) >= 5:
            openings[opening[:5]] += 1
    return {"sample": sum(openings.values()), "repeated": sum(count - 1 for count in openings.values())}


def classify_caption_structure(text: str) -> tuple[str, str, str] | None:
    """Extract closed-vocabulary discourse structure tags without retaining any words."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return None
    clauses = [part.strip() for part in _CLAUSE_SPLIT_RE.split(cleaned) if part.strip()]
    if not clauses:
        return None
    sentences = [part.strip() for part in _SENTENCE_SPLIT_RE.split(cleaned) if part.strip()]
    first = clauses[0]
    first_delim = cleaned[len(first) : len(first) + 1]
    if first_delim in {"?", "？"} or first.endswith(("?", "？")):
        opening = "question_hook"
    elif _INTERACTION_OPENING_RE.match(first):
        opening = "interaction_reference"
    elif _CONSUMPTION_OPENING_RE.match(first):
        opening = "consumption_report"
    elif _SELF_STATE_OPENING_RE.match(first):
        opening = "self_state"
    else:
        opening = "direct_observation"

    last = clauses[-1]
    if cleaned.endswith(("?", "？")) or _CLOSING_PROMPT_RE.search(last):
        closing = "audience_prompt"
    elif _CLOSING_PIVOT_RE.match(last):
        closing = "pivot_punchline"
    elif cleaned.endswith(("!", "！")):
        closing = "exclamation_verdict"
    else:
        closing = "plain_statement"

    rest = "".join(clauses[1:])
    has_pivot = bool(_PIVOT_CUE_RE.search(rest))
    if opening == "consumption_report":
        arc = "announce_recap_verdict" if len(clauses) >= 3 else "consumption_note"
    elif len(clauses) <= 2 and len(sentences) <= 1 and opening != "question_hook":
        arc = "single_beat"
    elif opening == "question_hook" or (closing == "audience_prompt" and len(sentences) <= 2):
        arc = "question_driven"
    elif opening == "direct_observation" and (has_pivot or len(clauses) >= 3):
        arc = "observation_to_reflection"
    else:
        arc = "narrative_sequence"
    return opening, arc, closing


def _streak(items: list) -> int:
    if not items:
        return 0
    head = items[0]
    count = 0
    for item in items:
        if item == head:
            count += 1
        else:
            break
    return count


def _style_patterns(rows):
    """Aggregate safe structural repetition counts from verified public deliveries."""
    ordered = sorted(
        (row for row in rows if not _has_private_lineage(row)),
        key=lambda row: (float(row["published_at"] or 0), int(row["id"] or 0)),
        reverse=True,
    )[:_STYLE_SAMPLE_LIMIT]
    skeletons = []
    for row in ordered:
        if structure := classify_caption_structure(row.get("content") or ""):
            skeletons.append(structure)
    openings = [item[0] for item in skeletons]
    arcs = [item[1] for item in skeletons]
    closings = [item[2] for item in skeletons]
    opening_counts = Counter(openings)
    arc_counts = Counter(arcs)
    closing_counts = Counter(closings)
    skeleton_counts = Counter(skeletons)
    return {
        "sample": len(skeletons),
        "repeated_structures": sum(count - 1 for count in skeleton_counts.values()),
        "repeated_openings": sum(count - 1 for count in opening_counts.values()),
        "repeated_closings": sum(count - 1 for count in closing_counts.values()),
        "consecutive_same_opening": _streak(openings),
        "consecutive_same_structure": _streak(skeletons),
        "opening_frames": dict(opening_counts),
        "discourse_arcs": dict(arc_counts),
        "closing_moves": dict(closing_counts),
    }


def _delivered_style_rows(store, character_id, *, now):
    rows = store.all(
        "SELECT id,receipt,sources,context_sources,content,published_at FROM dynamic_posts "
        "WHERE character_id=? AND duplicate_of IS NULL AND status='published' AND published_at>? "
        "ORDER BY published_at DESC, id DESC",
        (character_id, now - _STYLE_WINDOW_SECONDS),
    )
    deduped = {}
    for row in rows:
        remote = _field(row["receipt"], "dynamic_id")
        if remote.isascii() and remote.isdecimal() and remote.strip("0"):
            deduped.setdefault(remote, row)
    return list(deduped.values())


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
    style_rows = _delivered_style_rows(store, character_id, now=now) if include_style else ()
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
        **(
            {"opening_reuse": _opening_reuse(recent), "style_patterns": _style_patterns(style_rows)}
            if include_style
            else {}
        ),
    }


def editorial_context(service):
    char = service._character()
    account = getattr(service, "_source_account", lambda: "")()
    state = rhythm(service.store, char["id"], service.policy(), account=account, include_style=True)
    result = {
        k: state[k]
        for k in ("delivered_24h", "last_delivery", "delivered_hour", "source_kinds", "opening_reuse", "style_patterns")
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
