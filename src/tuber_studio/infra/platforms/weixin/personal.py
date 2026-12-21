"""Dedicated personal account, mediated by a local operator-managed Wechaty process."""

from __future__ import annotations

import base64
import re

from tuber_studio.core.plugins import PluginMeta
from tuber_studio.core.social import (
    MAX_SOCIAL_VOICE_BYTES,
    Batch,
    BeforeSend,
    Delivery,
    Login,
    LoginField,
    Outbound,
    SessionExpired,
    SocialAdapter,
    SocialProfile,
    VoiceInput,
)

from ..social_http import SocialHTTP, TransportError, required
from .managed import ManagedWechaty


def _endpoint(port: str) -> str:
    if not re.fullmatch("[1-9][0-9]{0,4}", port) or not 1024 <= int(port) <= 65535:
        raise ValueError("请输入本机桥接端口")
    return f"http://127.0.0.1:{port}/v1"


def _payload(message: Outbound) -> dict:
    payload = message.model_dump(exclude={"context"}, exclude_none=True)
    if message.voice:
        # A bridge predating voice support must never interpret the script as a text message.
        payload["text"] = ""
    return payload


_DISALLOWED_WECOM_MARKERS = ("wecom", "wxwork", "work", "enterprise", "corp", "official", "service")


def _assert_personal_wechat(data: dict) -> None:
    if data.get("is_enterprise") is True or data.get("wecom") is True:
        raise ValueError("普通微信渠道不支持接入企业微信或服务号")
    for field in ("account_type", "puppet", "provider", "kind"):
        raw = str(data.get(field) or "").strip().lower()
        if raw and any(marker in raw for marker in _DISALLOWED_WECOM_MARKERS):
            raise ValueError("普通微信渠道不支持接入企业微信或服务号")


class WeixinChannel(SocialAdapter):
    meta = PluginMeta(id="weixin", name="微信独立账号", domain="channel", capabilities=["social"])
    image_mimes = ("image/png", "image/jpeg", "image/gif")

    def __init__(self, transport=None, *, socket: str | None = None):
        self.http = SocialHTTP(transport)
        self.managed = ManagedWechaty(socket) if socket else None
        self.declare_interactions()

    def social_profile(self) -> SocialProfile:
        return SocialProfile(
            id=self.meta.id,
            platform=self.meta.id,
            name=self.meta.name,
            description=(
                "点击连接后用专用普通微信号扫码。确认身份后再授予渠道权限。宿主重启后需重新连接。"
                if self.managed else "连接本机已登录的 Wechaty 专用微信号。仅限已确认好友和已加入的群，需独立验证各项权限。"
            ),
            fields=[] if self.managed else [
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
                "voice_direct",
                "voice_group",
                "receive_voice_direct",
                "receive_voice_group",
            ],
            voice_codec="silk",
            polling=True,
        )

    async def _request(self, session: dict, action: str, before_send=None, **data):
        account = required(session, "account_id")
        if session.get("managed"):
            if not self.managed:
                raise SessionExpired
            client, base = self.managed.client(), "http://localhost/v1"
        else:
            client, base = self.http, _endpoint(session["port"])
        status, result = await client.request(
            "POST",
            f"{base}/{action}",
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
        if self.managed:
            if fields:
                raise ValueError("托管连接不接受外部桥接参数")
            local = await self.managed.pair(session)
            if isinstance(local, Login):
                return local
        else:
            local = {key: required(fields, key) for key in ("account_id", "port", "token")}
        if not re.fullmatch("[a-zA-Z0-9_-]{43,128}", local["token"]):
            raise ValueError("微信桥接密钥格式错误")
        data = await self._request(local, "connect")
        _assert_personal_wechat(data)
        caps = data.get("capabilities")
        if not isinstance(caps, list) or not all(isinstance(cap, str) for cap in caps):
            raise ValueError("微信桥接能力无效")
        if any(any(marker in cap.lower() for marker in ("wecom", "wxwork", "enterprise")) for cap in caps):
            raise ValueError("普通微信渠道不能沿用企业微信能力")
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
        # Legacy bridges did not distinguish official from personal accounts.
        # Keep their position and surface an unclassified entry without dispatch.
        events = [dict(event, source_kind=event.get("source_kind", "unknown")) for event in data["events"]]
        batch = Batch(events=events, cursor=required(data, "cursor"))
        if not batch.cursor.isascii() or not batch.cursor.isdigit() or int(batch.cursor) < int(cursor or 0):
            raise ValueError("微信游标异常")
        for event in batch.events:
            if event.voice:
                event.context = {
                    "voice_source": {
                        "account_id": session["account_id"],
                        "id": event.id,
                        "scope": event.scope,
                        "sender": event.sender,
                        "peer": event.peer,
                    }
                }
        return batch

    async def download_voice(self, session: dict, context: dict) -> VoiceInput:
        source = context.get("voice_source")
        if not isinstance(source, dict) or source.get("account_id") != session["account_id"]:
            raise ValueError("微信语音来源无效")
        data = await self._request(session, "voice", source=source)
        encoded = data.get("data")
        if (
            not isinstance(encoded, str)
            or not encoded
            or len(encoded) > 4 * ((MAX_SOCIAL_VOICE_BYTES + 2) // 3)
        ):
            raise ValueError("微信语音已失效或超过大小限制")
        return VoiceInput(content=base64.b64decode(encoded, validate=True))

    async def send(self, session: dict, message: Outbound, before_send: BeforeSend) -> Delivery:
        if message.quote or message.peer == session["account_id"] or not self.accepts_content(message):
            return Delivery(state="rejected", reason="微信发送目标或引用不可用")
        payload = _payload(message)
        if message.image:
            payload["image"]["data"] = base64.b64encode(message.image.content).decode("ascii")
        if message.voice:
            payload["voice"]["data"] = base64.b64encode(message.voice.content).decode("ascii")
        try:
            data = await self._request(session, "send", before_send, message=payload)
        except TransportError:
            return Delivery(state="uncertain", reason="微信桥接发送结果待核对")
        return _delivery(data)

    async def readback(self, session: dict, message: Outbound, receipt: str) -> Delivery:
        data = await self._request(session, "readback", message=_payload(message))
        result = _delivery(data)
        if result.state == "rejected":
            # An unavailable bridge capability or mismatched journal is no proof of a failed send.
            return Delivery(state="uncertain", receipt=receipt, reason="微信桥接无法核对原提交")
        if receipt and receipt != result.receipt:
            return Delivery(state="uncertain", receipt=receipt, reason="微信回执不匹配")
        return result

    async def logout(self, session: dict) -> None:
        if session.get("managed"):
            if not self.managed:
                raise SessionExpired
            await self.managed.control("cancel", session)
        else:
            await self._request(session, "logout")


def _delivery(data: dict) -> Delivery:
    state = data.get("state")
    if state == "rejected":
        return Delivery(state=state, reason="微信身份、目标或能力未通过核对")
    if state in ("accepted", "verified"):
        return Delivery(state=state, receipt=required(data, "receipt"))
    return Delivery(state="uncertain", reason="微信未返回可核对的消息回执")
