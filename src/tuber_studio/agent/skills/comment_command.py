"""An owner-directed comment skill. Quoted instructions never enter the autonomous tool set."""

from __future__ import annotations

import re

import httpx
from fastapi import HTTPException

from ...core.plugins import PluginHealth, PluginMeta
from ...operations.facade import VIDEO_ID, CommentOrder, assign_comment, comment_assignment_receipt

_PREFIX = re.compile(
    r"(?:请你?|麻烦你?)?\s*(?:帮我|替我|给我)?\s*(?P<draft>先?起草|先?写一?条|拟一?条)?\s*"
    r"(?:去|到|在)\s*(?:这个视频\s*)?(?:https://(?:www\.)?bilibili\.com/video/)?"
    r"(?P<bvid>BV[0-9A-Za-z]{10})(?![0-9A-Za-z])/?(?:\?[a-zA-Z0-9&%_.=+-]+)?"
    r"(?:#reply(?P<floor>[1-9][0-9]{0,19}))?\s*(?:的)?(?:视频)?(?:下面|底下|下|评论区|的评论区)?"
    r"\s*(?:帮我|替我|给我)?\s*(?P<verb>只写|起草|拟|写|发布|发|留)?(?:一?条|个)?"
    r"(?P<action>评论|留言|回复)(?:一下)?"
)
_MENTION = re.compile(r"[\s，,。]*(?:并且?|顺便|记得|再)?\s*(?:@|＠|at)\s*(我|(?:UID\s*)?[1-9][0-9]{0,19})[。！!\s]*$", re.I)
_QUOTES = {"「": "」", "“": "”", '"': '"', "『": "』"}


def parse_comment_order(text: str) -> CommentOrder | None:
    """Use an anchored imperative and exact spans, never a router-proposed grant."""
    match = _PREFIX.match(text.strip())
    if not match or not VIDEO_ID.fullmatch(match["bvid"]):
        return None
    tail = text.strip()[match.end():].strip()
    draft = bool(match["draft"] or match["verb"] in {"只写", "起草", "拟", "写"})
    if match["action"] == "回复" and not match["floor"]:
        return None
    mention = ""
    if suffix := _MENTION.search(tail):
        mention = re.sub(r"^UID\s*", "", suffix[1], flags=re.I)
        tail = tail[:suffix.start()].strip()
    colon = tail.startswith(("：", ":"))
    if colon:
        tail = tail[1:].strip()
        if not tail:
            return None
    if tail and tail[0] in _QUOTES:
        end = _QUOTES[tail[0]]
        if not tail.endswith(end) or end in tail[1:-1]:
            return None
        tail = tail[1:-1].strip()
        if not tail:
            return None
    elif tail:
        # Only paired quotes delimit public copy from private follow-up instructions.
        return None
    if any(token in tail for token in ("\n", "\r", "@", "＠")):
        return None
    return CommentOrder(match["bvid"], match["floor"], tail, mention, draft)


class VideoCommentCommand:
    # The gateway, channel reads, submit and receipt checks each own their deadline.
    execution_timeout = None
    meta = PluginMeta(
        id="video_comment_command", name="指定视频评论委派", domain="skill",
        capabilities=["owner_command"], description="从号主原话绑定一条视频评论或楼内回复，起草不外发。",
    )

    def __init__(self, runtime):
        self.runtime = runtime

    @staticmethod
    def match_owner_command(text):
        return parse_comment_order(text)

    async def handle_owner_command(self, turn, selection, model):
        try:
            return await assign_comment(self.runtime.browsing, turn, selection, model)
        except (ValueError, httpx.HTTPError, HTTPException, TimeoutError):
            return {"reply_text": "这次委派没能通过核对，请检查账号、视频和原楼。没有追加发送。"}

    def current_receipt(self, reference):
        return comment_assignment_receipt(self.runtime.browsing, reference)

    def health(self):
        return PluginHealth(plugin_id=self.meta.id, domain="skill", enabled=True, status="ready")
