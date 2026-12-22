"""Read-only projections used by both the conversation and task tools."""

import datetime as dt
import json
import re
from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from ....core.models import StrictModel, content_hash
from ....core.store import dump
from ....operations.facade import comment_href, day_window
from ...tasks.delivery import watch_answer as watch_answer
from . import operator_facts


def period(browsing, day=None):
    current = operator_facts.now(browsing)
    if day in (None, "today"):
        day = current.date()
    elif day == "yesterday":
        day = current.date() - dt.timedelta(days=1)
    return {"timezone": current.tzinfo.key, **day_window(
        current.tzinfo.key, dt.datetime.combine(day, dt.time(), tzinfo=current.tzinfo).timestamp(),
    )}

LOOKUP_TOOL = "workshop_lookup"
LOOKUP_DESCRIPTION = (
    "按对象检索历史记录。video 查已读视频和片段；"
    "comment 查公开评论；dynamic 查动态草稿和平台记录。"
    "day 是业务日，查今天填 today；不指定日期则查跨日材料。"
    "terms 从当前要求或讨论的标题、对象和原话提取，优先用具体名称。"
)
_BV = re.compile(r"BV[0-9A-Za-z]{10}")


class WorkshopLookup(StrictModel):
    collection: Literal["watch_count", "video", "comment", "dynamic"]
    day: Literal["today", "yesterday"] | dt.date | None = None
    terms: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]] = Field(
        default_factory=list, max_length=4,
    )
    # Identity is supplied by a verified conversation reference, or used as
    # an exact scoped filter by a task. It carries no access authority.
    identity: str | None = Field(default=None, max_length=140)
    part: int | None = Field(default=None, ge=1)
    seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)



def viewing(store, account, character, window, rows=None):
    if not account or not character:
        return window | {"available": False}
    history = store.watch_history
    return history.summary(window, rows if rows is not None else history.day(account, character, window))


def _terms(args):
    return dump(list(dict.fromkeys(term.casefold() for term in args.terms)))


def _segments(body, args, bvid):
    pages = {str(part["cid"]): index for index, part in enumerate(body["metadata"].get("parts", []), 1)}
    segments = []
    for part in body.get("parts", []):
        number = pages.get(str(part.get("cid")))
        if not number or args.part not in (None, number):
            continue
        kind = "visual" if part.get("visual") else "transcript" if part.get("asr") else "subtitle"
        for segment in part.get("segments", []):
            if not isinstance(segment.get("text"), str) or not segment["text"].strip():
                continue
            start = segment.get("start") or 0
            if not isinstance(start, (int, float)) or start < 0:
                continue
            end = segment.get("end")
            if not isinstance(end, (int, float)):
                end = start
            if args.seconds is not None and not start <= args.seconds <= end:
                continue
            score = sum(term.casefold() in segment["text"].casefold() for term in args.terms)
            entry = {"kind": kind, "text": segment["text"][:320], "part": number, "start": start, "end": end,
                     "href": f"https://www.bilibili.com/video/{bvid}?p={number}&t={int(start)}"}
            segments.append((score, entry))
    segments.sort(key=lambda item: (-item[0], item[1]["part"], item[1]["start"]))
    return [entry for _, entry in segments[:3]]


def _videos(store, account, character, args, versions):
    day_ids = dump(sorted(versions)) if versions is not None else None
    items = []
    for row in store.watch_history.search(account, character, identity=args.identity, day_ids=day_ids, terms=args.terms, versions=versions):
        body = row["material"]
        bvid = row["bvid"]
        if not _BV.fullmatch(bvid) or body.get("metadata", {}).get("bvid") != bvid:
            continue
        entries = _segments(body, args, bvid)
        title = str(body["metadata"].get("title") or bvid)
        items.append({"kind": "watched_video", "identity": bvid, "title": title,
                      "revision": row["updated_at"], "state": row["read_state"], "entries": entries,
                      "author": body["metadata"].get("owner"),
                      "href": f"https://www.bilibili.com/video/{bvid}"})
    return items


def _comments(store, account, character, args, window):
    with store.read_snapshot():
        return _read_comments(store, account, character, args, window)


