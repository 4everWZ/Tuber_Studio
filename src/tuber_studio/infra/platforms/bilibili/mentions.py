"""Bilibili platform wire helpers for @mention encoding and decoding."""

import json
import re

UID = re.compile(r"[1-9][0-9]{0,19}")


def dynamic_contents(text, mentions):
    contents, end = [], 0
    for item in mentions:
        start, stop = item["start"], item["end"]
        if start < end or text[start:stop] != "@" + item["name"] or not UID.fullmatch(item["uid"]):
            raise ValueError("正文中的提及已变化")
        if start > end:
            contents.append({"raw_text": text[end:start], "type": 1, "biz_id": ""})
        contents.append({"raw_text": text[start:stop], "type": 2, "biz_id": item["uid"]})
        end = stop
    if end < len(text):
        contents.append({"raw_text": text[end:], "type": 1, "biz_id": ""})
    return contents


def comment_mention_form(text, mentions):
    if not mentions:
        return {}
    dynamic_contents(text, mentions)  # Same text and range validation.
    names = {item["name"]: item["uid"] for item in mentions}
    if any(names[item["name"]] != item["uid"] for item in mentions):
        raise ValueError("同一条评论中的同名提及无法区分")
    return {
        "at_name_to_mid": json.dumps(
            {name: int(uid) for name, uid in names.items()},
            ensure_ascii=False,
            separators=(",", ":"),
        )
    }


def validate_bound_comment(text, mentions):
    """Require a one-to-one match between delegated @ labels and their account bindings."""
    if not isinstance(mentions, (list, tuple)):
        raise ValueError("评论提及列表无效")
    starts, names = set(), {}
    for item in mentions:
        if not isinstance(item, dict):
            raise ValueError("提及缺少账号和正文位置")
        start, end, uid, name = (item.get(key) for key in ("start", "end", "uid", "name"))
        if (
            type(start) is not int or type(end) is not int or not 0 <= start < end <= len(text)
            or not isinstance(uid, str) or not UID.fullmatch(uid)
            or not isinstance(name, str) or not name or name != name.strip() or "@" in name
            or text[start:end] != "@" + name or (end < len(text) and re.match(r"\w", text[end]))
            or names.setdefault(uid, name) != name
        ):
            raise ValueError("提及与待发送正文或账号不一致")
        starts.add(start)
    if {m.start() for m in re.finditer(r"@(?=\S)", text)} != starts:
        raise ValueError("请核实正文中每个 @昵称 的绑定账号")
    comment_mention_form(text, mentions)


def dynamic_read_mentions(summary):
    mentions, offset = [], 0
    for node in summary.get("rich_text_nodes") or []:
        text = node.get("orig_text") or node.get("text") or ""
        uid = str(node.get("rid", ""))
        if node.get("type") == "RICH_TEXT_NODE_TYPE_AT" and UID.fullmatch(uid):
            mentions.append(
                {"start": offset, "end": offset + len(text), "uid": uid, "name": text.removeprefix("@")}
            )
        offset += len(text)
    return mentions
