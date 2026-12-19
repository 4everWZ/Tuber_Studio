"""A confirmed platform image ID owns one cooldown, even in a partial delivery."""

import json
import logging
import sqlite3

from ....core.channel_plugins import VIDEO_COMMENT_CHANNEL
from ....persona.assets.meme_selection import curation_intent, usage_scope
from .attachments import image_scope, row_ref
from .capabilities import dynamic_scope, message_scope


def _intent(service, channel, row, payload):
    """Read the originating decision, never an operator's replacement or a fresh model choice."""
    ref = row_ref(row)
    if ref and ref.get("job_id"):
        selection = service.runtime.operation_images.status(image_scope(channel, row), ref["job_id"])
    else:
        audit = row.get("answer_check") or row.get("presentation") or {}
        if isinstance(audit, str):
            audit = json.loads(audit)
        selection = audit.get("meme_selection") or {}
    if (selection.get("asset_id") == payload["meme_id"] and payload.get("asset_sha256")
            and selection.get("asset_sha256") == payload["asset_sha256"]):
        return curation_intent(selection.get("curation"))


def _record(service, channel, row, payload, receipt_key, scope):
    if not service.memes or not payload.get("meme_id") or not receipt_key:
        return
    try:
        intent = _intent(service, channel, row, payload)
    except (LookupError, ValueError, TypeError, AttributeError, sqlite3.Error):
        intent = None
    try:
        service.memes.record_usage(payload["meme_id"], receipt_key=str(receipt_key), curation=intent, **scope)
    except Exception:
        # Delivery is final. A bookkeeping failure must never trigger another send.
        logging.getLogger(__name__).exception("表情冷却记录失败，保留已确认的发送回执")


def record_message_image(service, row, payload, receipt):
    _record(service, "messages", row, payload, receipt.get("image_msg_key") or receipt.get("msg_key"), message_scope(row))


def record_comment_image(service, row, payload, receipt):
    scope = usage_scope(VIDEO_COMMENT_CHANNEL, row["account_id"], row["character_id"], row["target"].get("bvid"))
    _record(service, "browsing", row, payload, receipt.get("rpid"), scope)


def record_dynamic_image(service, row):
    try:
        payload = json.loads(row["send_payload"])["payload"] if row["send_payload"] else row
    except (ValueError, LookupError, TypeError):
        logging.getLogger(__name__).warning("动态已发布，无法核对其图片记录")
        return
    _record(service, "dynamics", row, payload, f"dynamic:{row['id']}", dynamic_scope(row))