def _read_comments(store, account, character, args, window):
    history = getattr(store, "watch_history", None)
    archived = history.archived_comment_ids(account, character, window) if window.get("day") and history else ()
    rows = store.all(
        "WITH scoped AS MATERIALIZED (SELECT resource,root_id,comment_id,text,author_name,author_uid,"
        "COALESCE((SELECT MAX(observed_at) FROM browsing_comment_observations o "
        "WHERE o.account_id=browsing_comment_timeline.account_id AND o.character_id=browsing_comment_timeline.character_id "
        "AND o.resource=browsing_comment_timeline.resource AND o.root_id=browsing_comment_timeline.root_id "
        "AND o.comment_id=browsing_comment_timeline.comment_id),created_at) AS updated_at,"
        "'comment:'||resource||':'||root_id||':'||comment_id AS identity FROM browsing_comment_timeline "
        "WHERE account_id=? AND character_id=? AND text<>'' AND (? IS NULL OR EXISTS ("
        " SELECT 1 FROM browsing_comment_observations o WHERE o.account_id=browsing_comment_timeline.account_id "
        " AND o.character_id=browsing_comment_timeline.character_id AND o.resource=browsing_comment_timeline.resource "
        " AND o.root_id=browsing_comment_timeline.root_id AND o.comment_id=browsing_comment_timeline.comment_id "
        " AND o.observed_at>=? AND o.observed_at<?) OR "
        " 'comment:'||resource||':'||root_id||':'||comment_id IN (SELECT value FROM json_each(?)))) "
        "SELECT *, (SELECT COUNT(*) FROM json_each(?) WHERE instr(lower(text||' '||COALESCE(author_name,'')),value)>0) hits "
        "FROM scoped WHERE (? IS NULL OR identity=?) AND (json_array_length(?)=0 OR hits>0) "
        "ORDER BY hits DESC,updated_at DESC,identity LIMIT 6",
        (account, character, window.get("day"), window.get("start_at"), window.get("next_at"),
         json.dumps(list(archived)), _terms(args), args.identity, args.identity, _terms(args)),
    )
    return [{"kind": "public_comment", "identity": row["identity"], "title": row["author_name"] or "评论",
             "revision": row["updated_at"], "state": "read", "href": href,
             "entries": [{"kind": "comment", "href": href, "text": row["text"][:420], "author": row["author_name"],
                          "uid": row["author_uid"]}]} for row in rows
            if (href := comment_href(row["resource"], row["comment_id"]))]


def _dynamics(store, scope, args, window):
    rows = store.all(
        "SELECT id,content,status,receipt,updated_at,(SELECT COUNT(*) FROM json_each(?) "
        "WHERE instr(lower(content), value)>0) AS hits FROM dynamic_posts "
        "WHERE account_id=? AND character_id=? AND character_version=? AND (? IS NULL OR id=?) "
        "AND (? IS NULL OR CASE WHEN status='published' THEN published_at ELSE created_at END>=? "
        "AND CASE WHEN status='published' THEN published_at ELSE created_at END<?) "
        "AND (json_array_length(?)=0 OR hits>0) ORDER BY hits DESC,updated_at DESC,id DESC LIMIT 6",
        (_terms(args), *scope[:3], args.identity, args.identity, window.get("day"),
         window.get("start_at"), window.get("next_at"), _terms(args)),
    )
    items = []
    for row in rows:
        receipt = json.loads(row["receipt"] or "{}") or {}
        remote = str(receipt.get("dynamic_id") or receipt.get("dynamic_id_str") or receipt.get("id_str") or "")
        confirmed = row["status"] == "published" and re.fullmatch(r"[1-9][0-9]{0,19}", remote)
        href = f"https://www.bilibili.com/opus/{remote}" if confirmed else None
        if href is None and row["status"] == "published":
            state = "publish_uncertain"
        else:
            state = row["status"]
        items.append({"kind": "dynamic_post", "identity": str(row["id"]), "title": f"动态 #{row['id']}",
                      "revision": row["updated_at"], "state": state, "href": href,
                      "platform_id": remote if confirmed else None,
                      "entries": [{"kind": "dynamic", "text": (row["content"] or "")[:420], "href": href}]})
    return items


def lookup(browsing, scope, args):
    account, character = scope[:2]
    if not account:
        return {"state": "unavailable", "items": [], "reason": "观看与运营记录需要已核验的运营账号。"}
    store = browsing.store
    window = period(browsing, args.day) if args.day or args.collection == "watch_count" else {}
    watches = store.watch_history.day(account, character, window) if window and args.collection in {"watch_count", "video"} else None
    versions = store.watch_history.day_versions(watches) if watches is not None else None
    if args.collection == "watch_count":
        values = viewing(store, account, character, window, watches)
        return {"state": "ok", "metrics": values, "items": []}
    elif args.collection == "video":
        items = _videos(store, account, character, args, versions)
    elif args.collection == "comment":
        items = _comments(store, account, character, args, window)
    else:
        items = _dynamics(store, scope, args, window)
    for item in items:
        item["source_version"] = content_hash(item)
    result = {"state": "ok" if items else "empty", "items": items,
              "day": window.get("day"), "timezone": window.get("timezone")}
    return result



def present(items, reply):
    sections, sources = [], []
    states = {"published": "已发布", "pending_review": "待审核", "approved": "已审核",
              "publishing": "正在提交", "publish_uncertain": "待核对回执", "rejected": "已退回",
              "draft": "草稿", "failed": "发布失败"}
    for index, item in enumerate(items):
        entries = item["entries"]
        if item["kind"] == "dynamic_post":
            section = item["title"] + " · " + states.get(item["state"], "已保存")
            if item["platform_id"]:
                section += " · 平台编号 " + item["platform_id"]
            if entries and entries[0]["text"]:
                section += "\n" + entries[0]["text"]
        else:
            section = label(item)
            if index == 0 and reply:
                section = reply + "\n" + section
            if entries and entries[0].get("text"):
                section += "\n「" + entries[0]["text"] + "」"
            if not entries and item["kind"] == "watched_video":
                section += " · 记录里暂时没有对应的片段"
        sections.append(section)
        sources.append({"title": item["title"], "entries": entries or (
            [{"kind": "video", "href": item["href"], "text": item["title"]}] if item["href"] else []
        )})
    return sections, sources


def label(item):
    if item["kind"] == "watched_video":
        return " · ".join(filter(None, (item["title"], item.get("author"), item["identity"])))
    return item["title"]
