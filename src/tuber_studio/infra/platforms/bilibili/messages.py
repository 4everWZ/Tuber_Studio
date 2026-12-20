"""Account-scoped text messaging, checked against published SDK 17.4.2 session.py.

Only fixed HTTPS endpoints and existing login credentials; no challenge fallback.
A single POST must return msg_key to establish delivery. Reads do not mark read.
"""

import asyncio
import json
import math
import time

import httpx

from ....core.errors import PublishUncertain, platform_rejection
from ....core.inbound import InboundKind
from ....core.text import validate_operation_text
from .client import _ERRORS, BilibiliAdapter, PlatformReadError, _positive_id
from .images import upload_image

ORIGIN = "https://api.vc.bilibili.com"


def message_sequence(value):
    if type(value) is int or isinstance(value, str) and value.isascii() and value.isdecimal():
        number = int(value)
        if 0 < number < 2**63:
            return number
    return 0


def message_time(row):
    value = row.get("timestamp")
    if isinstance(value, bool):
        return 0
    try:
        value = float(value)
    except (ValueError, TypeError, OverflowError):
        return 0
    return value if math.isfinite(value) and value > 0 else 0


_IGNORED_DM_SYSTEM_TYPES = frozenset({5, 10, 11, 12, 13, 14, 15, 16, 18, 306})
_DIRECT_TYPES = frozenset({1, 2, 6})

# Message source and message type are distinct wire fields. Client origin
# does not waive the peer, direction, status or session checks below.
_CLIENT_SOURCES = frozenset({1, 2, 3, 4, 7})
_PUSH_SOURCES = frozenset({5, 6, 13, 16, 17, 18})
_AUTOMATED_SOURCES = frozenset({8, 9, 10, 11, 12, 19})


def _notice_kind(row):
    # Only inspect transport fields. A verified creator, nickname, content or
    # notification badge does not identify a system sender.
    def flagged(*keys):
        return any(row.get(key) not in (None, 0, "0", "") for key in keys)

    if flagged("is_system", "is_system_msg", "system_msg_type", "is_system_session", "is_sys_msg"):
        return InboundKind.SYSTEM
    if flagged("is_service", "is_service_msg", "is_biz_msg", "biz_msg_type", "is_auto_reply"):
        return InboundKind.SERVICE
    if row.get("notify_code") not in (None, ""):
        return InboundKind.SYSTEM
    source = row.get("msg_source", 0)
    if type(source) is not int:
        return InboundKind.UNKNOWN
    if source in _PUSH_SOURCES:
        return InboundKind.SYSTEM
    if source in _AUTOMATED_SOURCES:
        return InboundKind.SERVICE
    if source == 0 or source in _CLIENT_SOURCES:
        return None
    return InboundKind.UNKNOWN


def dm_history_kind(row: dict, peer, account) -> InboundKind:
    """Classify a row from the adapter's one-to-one history request."""
    if row.get("receiver_type") == 2 or row.get("session_type") == 2:
        return InboundKind.GROUP
    if (type(row.get("receiver_type", 1)) is not int or row.get("receiver_type", 1) != 1
            or type(row.get("session_type", 1)) is not int or row.get("session_type", 1) != 1
            or type(row.get("msg_status", 0)) is not int or row.get("msg_status", 0) != 0):
        return InboundKind.UNKNOWN
    sender, receiver = str(row.get("sender_uid")), str(row.get("receiver_id"))
    if not row.get("sender_uid") or not row.get("receiver_id"):
        return InboundKind.UNKNOWN
    if sender == receiver and sender == str(account):
        return InboundKind.SELF
    if kind := _notice_kind(row):
        return kind
    msg_type = row.get("msg_type")
    if type(msg_type) is int and msg_type in _IGNORED_DM_SYSTEM_TYPES:
        return InboundKind.SYSTEM
    if type(msg_type) is not int or msg_type not in _DIRECT_TYPES:
        return InboundKind.UNKNOWN
    if (sender, receiver) == (str(account), str(peer)):
        return InboundKind.SELF
    if (sender, receiver) == (str(peer), str(account)):
        return InboundKind.USER
    return InboundKind.UNKNOWN


def historical_dm_kind(metadata, peer, account) -> InboundKind:
    """Old imports discarded the envelope. Only exclusion evidence survives."""
    if account and peer == account:
        return InboundKind.SELF
    try:
        data = json.loads(metadata)
    except (TypeError, ValueError):
        return InboundKind.UNKNOWN
    if not isinstance(data, dict):
        return InboundKind.UNKNOWN
    if data.get("receiver_type") == 2 or data.get("session_type") == 2:
        return InboundKind.GROUP
    if type(data.get("msg_type")) is int and data["msg_type"] in _IGNORED_DM_SYSTEM_TYPES:
        return InboundKind.SYSTEM
    return _notice_kind(data) or InboundKind.UNKNOWN


