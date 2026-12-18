"""A confirmed platform image ID owns one cooldown, even in a partial delivery."""

import logging

from ....core.channel_plugins import VIDEO_COMMENT_CHANNEL
from ....persona.assets.meme_selection import usage_scope


def message_scope(row):
    return usage_scope("bilibili_dm", row["account_id"], row["character_id"], row["platform_user_id"])


def _record(catalog, payload, receipt_key, scope):
    if not catalog or not payload.get("meme_id") or not receipt_key:
        return
    try:
        catalog.record_usage(payload["meme_id"], receipt_key=str(receipt_key), **scope)
    except Exception:
        # Delivery is final. A bookkeeping failure must never trigger another send.
        logging.getLogger(__name__).exception("表情冷却记录失败，保留已确认的发送回执")


def record_message_image(catalog, row, payload, receipt):
    _record(catalog, payload, receipt.get("image_msg_key") or receipt.get("msg_key"), message_scope(row))


def record_comment_image(catalog, row, payload, receipt):
    scope = usage_scope(VIDEO_COMMENT_CHANNEL, row["account_id"], row["character_id"], row["target"].get("bvid"))
    _record(catalog, payload, receipt.get("rpid"), scope)
