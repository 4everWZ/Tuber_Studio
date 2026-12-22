"""Evidence-bound identities for main comments and their original-floor follow-ups."""

import json
import math
import unicodedata
from dataclasses import dataclass

from ...core.models import content_hash
from ...infra.platforms.bilibili.urls import COMMENT_ID
from .control import canonical_intent

TOPIC_INSTRUCTION = (
    "正文只写直接给观众看的评论。操作进度与结果由程序按回执记录，判断理由放在 topic.reason。"
    "想发主评时，在 topic 写明具体理由，并从本片已读材料中连续摘录一句作为 quote。"
    "和已有主评及续谈比较，首次或确实独立的新话题选 independent，previous_intent_id 填最近主评 ID，首次留空。"
    "同一件事的新细节选 supplement 并指向要续的原主评 ID。重复选 same，拿不准选 uncertain。"
)


def _normalized(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def _root_intent(row, bvid):
    return canonical_intent("bilibili", bvid, "top-level", row["character_id"])


def _rows(browsing, row, bvid):
    # Include old video-wide reservations even when their target lacks a BV field.
    legacy = _root_intent(row, bvid)
    return browsing.store.all(
        "SELECT i.id,i.kind,i.status,i.target,i.text,i.receipt,t.root_intent_id,t.topic_id "
        "FROM browsing_intents i LEFT JOIN browsing_comment_topics t ON t.intent_id=i.id "
        "WHERE i.account_id=? AND i.character_id=? AND (t.bvid=? OR (i.kind='top_level' AND "
        "(i.source_key=? OR CASE WHEN json_valid(i.target) THEN json_extract(i.target,'$.bvid') END=?))) "
        "ORDER BY i.kind='top_level' DESC, i.created_at DESC, i.rowid DESC",
        (row["account_id"], row["character_id"], bvid, legacy, bvid),
    )


def _object(raw):
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _wording(text, target):
    # Changing only the bound mention cannot turn a comment into a new observation.
    for mention in reversed(target.get("mentions") or []):
        if not isinstance(mention, dict):
            continue
        start, end = mention.get("start"), mention.get("end")
        if (type(start) is int and type(end) is int and 0 <= start < end <= len(text)
                and text[start:end] == "@" + str(mention.get("name", ""))):
            text = text[:start] + text[end:]
    return _normalized(text)


def _repeated(rows, target, text, *, exclude=None):
    wording = _wording(text, target)
    return any(
        record["id"] != exclude and _wording(record["text"] or "", _object(record["target"])) == wording
        for record in rows
    )


def _main_pending(browsing, row, bvid):
    # Legacy drafts can predate the account write ledger. Do not export another
    # character's draft or history to the current topic decision.
    return browsing.store.one(
        "SELECT 1 FROM browsing_intents WHERE account_id=? AND kind='top_level' "
        "AND status IN ('publishing','publish_uncertain') AND "
        "CASE WHEN json_valid(target) THEN json_extract(target,'$.bvid') END=? LIMIT 1",
        (row["account_id"], bvid),
    ) is not None or browsing.operations.reply_pending(row["account_id"], _root_intent(row, bvid))


def verify_topic_copy(browsing, row):
    """A replacement in manual review or recovery must still be distinct at admission."""
    target = row["target"]
    if row["kind"] == "top_level" and target.get("bvid") and _main_pending(browsing, row, target["bvid"]):
        raise ValueError("该视频的主评正在提交或待核对原回执，禁止重复发送")
    if row["kind"] == "top_level" and target.get("bvid") and _unattributed_roots(browsing, row, target["bvid"]):
        raise ValueError("该视频已观察到未关联角色回执的同账号主评，请先核对原楼")
    if target.get("topic") and target.get("bvid"):
        rows = _rows(browsing, row, target["bvid"])
        if _repeated(rows, target, row["text"], exclude=row["id"]):
            raise ValueError("该视频已有相同评论正文，请核对原话题")


def _history(rows, bvid):
    history = []
    for record in rows:
        target, receipt = _object(record["target"]), _object(record["receipt"])
        topic = target.get("topic") if isinstance(target.get("topic"), dict) else {}
        rpid = str(receipt.get("rpid") or "")
        if (record["status"] != "published" or not COMMENT_ID.fullmatch(rpid) or target.get("bvid") != bvid
                or receipt.get("code", 0) != 0 or (receipt.get("video_id") or bvid) != bvid):
            rpid = ""
        public = bool(rpid and not target.get("memory_audit"))
        anchor = topic.get("anchor")
        grounded = bool(
            public and record["topic_id"] and topic.get("quote") and isinstance(anchor, dict)
            and anchor.get("cid") and anchor.get("passage")
            and (record["kind"] != "top_level" or (
                record["root_intent_id"] == record["id"] and record["topic_id"] == content_hash(anchor)
            ))
        )
        history.append({
            "intent_id": record["id"], "kind": record["kind"], "status": record["status"], "rpid": rpid,
            "grounded": grounded,
            "text": record["text"] if public else "", "quote": topic.get("quote", "") if public else "",
        })
    return history


def _unattributed_roots(browsing, row, bvid, history=None):
    """A later page may no longer show a main comment we previously saw."""
    store = browsing.store
    if not store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='browsing_comment_timeline'"):
        return []
    account = str(row["account_id"])
    roots = store.all(
        "SELECT comment_id,text FROM browsing_comment_timeline WHERE account_id=? AND character_id=? "
        "AND resource=? AND author_uid=? AND root_id=comment_id AND parent_comment_id IS NULL "
        "ORDER BY created_at DESC,comment_id DESC",
        (account, row["character_id"], bvid, account),
    )
    if not roots:
        return []
    if history is None:
        history = _history(_rows(browsing, row, bvid), bvid)
    confirmed = {item["rpid"] for item in history if item["kind"] == "top_level"}
    return [root for root in roots if root["comment_id"] not in confirmed]


def topic_history(browsing, row, bvid):
    """Keep public account observations separate from receipt-backed character topics."""
    history = _history(_rows(browsing, row, bvid), bvid)
    for root in _unattributed_roots(browsing, row, bvid, history):
        history.append({
            "kind": "top_level", "status": "same_account", "grounded": False,
            "rpid": root["comment_id"], "text": root["text"], "intent_id": "", "quote": "",
        })
    return history


def can_consider_topic(history, context, account):
    if any(not item["grounded"] for item in history):
        return False
    known = {item["rpid"] for item in history if item["kind"] == "top_level"}
    return not any(
        str(item.get("platform_user_id") or item.get("user_id")) == str(account)
        and str(item.get("parent_comment_id") or "0") in {"0", str(item.get("comment_id"))}
        and str(item.get("comment_id")) not in known
        for item in (context or {}).get("items", [])
    )


def _anchor(segment):
    text = _normalized(segment["text"])
    if not text or not segment.get("cid"):
        return None
    result = {"cid": str(segment["cid"]), "passage": content_hash(text)}
    start, end = segment.get("start"), segment.get("end")
    if all(type(t) in (int, float) and math.isfinite(t) for t in (start, end)) and 0 <= start <= end:
        result.update(start=start, end=end)
    return result


def _overlap(first, second):
    if first["passage"] == second["passage"]:
        return True
    if first["cid"] != second["cid"]:
        return False
    if "start" not in first or "start" not in second:
        return True
    return (first["start"] == second["start"]
            or max(first["start"], second["start"]) < min(first["end"], second["end"]))


@dataclass(frozen=True)
class TopicPlan:
    kind: str
    source: str
    target: dict
    previous: list
    topic_id: str = ""
    root_intent_id: str = ""

    def unchanged(self, browsing, row):
        bvid = self.target["bvid"]
        return self.previous == _rows(browsing, row, bvid) and not _unattributed_roots(browsing, row, bvid)

    def link(self, db, identity):
        if self.topic_id:
            db.execute(
                "INSERT INTO browsing_comment_topics(intent_id,root_intent_id,topic_id,bvid) VALUES(?,?,?,?)",
                (identity, self.root_intent_id or identity, self.topic_id, self.target["bvid"]),
            )


def plan_topic(browsing, row, target, response, segments):
    """Bind a model judgement to immutable evidence. Never let wording alone open a second root."""
    bvid = target["bvid"]
    if _main_pending(browsing, row, bvid):
        return None
    rows = _rows(browsing, row, bvid)
    history = _history(rows, bvid)
    claim = getattr(response, "topic", None)
    if not can_consider_topic(history, None, row["account_id"]) or _unattributed_roots(browsing, row, bvid, history):
        return None
    if rows and not claim:
        return None
    if claim:
        quote = claim.quote.strip()
        if (claim.relation not in {"independent", "supplement"} or not claim.reason.strip()
                or not _normalized(quote)):
            return None
        matched = [s for s in segments if quote in s["text"] and (not claim.evidence_id or s["id"] == claim.evidence_id)]
        if len(matched) != 1 or not (anchor := _anchor(matched[0])):
            return None
        topic = claim.model_dump() | {"evidence_id": matched[0]["id"], "quote": quote, "anchor": anchor}
    elif len(segments) == 1 and (anchor := _anchor(segments[0])):
        # A legacy provider may leave no explicit topic on its first root.
        topic = {"evidence_id": segments[0]["id"], "quote": segments[0]["text"][:300], "anchor": anchor}
    else:
        # A first explicit assignment can be literal text without video material.
        # Such a receipt must never silently authorize another independent root.
        topic = {}
    target = target | {"topic": topic}
    if not rows:
        if claim and (claim.relation != "independent" or claim.previous_intent_id):
            return None
        return TopicPlan("top_level", "top-level", target, rows, content_hash(topic["anchor"]) if topic else "")
    if _repeated(rows, target, response.text):
        return None
    for record in rows:
        previous = _object(record["target"])
        old = previous["topic"]
        if (str(previous.get("oid")) != str(target["oid"]) or _overlap(old["anchor"], topic["anchor"])
                or _normalized(old["quote"]) == _normalized(topic["quote"])):
            return None
    if claim.relation == "supplement":
        original = next((item for item in history if item["kind"] == "top_level"
                         and item["intent_id"] == claim.previous_intent_id), None)
        if not original or not original["text"]:
            return None
        topic_id = next(record["topic_id"] for record in rows if record["id"] == original["intent_id"])
        parent = original["rpid"]
        return TopicPlan("reply_public", parent, target | {
            "root": parent, "parent": parent, "recipient": str(row["account_id"]),
            "resource_type": "video", "source_text": original["text"],
        }, rows, topic_id, original["intent_id"])
    if claim.previous_intent_id != history[0]["intent_id"]:
        return None
    topic_id = content_hash(topic["anchor"])
    return TopicPlan("top_level", "top-level:" + topic_id, target, rows, topic_id)


def verify_self_followup(browsing, row):
    """A self-addressed reply must still point at the confirmed root it was planned for."""
    target = row["target"]
    rows = _rows(browsing, row, target["bvid"])
    link = next((record for record in rows if record["id"] == row["id"]), None)
    if link and link["kind"] == "reply_public":
        for record, item in zip(rows, _history(rows, target["bvid"]), strict=True):
            if (item["kind"] == "top_level" and item["grounded"] and item["intent_id"] == link["root_intent_id"]
                    and record["topic_id"] == link["topic_id"] and item["rpid"] == target["parent"] == target["root"]
                    and item["text"] == target["source_text"] and _normalized(item["text"]) != _normalized(row["text"])):
                return
    raise ValueError("无法核实本人原楼和续谈依据，请重新审核")
