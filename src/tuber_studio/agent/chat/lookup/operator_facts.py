"""Source-backed facts for the operator's conversation."""

from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from ....operations.facade import (
    CORRECTED_VIDEOS,
    activity,
    business_timezone,
    comment_href,
    comment_thread,
    corrected_caption,
    history_scope,
    material_excerpt_state,
)


def now(browsing):
    return datetime.now(ZoneInfo(business_timezone(browsing)))


def schedule_end_action(item):
    if item.get("end_behavior") == "inbox_only":
        return "继续按基础设置运营，仅保留收件响应"
    return "继续按基础设置运营" if item.get("stop_on_end") is False else "自动停止"


def schedule_listing(items):
    lines = []
    for idx, item in enumerate(items, 1):
        if item["status"] == "active":
            detail = f"进行中，将于 {item['end_local_display']} {schedule_end_action(item)}"
        else:
            if item["kind"] == "daily_window":
                days = "、".join(item["weekday_labels"]) or "每天"
                detail = f"{days} {item['start_time']}–{item['end_time']}"
            else:
                detail = f"{item['start_local_display']} 到 {item['end_local_display']}"
            if item.get("stop_on_end") is False:
                detail += f"，到期后{schedule_end_action(item)}"
        if item.get("status") == "paused":
            detail = "已暂停，" + detail
        lines.append(f"{idx}. {item['label']}（{detail}，{item['timezone']}） {item['id']}")
    return "\n".join(lines)


def _excerpt(browsing, account, character, bvid, *, match=None, related_text=None):
    progress, priority = material_excerpt_state(browsing, account, character, bvid)
    material = (priority or {}).get("material") or (progress or {}).get("material") or {}
    pages = {str(part["cid"]): part.get("page", index)
             for index, part in enumerate(material.get("metadata", {}).get("parts", []), 1)}
    for part in material.get("parts", []):
        if part.get("asr") or (match and part.get("visual")):
            continue
        for segment in part.get("segments", []):
            if text := segment.get("text"):
                number = pages.get(str(part.get("cid")))
                if not number:
                    continue
                start = segment.get("start") or 0
                if match and (match["part"], match["start"], match["text"]) != (number, start, text):
                    continue
                evidence = segment if part.get("visual") else corrected_caption(bvid, part["cid"], segment)
                if related_text is not None and (
                    "original_text" not in evidence or evidence["text"] not in related_text
                ):
                    continue
                return {"text": evidence.get("text", text), "kind": "visual" if part.get("visual") else "subtitle",
                        "part": number, "start": start, "end": segment.get("end"),
                        "href": f"https://www.bilibili.com/video/{bvid}?p={number}&t={int(start)}",
                        **({"original_text": evidence["original_text"]} if "original_text" in evidence else {})}
    return None


def refresh_reply(browsing, event, timeline=None):
    anchor = event.get("thread")
    if not anchor:
        return event
    account, character, _ = history_scope(browsing)
    thread = timeline if timeline is not None else comment_thread(
        browsing.store, anchor["resource"], anchor["root_id"], account_id=account, character_id=character,
    )
    replies = [item for item in thread["comments"] if item["parent_comment_id"] == anchor["comment_id"]
               and item["publication"] in {"confirmed", "same_account", "owner_replied"}]
    if replies:
        item = max(replies, key=lambda reply: (reply["created_at"] or 0, int(reply["comment_id"])))
        state = {"confirmed": "confirmed", "same_account": "same_account_replied",
                 "owner_replied": "owner_replied"}[item["publication"]]
        return event | {"reply": {"state": state, "text": item["text"], "href": item["href"]}}
    return event


