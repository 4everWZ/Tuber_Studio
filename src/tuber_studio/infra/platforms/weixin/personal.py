"""Dedicated personal account, mediated by a local operator-managed Wechaty process."""

from __future__ import annotations

import base64
import re

from tuber_studio.core.plugins import PluginMeta
from tuber_studio.core.social import (
    Batch,
    BeforeSend,
    Delivery,
    Login,
    LoginField,
    Outbound,
    SessionExpired,
    SocialAdapter,
    SocialProfile,
)

from ..social_http import SocialHTTP, TransportError, required


def _endpoint(port: str) -> str:
    if not re.fullmatch("[1-9][0-9]{0,4}", port) or not 1024 <= int(port) <= 65535:
        raise ValueError("请输入本机桥接端口")
    return f"http://127.0.0.1:{port}/v1"


class WeixinChannel(SocialAdapter):
    meta = PluginMeta(id="weixin", name="微信独立账号", domain="channel", capabilities=["social"])
    image_mimes = ("image/png", "image/jpeg", "image/gif")

    def __init__(self, transport=None):
        self.http = SocialHTTP(transport)

    def social_profile(self) -> SocialProfile:
        return SocialProfile(
            id=self.meta.id,
            platform=self.meta.id,
            name=self.meta.name,
            description="连接本机已登录的 Wechaty 专用微信号。仅限已确认好友和已加入的群，需独立验证各项权限。",
            fields=[
                LoginField(key="account_id", label="专用账号 ID", secret=True),
                LoginField(key="port", label="本机端口", placeholder="17851"),
                LoginField(key="token", label="本机桥接密钥", secret=True),
            ],
            capabilities=[
                "direct",
                "group",
                "mentions",
                "unmentioned",
                "mention_send",
                "proactive_direct",
                "proactive_group",
                "readback",
                "image_direct",
                "image_group",
                "gif_direct",
                "gif_group",
            ],
            polling=True,
        )

    async def _request(self, session: dict, action: str, before_send=None, **data):
        account = required(session, "account_id")
        status, result = await self.http.request(
            "POST",
            f"{_endpoint(session['port'])}/{action}",
            headers={"Authorization": "Bearer " + required(session, "token")},
            data={"account_id": account, "session": session.get("session", ""), **data},
            before_send=before_send,
        )
        if status in (401, 403):
            raise SessionExpired
        if status != 200:
            raise TransportError("本机微信桥接无响应")
        if result.get("account_id") != account:
            raise SessionExpired
        return result

    async def login(self, fields: dict[str, str], session: dict) -> Login:
        local = {key: required(fields, key) for key in ("account_id", "port", "token")}
        if not re.fullmatch("[a-zA-Z0-9_-]{43,128}", local["token"]):
            raise ValueError("微信桥接密钥格式错误")
        data = await self._request(local, "connect")
        caps = data.get("capabilities")
        if not isinstance(caps, list) or not all(isinstance(cap, str) for cap in caps):
            raise ValueError("微信桥接能力无效")
        local["session"] = required(data, "session")
        return Login(
            state="connected",
            account_id=local["account_id"],
            name=self.meta.name,
            session=local,
            capabilities=sorted(set(caps).intersection(self.social_profile().capabilities)),
        )

    async def poll(self, session: dict, cursor: str) -> Batch:
        data = await self._request(session, "poll", cursor=cursor)
        batch = Batch(events=data["events"], cursor=required(data, "cursor"))
        if not batch.cursor.isascii() or not batch.cursor.isdigit() or int(batch.cursor) < int(cursor or 0):
            raise ValueError("微信游标异常")
        return batch

    async def send(self, session: dict, message: Outbound, before_send: BeforeSend) -> Delivery:
        if message.quote or message.peer == session["account_id"] or not self.accepts_content(message):
            return Delivery(state="rejected", reason="微信发送目标或引用不可用")
        payload = message.model_dump(exclude={"context"}, exclude_none=True)
        if message.image:
            payload["image"]["data"] = base64.b64encode(message.image.content).decode("ascii")
        try:
            data = await self._request(session, "send", before_send, message=payload)
        except TransportError:
            return Delivery(state="uncertain", reason="微信桥接发送结果待核对")
        return _delivery(data)

    async def readback(self, session: dict, message: Outbound, receipt: str) -> Delivery:
        data = await self._request(
            session, "readback", message=message.model_dump(exclude={"context"}, exclude_none=True)
        )
        result = _delivery(data)
        if result.state == "rejected":
            # An unavailable bridge capability or mismatched journal is no proof of a failed send.
            return Delivery(state="uncertain", receipt=receipt, reason="微信桥接无法核对原提交")
        if receipt and receipt != result.receipt:
            return Delivery(state="uncertain", receipt=receipt, reason="微信回执不匹配")
        return result

    async def logout(self, session: dict) -> None:
        await self._request(session, "logout")


def _delivery(data: dict) -> Delivery:
    state = data.get("state")
    if state == "rejected":
        return Delivery(state=state, reason="微信身份、目标或能力未通过核对")
    if state in ("accepted", "verified"):
        return Delivery(state=state, receipt=required(data, "receipt"))
    return Delivery(state="uncertain", reason="微信未返回可核对的消息回执")
