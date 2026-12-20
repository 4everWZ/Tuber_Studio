"""Message-ID cursors for the workbench, independent of input to the model."""

import json
from collections import defaultdict

from ...persona.interaction import Interaction


def _topic_ids(service, thread, grant, source):
    """Resolve explicit reply edges and confirmed topic links in the current grant."""
    rows = service.store.all(
        """SELECT id,direction,sender,wire_id,quote,reply_to FROM social_messages
        WHERE thread=? AND grant=? AND state NOT IN ('blocked','command','discarded')
        AND (direction='out' OR source_kind IN ('user','group')) ORDER BY rowid""",
        (thread["id"], grant),
    )
    wire, adjacent, inputs = {}, defaultdict(set), []
    for row in rows:
        key = row["id"]
        if row["direction"] == "in":
            inputs.append((key, row["sender"], row["wire_id"]))
        target = row["reply_to"] or wire.get(row["quote"])
        if target in adjacent:
            adjacent[target].add(key)
            adjacent[key].add(target)
        adjacent.setdefault(key, set())
        wire[row["wire_id"]] = key if row["wire_id"] not in wire else None
    if source not in adjacent:
        raise ValueError("话题来源已失效，请返回会话")
    links = Interaction(service.store).topic_links(
        channel=thread["channel"], account=service.scope()[0], character=service.runtime.character["id"],
        thread=thread["id"], sources=inputs,
    )
    first = {}
    for key, (topic, _) in links.items():
        if topic:
            target = first.setdefault(topic, key)
            adjacent[target].add(key)
            adjacent[key].add(target)
    todo, seen = {source}, set()
    while todo:
        key = todo.pop()
        seen.add(key)
        todo.update(adjacent[key] - seen)
    return seen


_MESSAGES = """
    SELECT m.*,s.nonce,s.stamp,
        EXISTS(SELECT 1 FROM social_messages r WHERE r.thread=m.thread AND r.reply_to=m.id
            AND r.direction='out' AND r.state IN ('sending','uncertain','accepted','verified')) AS has_submission,
        EXISTS(SELECT 1 FROM social_messages r WHERE r.thread=m.thread AND r.reply_to=m.id
            AND r.direction='out' AND r.state='draft') AS has_draft
    FROM social_messages m LEFT JOIN social_shares s ON s.message=m.id WHERE m.thread=?
"""


def page(service, thread, account, *, before, after, topic, limit):
    if (before and after) or not 1 <= limit <= 100:
        raise ValueError("请指定单向消息游标及 1 到 100 的分页大小")
    key = thread["id"]
    args = [key]
    query = _MESSAGES
    grant = service.guard_key(thread, account)
    members = _topic_ids(service, thread, grant, topic) if topic else None
    if members:
        query += " AND m.id IN (SELECT value FROM json_each(?))"
        args.append(json.dumps(list(members)))
    if anchor := before or after:
        cursor = service.store.one("SELECT rowid AS seq FROM social_messages WHERE thread=? AND id=?", (key, anchor))
        if not cursor or (members and anchor not in members):
            raise ValueError("消息游标不属于此会话或话题")
        query += " AND m.rowid>?" if after else " AND m.rowid<?"
        args.append(cursor["seq"])
    query += " ORDER BY m.rowid ASC LIMIT ?" if after else " ORDER BY m.rowid DESC LIMIT ?"
    found = service.store.all(query, (*args, limit + 1))
    rows = found[:limit]
    if not after:
        rows.reverse()
    more = len(found) > limit
    older = rows[0]["id"] if rows and (after or more) else ""
    newer = rows[-1]["id"] if rows and (before or (after and more)) else ""
    missing = {r["reply_to"] for r in rows if r["direction"] == "out" and r["state"] == "draft"} - {
        "", *(r["id"] for r in rows)
    }
    refs = service.store.all(
        _MESSAGES + " AND m.id IN (SELECT value FROM json_each(?)) AND m.direction='in' AND m.grant=?",
        (key, json.dumps(list(missing)), grant),
    ) if missing else []
    for row in rows:
        if (row["grant"] == grant and row["state"] not in ("blocked", "command", "discarded")
                and row["direction"] == "in" and row["source_kind"] in ("user", "group")):
            row["topic_source"] = row["id"]
    return rows, refs, older, newer
