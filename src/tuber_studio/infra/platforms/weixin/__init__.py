"""Weixin iLink self-bound bot. This identity never represents a personal Weixin account."""

from __future__ import annotations

import base64
import os
import re
import secrets

from tuber_studio.core.plugins import PluginMeta
from tuber_studio.core.social import (
    Batch,
    BeforeSend,
    Delivery,
    Inbound,
    Login,
    LoginField,
    Outbound,
    SessionExpired,
    SocialAdapter,
    SocialProfile,
    VoiceInput,
)

from ..social_http import SocialHTTP, TransportError, required
from .ilink_media import download_voice, stage_image, voice_proof, voice_source
from .personal import WeixinChannel

_BASE = "https://ilinkai.weixin.qq.com"
_INFO = {"channel_version": "3.0.1/tuber-studio", "bot_agent": "TuberStudio/0.1.0"}
_HEADERS = {"iLink-App-Id": "bot", "iLink-App-ClientVersion": str(0x030001)}


def _origin(url: str) -> str:
    if not re.fullmatch(r"https://ilinkai[a-z0-9-]*\.(?:weixin\.qq\.com|wechat\.com)/?", url):
        raise ValueError("不支持该微信接入地址")
    return url.rstrip("/")


def _headers() -> dict:
    return {
        **_HEADERS,
        "AuthorizationType": "ilink_bot_token",
        "X-WECHAT-UIN": base64.b64encode(str(secrets.randbits(32)).encode()).decode(),
    }


def _event(session: dict, msg: dict) -> Inbound | None:
    if msg.get("group_id") or msg.get("message_type") != 1 or msg.get("message_state", 2) != 2:
        return None
    sender = required(msg, "from_user_id")
    if sender != session["user_id"] or msg.get("to_user_id") not in ("", None, session["bot_id"]):
        return None
    items = msg.get("item_list") or []
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        return None
    native_voice = (
        len(items) == 1 and items[0].get("type") == 3 and isinstance(items[0].get("voice_item"), dict)
    )
    parts = [
        item["text_item"]["text"]
        for item in items
        if item.get("type") == 1 and (item.get("text_item") or {}).get("text")
    ]
    mid = msg.get("message_id")
    if (not parts and not native_voice) or type(mid) not in (int, str) or not mid:
        return None
    # The optional ref_msg carries an embedded item rather than a trustworthy
    # conversation-level ID. Keep it outside the unquoted command path.
    nested = any("ref_msg" in item or (not native_voice and item.get("type") != 1) for item in items)
    context = {
        "context_token": msg.get("context_token"),
        "bot_id": session["bot_id"],
        "user_id": sender,
        "message_id": str(mid),
    }
    if native_voice:
        context["voice_source"] = voice_source(items[0]["voice_item"])
        context["voice_source"]["proof"] = voice_proof(session, context)
    return Inbound(
        id=str(mid),
        scope="direct",
        sender=sender,
        peer=sender,
        forwarded=nested,
        voice=native_voice,
        text="\n".join(parts),
        at=msg.get("create_time_ms", 0) / 1000,
        context=context,
    )