def parse_dm_history_row(row: dict, *, for_display=False) -> dict | None:
    """Normalize a Bilibili DM history row into text or a structured unreadable-media placeholder.

    Returns ``None`` for group messages, recalled/revoked items, system/control events,
    or blank text messages. Image (``msg_type == 2``) and share-card/non-text DMs yield
    structured placeholders marked with ``media_unreadable=True``.
    """
    if not isinstance(row, dict):
        return None
    if row.get("receiver_type", 1) != 1 or row.get("msg_status", 0) != 0:
        return None
    msg_type = row.get("msg_type")
    if type(msg_type) is not int or msg_type in _IGNORED_DM_SYSTEM_TYPES:
        return None
    if msg_type not in _DIRECT_TYPES:
        if for_display:
            return {"text": "[未识别的消息类型]", "media_unreadable": True,
                    "media_kind": "unknown", "metadata": {"msg_type": msg_type}}
        return None
    if not for_display and (_notice_kind(row) or row.get("session_type", 1) != 1):
        return None
    raw_content = row.get("content")
    parsed_content = raw_content
    if isinstance(raw_content, str):
        try:
            parsed_content = json.loads(raw_content)
        except ValueError:
            parsed_content = raw_content
    if msg_type == 1:
        msg_text = parsed_content.get("content", "") if isinstance(parsed_content, dict) else parsed_content
        if not isinstance(msg_text, str) or not msg_text.strip():
            return None
        return {
            "text": msg_text,
            "media_unreadable": False,
            "media_kind": "text",
            "metadata": {"msg_type": 1},
        }
    if msg_type == 2:
        meta: dict = {"msg_type": 2, "media_kind": "image", "media_unreadable": True}
        if isinstance(parsed_content, dict):
            for key in ("url", "image_url", "width", "height"):
                if parsed_content.get(key) not in (None, ""):
                    meta[key] = parsed_content[key]
        return {
            "text": "[图片消息·当前无法查看画面]",
            "media_unreadable": True,
            "media_kind": "image",
            "metadata": meta,
        }
    meta = {"msg_type": msg_type, "media_kind": "share_card", "media_unreadable": True}
    if isinstance(parsed_content, dict):
        title = parsed_content.get("title") or parsed_content.get("source_title")
        if isinstance(title, str) and title.strip():
            meta["title"] = title.strip()[:120]
    return {
        "text": "[分享卡片·当前无法读取正文]",
        "media_unreadable": True,
        "media_kind": "share_card",
        "metadata": meta,
    }


class MessagePreparationCancelled(asyncio.CancelledError):
    """No final message submission occurred; the reviewed draft can be retained."""


