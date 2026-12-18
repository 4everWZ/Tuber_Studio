"""QQ Bot API v2, text-only webhook transport."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime

from tuber_studio.core.plugins import PluginMeta
from tuber_studio.core.social import (
    Delivery,
    Login,
    LoginField,
    Outbound,
    SessionExpired,
    SocialAdapter,
    SocialProfile,
    Webhook,
)

from ..social_http import SocialHTTP, TransportError, required
from .webhook import verify

_API = "https://api.bot.qq.com"


def _content(message: Outbound) -> dict:
    if not re.fullmatch("[A-Za-z0-9_-]+", message.peer):
        raise ValueError
    if message.mention or "<@" in message.text:
        raise ValueError
    body = {"msg_type": 0, "content": message.text}
    if message.reply_to:
        context = message.context
        wire_id = required(context, "msg_id")
        if (
            context.get("peer") != message.peer
            or context.get("group") != (message.scope == "group")
            or (context.get("msg_idx") or wire_id) != message.reply_to
        ):
            raise ValueError
        # The domain authorizes one delivery per inbound message. Replays must
        # retain the same (msg_id, msg_seq), never consume another reply slot.
        body.update(msg_id=wire_id, msg_seq=1)
        if message.quote:
            body["message_reference"] = {"message_id": required(context, "msg_idx")}
    elif message.quote:
        raise ValueError
    return body


def _outcome(status: int, data: dict) -> Delivery:
    code = data.get("code", 0)
    if status >= 500 or type(code) is not int or code == 40054005 or code >= 50000000:
        return Delivery(state="uncertain", reason="QQ 未确认本次发送或提示重复")
    if code:
        return Delivery(state="rejected", reason=f"QQ 拒绝发送（{code}）")
    if status == 200:
        try:
            receipt = required(data, "id")
            timestamp = datetime.fromisoformat(required(data, "timestamp"))
            if timestamp.tzinfo is not None:
                return Delivery(state="verified", receipt=receipt)
        except ValueError:
            pass
    return Delivery(state="uncertain", reason="QQ 回执不完整")


class QQChannel(SocialAdapter):
    meta = PluginMeta(id="qq", name="QQ 机器人", domain="channel", capabilities=["social"])

    def __init__(self, transport=None):
        self.http = SocialHTTP(transport)

    def social_profile(self) -> SocialProfile:
        return SocialProfile(
            id=self.meta.id,
            platform=self.meta.id,
            name=self.meta.name,
            description="QQ 开放平台机器人。需配置 HTTPS 事件回调，群全量消息与主动发送另需平台许可。",
            fields=[
                LoginField(key="app_id", label="AppID", secret=True),
                LoginField(key="secret", label="AppSecret", secret=True),
            ],
            capabilities=[
                "direct",
                "group",
                "mentions",
                "quote",
                "unmentioned",
                "proactive_direct",
                "proactive_group",
            ],
            webhook=True,
        )

    async def _authorize(self, session: dict) -> dict:
        status, data = await self.http.request(
            "POST",
            f"{_API}/app/getAppAccessToken",
            data={"appId": required(session, "app_id"), "clientSecret": required(session, "secret")},
        )
        if data.get("code") in (100007, 100016):
            raise SessionExpired
        if status != 200 or data.get("code", 0) != 0:
            raise ValueError("QQ 鉴权失败")
        return {"Authorization": "QQBot " + required(data, "access_token")}

    async def login(self, fields: dict[str, str], session: dict) -> Login:
        credentials = {key: required(fields, key) for key in ("app_id", "secret")}
        headers = await self._authorize(credentials)
        status, bot = await self.http.request("GET", f"{_API}/users/@me", headers=headers)
        if status != 200 or bot.get("code", 0) != 0 or bot.get("bot") is not True:
            raise ValueError("无法核实 QQ 机器人身份")
        return Login(
            state="connected",
            session=credentials,
            account_id=required(bot, "id"),
            name=bot.get("username") or self.meta.name,
            capabilities=self.social_profile().capabilities,
        )

    async def callback(self, session: dict, headers: dict[str, str], body: bytes) -> Webhook:
        return verify(session, headers, body)

    async def send(self, session: dict, message: Outbound, before_send: Callable[[], None]) -> Delivery:
        try:
            body = _content(message)
        except ValueError:
            return Delivery(state="rejected", reason="QQ 目标、引用或提及不可用")
        headers = await self._authorize(session)
        kind = "groups" if message.scope == "group" else "users"
        try:
            status, response = await self.http.request(
                "POST",
                f"{_API}/v2/{kind}/{message.peer}/messages",
                headers=headers,
                data=body,
                before_send=before_send,
            )
        except TransportError:
            return Delivery(state="uncertain", reason="QQ 发送结果待核对")
        return _outcome(status, response)


def register_builtin_qq_channels(registry):
    registry.register(QQChannel())