class WeixinILinkChannel(SocialAdapter):
    image_mimes = ("image/png", "image/jpeg", "image/gif")
    meta = PluginMeta(
        id="weixin_ilink", name="微信 iLink 绑定机器人", domain="channel", capabilities=["social"]
    )

    def __init__(self, transport=None):
        self.http = SocialHTTP(transport)
        self.declare_interactions()

    def social_profile(self) -> SocialProfile:
        return SocialProfile(
            id=self.meta.id,
            name=self.meta.name,
            platform=self.meta.id,
            description="仅支持扫码绑定者与机器人的私聊回复。无普通微信号、通讯录或群聊能力。",
            fields=[
                LoginField(key="verify_code", label="手机要求配对时填写数字", secret=True, required=False)
            ],
            capabilities=["direct", "image_direct", "gif_direct", "receive_voice_direct"],
            polling=True,
        )

    async def _qr(self, attempt: int = 1) -> Login:
        if attempt > 3:
            raise SessionExpired
        status, data = await self.http.request(
            "POST",
            f"{_BASE}/ilink/bot/get_bot_qrcode",
            headers=_headers(),
            params={"bot_type": "3"},
            data={"local_token_list": []},
        )
        if status != 200 or data.get("ret") or data.get("errcode"):
            raise ValueError("微信二维码获取失败")
        qr = required(data, "qrcode_img_content")
        return Login(
            state="pending",
            session={"base": _BASE, "ticket": required(data, "qrcode"), "qr": qr, "attempt": attempt},
            qr_url=qr,
            reason="请使用自己的微信扫码确认绑定机器人" if attempt == 1 else "上一个二维码已失效，请重新扫码",
        )

    async def login(self, fields: dict[str, str], session: dict) -> Login:
        if not session:
            return await self._qr()
        pending = session.copy()
        params = {"qrcode": required(pending, "ticket")}
        if pending.get("needs_pin"):
            if not re.fullmatch(r"[0-9]+", fields.get("verify_code", "")):
                return Login(
                    state="pending", session=pending, qr_url=pending["qr"], reason="请输入手机微信显示的数字"
                )
            params["verify_code"] = fields["verify_code"]
        try:
            status, data = await self.http.request(
                "GET",
                _origin(pending["base"]) + "/ilink/bot/get_qrcode_status",
                headers=_HEADERS,
                params=params,
                timeout=35,
            )
        except TransportError:
            return Login(
                state="pending", session=pending, qr_url=pending["qr"], reason="等待微信确认，请续查"
            )
        if status != 200 or data.get("ret") or data.get("errcode"):
            raise ValueError("无法查询微信扫码状态")
        state = required(data, "status")
        if state == "confirmed":
            bot_id = required(data, "ilink_bot_id")
            return Login(
                state="connected",
                account_id=bot_id,
                name=self.meta.name,
                capabilities=self.social_profile().capabilities,
                session={
                    "base": _origin(required(data, "baseurl")),
                    "bot_id": bot_id,
                    "token": required(data, "bot_token"),
                    "user_id": required(data, "ilink_user_id"),
                },
            )
        if state in {"expired", "verify_code_blocked"}:
            return await self._qr(pending["attempt"] + 1)
        reason = "等待微信扫码确认"
        if "need_verifycode" in state:
            pending["needs_pin"] = True
            reason = "请填写手机微信显示的数字，再次查询"
        elif state == "scaned_but_redirect":
            pending["base"] = _origin("https://" + required(data, "redirect_host"))
        elif state == "scaned":
            pending.pop("needs_pin", None)
            reason = "已扫码，等待微信确认"
        elif state != "wait":
            raise ValueError("微信未授予新的机器人凭据")
        return Login(state="pending", session=pending, qr_url=pending["qr"], reason=reason)

    async def _post(self, session: dict, path: str, data: dict, **kwargs) -> dict:
        status, result = await self.http.request(
            "POST",
            _origin(session["base"]) + "/ilink/bot/" + path,
            headers={**_headers(), "Authorization": "Bearer " + required(session, "token")},
            data={**data, "base_info": _INFO},
            **kwargs,
        )
        if status == 401 or -14 in (result.get("ret"), result.get("errcode")):
            raise SessionExpired
        if status != 200 or type(result.get("ret", 0 if path == "getuploadurl" else None)) is not int:
            raise TransportError("微信响应不完整")
        return result

    async def poll(self, session: dict, cursor: str) -> Batch:
        data = await self._post(session, "getupdates", {"get_updates_buf": cursor}, timeout=40)
        if data["ret"] or data.get("errcode"):
            raise ValueError("微信收取消息失败")
        events = [event for msg in data.get("msgs") or [] if (event := _event(session, msg))]
        return Batch(events=events, cursor=data.get("get_updates_buf") or cursor)

    async def download_voice(self, session: dict, context: dict) -> VoiceInput:
        return await download_voice(self.http.transport, session, context)

    async def send(self, session: dict, message: Outbound, before_send: BeforeSend) -> Delivery:
        context = message.context
        token = context.get("context_token")
        if (
            message.scope != "direct"
            or message.voice
            or not self.accepts_content(message)
            or message.mention
            or message.quote
            or not message.reply_to
            or not isinstance(token, str)
            or not token
            or context.get("message_id") != message.reply_to
            or context.get("bot_id") != session["bot_id"]
            or context.get("user_id") != message.peer
            or message.peer != session["user_id"]
        ):
            return Delivery(state="rejected", reason="仅可带原会话凭据回复微信绑定者")
        if message.image:
            try:
                item = await stage_image(self, session, message, before_send)
            except TransportError:
                return Delivery(state="rejected", reason="微信图片上传失败，未提交消息")
        else:
            item = {"type": 1, "text_item": {"text": message.text}}
        msg = {
            "from_user_id": "",
            "to_user_id": message.peer,
            "client_id": message.id,
            "message_type": 2,
            "message_state": 2,
            "context_token": token,
            "item_list": [item],
        }
        try:
            result = await self._post(session, "sendmessage", {"msg": msg}, before_send=before_send)
        except TransportError:
            return Delivery(state="uncertain", reason="微信发送结果待核对")
        if result["ret"] or result.get("errcode"):
            return Delivery(state="rejected", reason="微信拒绝发送")
        # The documented ret:0 acknowledges the API call only. No delivery readback.
        return Delivery(state="uncertain", reason="微信已受理，缺少可核对的送达回执")

    async def logout(self, session: dict) -> None:
        if session.get("token"):
            await self._post(session, "msg/notifystop", {})


def register_builtin_weixin_channels(registry):
    registry.register(WeixinChannel(socket=os.getenv("TUBER_WECHATY_SOCKET")))
    registry.register(WeixinILinkChannel())