class BilibiliMessagesAdapter(BilibiliAdapter):
    @staticmethod
    def _read_failure(message, *, status=None, retry_after=None):
        if status in (401, 403):
            kind = "permission"
        elif status is None or status in (408, 429) or 500 <= status <= 599:
            kind = "network"
        else:
            kind = "blocked"
        failure = PlatformReadError(kind, message, http_status=status)
        if retry_after and retry_after.isascii() and retry_after.isdecimal() and len(retry_after) <= 9:
            failure.next_at = time.time() + int(retry_after)
        return failure

    async def self_uid(self):
        if not self._sessdata:
            raise ValueError("读取私信需要配置账号 SESSDATA")
        nav = await self._get("/x/web-interface/nav", {})
        return _positive_id(nav.get("mid"))

    async def sessions(self):
        uid = await self.self_uid()
        data = await self._get(
            ORIGIN + "/session_svr/v1/session_svr/get_sessions",
            {"session_type": 4, "size": 20, "build": 0, "mobi_app": "web"},
        )
        rows = data.get("session_list")
        if rows is None:
            rows = []
        if not isinstance(rows, list):
            raise ValueError("平台私信会话列表无效")
        sessions = {}
        for row in rows[:20]:
            if not isinstance(row, dict) or type(row.get("session_type")) is not int or row["session_type"] != 1:
                continue
            try:
                peer = _positive_id(row.get("talker_id"))
            except ValueError:
                continue
            if peer != uid:
                sessions[peer] = _notice_kind(row) or sessions.get(peer)
        self._session_sources = (uid, sessions)
        return uid, list(sessions)

    def session_source(self, account, peer):
        owner, sessions = getattr(self, "_session_sources", (None, {}))
        return sessions.get(str(peer)) if owner == str(account) else None

    async def history(self, uid):
        return (await self.history_page(uid))[0]

    async def history_page(self, uid, *, before=0):
        params = {"talker_id": _positive_id(uid), "session_type": 1, "size": 30, "begin_seqno": 0}
        if before:
            params["end_seqno"] = str(before)
        data = await self._get(
            ORIGIN + "/svr_sync/v1/svr_sync/fetch_session_msgs",
            params,
        )
        rows = data.get("messages") or []
        if not isinstance(rows, list) or len(rows) > 30 or any(not isinstance(row, dict) for row in rows):
            raise ValueError("平台私信消息记录无效")
        sequences = [message_sequence(row.get("msg_seqno")) for row in rows]
        available = [value for value in sequences if value]
        if (data.get("has_more") and not available) or (
            before and available and max(available) >= int(before)
        ):
            raise ValueError("平台私信分页序列缺失或未推进")
        return rows, min(available) if data.get("has_more") else 0, max(available, default=0)

    async def reconcile_publication(self, target, *, author_uid, text, started_at, receipt=None):
        from .reconciliation import reconcile_message

        return await reconcile_message(
            self._get, target, author_uid=author_uid, text=text, started_at=started_at, receipt=receipt
        )

    async def send(self, uid, text, *, authorized=None, expected_sender=None):
        text = validate_operation_text(text, label="私信内容")
        return await self._send(uid, {"content": text}, authorized=authorized, expected_sender=expected_sender)

    async def send_image(self, uid, image, *, authorized=None, prepare_authorized=None, on_uploaded=None, expected_sender=None):
        return await self._send(
            uid, image, image_message=True, authorized=authorized, prepare_authorized=prepare_authorized,
            on_uploaded=on_uploaded, expected_sender=expected_sender,
        )

    async def _send(self, uid, content, *, image_message=False, authorized=None, prepare_authorized=None,
                    on_uploaded=None, expected_sender=None):
        if not self._sessdata or not self._csrf:
            raise ValueError("发送私信需要 SESSDATA 和 bili_jct")
        receiver = _positive_id(uid)
        try:
            sender = await self.self_uid()
            if expected_sender is not None and sender != expected_sender:
                raise ValueError("当前发送账号与已审核 UID 不符")
            if receiver == sender:
                raise ValueError("不能向当前账号自己发送自动私信")
            if image_message:
                content = await upload_image(self, content, authorized=prepare_authorized)
                if on_uploaded:
                    on_uploaded(content)
            params = await self.wbi_params({"w_sender_uid": sender, "w_receiver_id": receiver})
        except asyncio.CancelledError:
            raise MessagePreparationCancelled from None
        if authorized is not None and not authorized():
            raise ValueError("私信发送授权已停止，保留草稿")
        try:
            response = await self.client.post(
                ORIGIN + "/web_im/v1/web_im/send_msg",
                params=params,
                data={
                    "msg[sender_uid]": sender,
                    "msg[receiver_id]": receiver,
                    "msg[receiver_type]": 1,
                    "msg[msg_type]": 2 if image_message else 1,
                    "msg[msg_status]": 0,
                    "msg[content]": json.dumps(content, ensure_ascii=False),
                    "msg[dev_id]": "A6716E9A-7CE3-47AF-994B-F0B34178D28D",
                    "msg[new_face_version]": 0,
                    "msg[timestamp]": int(time.time()),
                    "from_filework": 0,
                    "build": 0,
                    "mobi_app": "web",
                    "csrf": self._csrf,
                    "csrf_token": self._csrf,
                },
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError, asyncio.CancelledError) as error:
            if isinstance(error, asyncio.CancelledError):
                raise
            raise PublishUncertain("私信发送结果待核对") from None
        if not isinstance(payload, dict) or type(payload.get("code")) is not int:
            raise PublishUncertain("B 站未返回有效的私信回执")
        if payload["code"] != 0:
            raise platform_rejection(
                payload,
                fallback=_ERRORS.get(payload["code"], "平台明确拒绝了本次私信"),
                secret_values=(self._sessdata, self._csrf),
            )
        try:
            key = _positive_id(payload["data"]["msg_key"])
        except (KeyError, TypeError, ValueError):
            raise PublishUncertain("B 站回执缺少私信消息 ID") from None
        return {"platform": "bilibili", "msg_key": key, "receiver_id": receiver, "sender_id": sender}