def daily_events(browsing, day):
    account, character, _ = history_scope(browsing)
    if not account:
        return []
    # Public browsing/comment sources only. Exclude drafts and outgoing/private material.
    items = activity(browsing, day=day, kind="public", paginate=False)["items"]
    by_thread = defaultdict(list)
    for comment in (item for item in items if item["kind"] == "comment"):
        context = comment.get("thread") or {}
        resource = context.get("resource") or comment.get("bvid")
        if resource and comment.get("source_text") and comment.get("source_href"):
            by_thread[resource, context.get("root_id") or comment["source_href"]].append(comment)
    metadata = {video["bvid"]: video for video in items if video["kind"] == "video"}
    linked_resources = {resource for resource, _ in by_thread}
    candidates = list(by_thread) + [(resource, None) for resource in metadata.keys() - linked_resources]
    excerpts = {}
    events = []
    for resource, root in candidates:
        bvid = None if resource.startswith("dynamic:") else resource
        video = metadata.get(resource, {})
        related = by_thread.get((resource, root), [])
        comment = min(related, key=lambda item: (
            item.get("comment_outcome") not in {"new_reply", "previous_reply", "same_account", "owner_replied"},
            item["status"] != "publish_uncertain", item["updated_at"], item["id"],
        ), default=None)
        if not comment and not video.get("watched"):
            continue
        source = None
        reply = None
        anchor = None
        timeline = None
        if comment:
            source = {"kind": "comment", "text": comment["source_text"], "author": comment.get("recipient_name"),
                      "uid": comment.get("recipient_uid"), "href": comment.get("source_href")}
            if context := comment.get("thread"):
                timeline = comment_thread(browsing.store, context["resource"], context["root_id"],
                                          account_id=account, character_id=character)
                matched = next((item for item in timeline["comments"] if item["href"] == source["href"]), None)
                if matched:
                    source.update(author=matched["author_name"] or source["author"], uid=matched["author_uid"] or source["uid"])
                comment_id = (matched or {}).get("comment_id") or comment.get("source_comment_id")
                if comment_id:
                    anchor = {"resource": context["resource"], "root_id": context["root_id"], "comment_id": comment_id}
            if comment.get("comment_outcome") == "new_reply" and comment.get("receipt"):
                reply = {"state": "confirmed", "text": comment["text"], "href": comment.get("sent_href")}
            elif comment["status"] == "publish_uncertain":
                reply = {"state": "uncertain"}
            elif state := {"previous_reply": "previously_replied", "owner_replied": "owner_replied",
                           "same_account": "same_account_replied"}.get(comment.get("comment_outcome")):
                reply = {"state": state, "text": comment.get("confirmed_reply_text") or comment.get("account_reply_text"),
                         "href": comment.get("sent_href")}
        if not source and bvid and bvid not in excerpts:
            excerpts[bvid] = _excerpt(browsing, account, character, bvid)
        material = None if source else excerpts.get(bvid)
        if not source and not material:
            continue
        href = comment_href(resource)
        event = {"bvid": bvid, "resource": resource, "root_id": root, "day": day,
                       "title": video.get("title") or bvid or "动态评论", "href": href, "source": source or material,
                       "material": material if source else None, "reply": reply, "thread": anchor,
                       "at": min(item["updated_at"] for item in related) if related else video["updated_at"]}
        events.append(refresh_reply(browsing, event, timeline))
    return sorted(events, key=lambda item: (
        -bool(item["reply"]), -bool(item["source"].get("href")), -bool(item["material"]),
        -item["at"], item["resource"], item["root_id"] or "",
    ))


def recent_events(browsing, *, limit=6):
    current = now(browsing)
    items = {}
    if history_scope(browsing)[0]:
        for offset in range(3):
            day = (current.date() - timedelta(days=offset)).isoformat()
            for event in daily_events(browsing, day):
                items.setdefault((event["resource"], event["root_id"]), event)
                if len(items) == limit:
                    break
            if len(items) == limit:
                break
    return {"day": current.date().isoformat(), "timezone": str(current.tzinfo), "items": list(items.values())}


def report_candidates(events, limit=6):
    """Choose one story per resource, with related comments available for context."""
    groups = {}
    for event in events:
        key = event.get("resource") or event["source"].get("href") or event["title"]
        group = groups.setdefault(key, [])
        if len(group) < 3:
            group.append(event)
    return list(groups.values())[:limit]


def event_sources(browsing, event, *, include_saved_material=False):
    """Keep original links and quotes outside the generated answer."""
    sources = [event["source"]]
    if include_saved_material and event.get("bvid"):
        material = event.get("material")
        if material is None and event["source"]["kind"] == "comment" and event["bvid"] in CORRECTED_VIDEOS:
            account, character, _ = history_scope(browsing)
            material = _excerpt(browsing, account, character, event["bvid"], related_text=event["source"]["text"])
        elif material and material["kind"] == "subtitle":
            account, character, _ = history_scope(browsing)
            current = _excerpt(browsing, account, character, event["bvid"], match=material)
            if current and current.get("original_text") == material["text"]:
                material = current
        if material:
            sources.append(material)
    if (reply := event.get("reply")) and reply.get("state"):
        sources.append(reply | {"kind": "reply"})
    return sources
