"""The public wire projection shared by delegated comment preflight, send and readback."""

from ....core.channel_plugins import VIDEO_COMMENT_CHANNEL
from ....core.errors import PlatformRejected, PublishUncertain
from ....infra.platforms.bilibili.urls import COMMENT_ID


def _registry(browsing):
    registry = browsing.runtime.plugins.get_registry("channel")
    if registry is None:
        raise ValueError("评论渠道未启用")
    return registry


async def read_comment_source(browsing, bvid, floor=None, *, scope=None):
    """Bind a single public destination from the channel's scoped read."""
    root = None
    if floor and scope:
        # A stored floor is just a lookup hint. The channel must read the actual
        # resource and confirm the precise parent on that verified root again.
        roots = browsing.store.all(
            "SELECT DISTINCT root_id FROM browsing_comment_timeline WHERE "
            "account_id=? AND character_id=? AND resource=? AND comment_id=?",
            (*scope[:2], bvid, floor),
        )
        if len(roots) > 1:
            raise ValueError("原评论有不同楼层记录，须重新核对")
        if roots:
            root = roots[0]["root_id"]
    source = await _registry(browsing).public_source(VIDEO_COMMENT_CHANNEL, bvid, item_id=floor, root_id=root)
    if not COMMENT_ID.fullmatch(source.platform_id):
        raise ValueError("视频身份不一致")
    target = {
        "resource_type": "video", "type": 1, "oid": source.platform_id, "bvid": bvid,
        "root": source.root_id or "0", "parent": floor or "0",
    }
    if floor:
        if not COMMENT_ID.fullmatch(source.root_id or "") or not COMMENT_ID.fullmatch(source.author_uid or "") or not source.text:
            raise ValueError("楼层内容或作者不明确")
        target.update(source_text=source.text, recipient=source.author_uid, recipient_name=source.author_name)
    return {"bvid": bvid, "aid": source.platform_id, "title": source.title}, target


async def read_comment_identity(browsing, uid):
    person = await _registry(browsing).public_identity(VIDEO_COMMENT_CHANNEL, uid)
    return person.model_dump()


def public_comment_target(target):
    """Exclude delegation references, source text and identity or memory context."""
    if target.get("pending_mentions"):
        raise ValueError("评论中有待核对的提及")
    public = {
        key: target[key] for key in ("platform", "resource_type", "type", "oid", "bvid", "cid", "root", "parent")
        if key in target
    }
    public["action"] = "top_level" if str(target.get("root", "0")) == "0" else "reply_public"
    public["mentions"] = [
        {field: item[field] for field in ("uid", "name", "start", "end")} for item in target.get("mentions", ())
    ]
    return public


async def submit_delegated_comment(browsing, row, payload, *, before_send):
    """Forward approved public fields only. The owning service controls authority and quota."""
    registry = _registry(browsing)
    target = public_comment_target(row["target"])
    if (
        row["kind"] != target["action"] or payload.get("asset_sha256") or payload.get("text") != row["text"]
        or payload.get("mentions", []) != target["mentions"]
    ):
        raise ValueError("委派评论的目标、正文或附件与授权不一致")
    result = await registry.submit(VIDEO_COMMENT_CHANNEL, target, payload["text"], before_send=before_send)
    if result.status == "accepted":
        return result.receipt
    if result.status == "uncertain":
        raise PublishUncertain("委派评论提交结果需核对")
    if result.rejection_code is not None:
        raise PlatformRejected(result.rejection_code, "平台明确拒绝了委派评论")
    raise ValueError("委派评论未发送，请核实渠道和提及能力")
