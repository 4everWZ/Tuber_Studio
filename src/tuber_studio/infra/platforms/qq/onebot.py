"""QQ OneBot v11 local bridge, isolated from the official QQ Open Platform Bot API."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets

from tuber_studio.core.inbound import InboundKind
from tuber_studio.core.plugins import PluginMeta
from tuber_studio.core.social import (
    BeforeSend,
    Delivery,
    Inbound,
    Login,
    LoginField,
    Outbound,
    SessionExpired,
    SocialAdapter,
    SocialProfile,
    Webhook,
)

from ..social_http import SocialHTTP, TransportError, required

_CQ_RE = re.compile(r"\[CQ:([a-zA-Z0-9_-]+)(?:,([^\]]*))?\]")
_NUMERIC_ID_RE = re.compile(r"^[1-9][0-9]{4,19}$")


def _endpoint(port: str) -> str:
    if not re.fullmatch("[1-9][0-9]{0,4}", port) or not 1024 <= int(port) <= 65535:
        raise ValueError("请输入本机 OneBot 桥接端口（1024–65535）")
    return f"http://127.0.0.1:{port}"


def _parse_cq_params(raw: str) -> dict[str, str]:
    params: dict[str, str] = {}
    for item in (raw or "").split(","):
        key, sep, val = item.partition("=")
        if sep and key:
            params[key.strip()] = val.strip()
    return params


def _extract_segments(raw_message, self_id: str) -> tuple[str, bool, str, bool, bool]:
    """Extract (text, mentioned, quote, forwarded, voice) from OneBot array or CQ-code message."""
    parts: list[str] = []
    mentioned = False
    quote = ""
    forwarded = False
    voice = False

    if isinstance(raw_message, list):
        for seg in raw_message:
            if not isinstance(seg, dict):
                continue
            seg_type = str(seg.get("type") or "")
            data = seg.get("data") if isinstance(seg.get("data"), dict) else {}
            if seg_type == "text":
                parts.append(str(data.get("text") or ""))
            elif seg_type == "at":
                qq = str(data.get("qq") or "")
                if qq == self_id and qq != "all":
                    mentioned = True
            elif seg_type == "reply":
                if not quote and data.get("id") is not None:
                    quote = str(data["id"])
            elif seg_type in {"forward", "node"}:
                forwarded = True
            elif seg_type == "record":
                voice = True
        return "".join(parts).strip(), mentioned, quote, forwarded, voice

    if isinstance(raw_message, str):
        cursor = 0
        for match in _CQ_RE.finditer(raw_message):
            parts.append(raw_message[cursor : match.start()])
            cursor = match.end()
            cq_type = match.group(1)
            params = _parse_cq_params(match.group(2) or "")
            if cq_type == "at" and params.get("qq") == self_id and params.get("qq") != "all":
                mentioned = True
            elif cq_type == "reply" and not quote and params.get("id"):
                quote = params["id"]
            elif cq_type in {"forward", "node"}:
                forwarded = True
            elif cq_type == "record":
                voice = True
        parts.append(raw_message[cursor:])
        return "".join(parts).strip(), mentioned, quote, forwarded, voice

    return "", False, "", False, False


def _structured_reply_matches(data, message, receipt):
    """A read receipt must identify the chat and the actual native message segments."""
    peer = data.get("group_id") if message.scope == "group" else data.get("target_id")
    expected_type = "group" if message.scope == "group" else "private"
    if (str(data.get("message_id") or "") != receipt or data.get("message_type") != expected_type
            or str(peer or "") != message.peer):
        return False
    raw = data.get("message")
    if isinstance(raw, list):
        segments = [(item.get("type"), item.get("data") or {}) for item in raw if isinstance(item, dict)]
    elif isinstance(raw, str):
        segments = [(match.group(1), _parse_cq_params(match.group(2))) for match in _CQ_RE.finditer(raw)]
    else:
        return False
    if any(kind not in {"at", "reply", "text"} or not isinstance(fields, dict) for kind, fields in segments):
        return False
    mentions = [str(fields.get("qq")) for kind, fields in segments if kind == "at"]
    replies = [str(fields.get("id")) for kind, fields in segments if kind == "reply"]
    text, _, _, forwarded, voice = _extract_segments(raw, message.mention)
    return (not forwarded and not voice and text == message.text.strip()
            and mentions == ([message.mention] if message.mention else [])
            and replies == ([message.reply_to] if message.quote else []))


def _decode_event(session: dict, payload: dict) -> Inbound | None:
    self_id = str(session.get("account_id") or "")
    post_type = payload.get("post_type")
    if post_type == "notice":
        notice_type = payload.get("notice_type")
        if notice_type in {"group_increase", "group_decrease"}:
            target = str(payload.get("user_id") or "")
            if target != self_id:
                return None
            group_id = str(payload.get("group_id") or "")
            operator_id = str(payload.get("operator_id") or target)
            if not group_id:
                return None
            return Inbound(
                id=f"notice:{notice_type}:{group_id}:{payload.get('time', 0)}",
                kind="joined" if notice_type == "group_increase" else "left",
                scope="group",
                peer=group_id,
                sender=operator_id,
                at=float(payload.get("time") or 0),
            )
        return None
    if post_type != "message":
        return None

    message_type = payload.get("message_type")
    if message_type == "private":
        scope = "direct"
        peer = str(payload.get("user_id") or "").strip()
    elif message_type == "group":
        scope = "group"
        peer = str(payload.get("group_id") or "").strip()
    else:
        return None

    sender_id = str(payload.get("user_id") or "").strip()
    message_id = payload.get("message_id")
    if not sender_id or not peer or message_id is None:
        return None
    if scope == "direct" and sender_id != peer:
        return None

    sub_type = str(payload.get("sub_type") or "")
    if scope == "direct":
        source_kind = InboundKind.USER if sub_type in {"friend", ""} else InboundKind.UNKNOWN
    else:
        source_kind = InboundKind.GROUP if sub_type in {"normal", ""} else InboundKind.UNKNOWN

    text, mentioned, quote, forwarded, voice = _extract_segments(payload.get("message"), self_id)
    if voice and text:
        voice = False
    if not text and not voice:
        return None
    sender_info = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
    name = str(sender_info.get("card") or sender_info.get("nickname") or "").strip()
    return Inbound(
        id=str(message_id),
        kind="message",
        scope=scope,
        peer=peer,
        sender=sender_id,
        name=name,
        text="" if voice else text,
        voice=voice,
        mentioned=mentioned if scope == "group" else False,
        quote=quote,
        forwarded=forwarded,
        source_kind=source_kind,
        at=float(payload.get("time") or 0),
        context={"message_id": str(message_id), "peer": peer, "group": scope == "group"},
    )


class QQOneBotChannel(SocialAdapter):
    meta = PluginMeta(id="qq_onebot", name="QQ OneBot 协议桥", domain="channel", capabilities=["social"])
    image_mimes = ("image/png", "image/jpeg", "image/gif")

    def __init__(self, transport=None):
        self.http = SocialHTTP(transport)
        self.declare_interactions()

    def social_profile(self) -> SocialProfile:
        return SocialProfile(
            id=self.meta.id,
            platform=self.meta.id,
            name=self.meta.name,
            description="本机 OneBot v11 QQ 协议桥，与 QQ 开放平台官方机器人数据与权限完全隔离。仅访问 127.0.0.1，支持确认码回复，不支持交互按钮与实时通话。",
            fields=[
                LoginField(key="port", label="本机 OneBot HTTP 端口", placeholder="5700"),
                LoginField(key="access_token", label="OneBot Access Token", secret=True),
                LoginField(
                    key="webhook_secret",
                    label="事件上报签名密钥（启用回调时必填）",
                    secret=True,
                    required=False,
                    placeholder="用于校验 X-Signature (HMAC-SHA1)",
                ),
            ],
            capabilities=[
                "direct",
                "group",
                "mentions",
                "mention_send",
                "quote",
                "unmentioned",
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
            webhook=True,
            polling=False,
            voice_codec="silk",
        )

    async def _api(self, session: dict, action: str, data: dict | None = None, *, before_send=None) -> dict:
        base = _endpoint(required(session, "port"))
        headers = {"Authorization": "Bearer " + required(session, "access_token")}
        status, result = await self.http.request(
            "POST",
            f"{base}/{action}",
            headers=headers,
            data=data or {},
            before_send=before_send,
        )
        if status in (401, 403):
            raise SessionExpired
        if status != 200:
            raise TransportError("OneBot 桥接无响应")
        return result

    async def login(self, fields: dict[str, str], session: dict) -> Login:
        port = required(fields, "port")
        token = required(fields, "access_token")
        webhook_secret = (fields.get("webhook_secret") or "").strip()
        _endpoint(port)
        local = {"port": port, "access_token": token, "webhook_secret": webhook_secret}
        result = await self._api(local, "get_login_info")
        data = result.get("data") if isinstance(result.get("data"), dict) else None
        if result.get("status") != "ok" or not data or data.get("user_id") is None:
            raise ValueError("无法核实 OneBot QQ 账号")
        uid = str(data["user_id"]).strip()
        if not _NUMERIC_ID_RE.fullmatch(uid):
            raise ValueError("OneBot 返回的 QQ 号无效")
        local["account_id"] = uid
        return Login(
            state="connected",
            session=local,
            account_id=uid,
            name=str(data.get("nickname") or self.meta.name),
            capabilities=self.social_profile().capabilities,
        )

    async def callback(self, session: dict, headers: dict[str, str], body: bytes) -> Webhook:
        secret = str(session.get("webhook_secret") or "")
        if not secret:
            return Webhook(status=403)
        lower = {k.lower(): v for k, v in headers.items()}
        if lower.get("x-self-id") != str(session.get("account_id") or ""):
            return Webhook(status=403)
        sig = lower.get("x-signature", "")
        expected = "sha1=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha1).hexdigest()
        if not sig or not secrets.compare_digest(sig.lower(), expected.lower()):
            return Webhook(status=403)
        try:
            payload = json.loads(body)
        except ValueError:
            return Webhook(status=400)
        event = _decode_event(session, payload)
        return Webhook(events=[event] if event else [], status=200, body={})

    async def send(self, session: dict, message: Outbound, before_send: BeforeSend) -> Delivery:
        if not self.accepts_content(message):
            return Delivery(state="rejected", reason="QQ OneBot 不支持当前消息内容组合")
        if not _NUMERIC_ID_RE.fullmatch(message.peer):
            return Delivery(state="rejected", reason="QQ OneBot 目标编号无效")
        if message.quote and not message.reply_to:
            return Delivery(state="rejected", reason="QQ OneBot 引用缺少原消息编号")

        segments: list[dict] = []
        if message.quote and message.reply_to:
            segments.append({"type": "reply", "data": {"id": str(message.reply_to)}})
        if message.mention:
            if message.scope != "group" or not _NUMERIC_ID_RE.fullmatch(message.mention):
                return Delivery(state="rejected", reason="QQ OneBot 仅支持在群聊提及有效 QQ 成员")
            segments.append({"type": "at", "data": {"qq": message.mention}})
        if message.voice:
            encoded = base64.b64encode(message.voice.content).decode("ascii")
            segments.append({"type": "record", "data": {"file": f"base64://{encoded}"}})
        elif message.image:
            encoded = base64.b64encode(message.image.content).decode("ascii")
            segments.append({"type": "image", "data": {"file": f"base64://{encoded}"}})
        else:
            segments.append({"type": "text", "data": {"text": message.text}})

        if message.scope == "group":
            action = "send_group_msg"
            payload = {"group_id": int(message.peer), "message": segments}
        else:
            action = "send_private_msg"
            payload = {"user_id": int(message.peer), "message": segments}

        try:
            result = await self._api(session, action, payload, before_send=before_send)
        except TransportError:
            return Delivery(state="uncertain", reason="QQ OneBot 发送结果待核对")
        data = result.get("data") if isinstance(result.get("data"), dict) else None
        if result.get("status") == "ok" and data and data.get("message_id") is not None:
            return Delivery(state="accepted", receipt=str(data["message_id"]))
        if result.get("status") == "failed":
            return Delivery(state="rejected", reason=f"QQ OneBot 拒绝发送（{result.get('retcode', '')}）")
        return Delivery(state="uncertain", reason="QQ OneBot 回执不完整")

    async def readback(self, session: dict, message: Outbound, receipt: str) -> Delivery:
        if not receipt:
            return Delivery(state="uncertain", reason="缺少 OneBot 消息编号")
        try:
            msg_id: int | str = int(receipt) if receipt.lstrip("-").isdigit() else receipt
            result = await self._api(session, "get_msg", {"message_id": msg_id})
        except TransportError:
            return Delivery(state="uncertain", reason="OneBot 回查暂不可用")
        data = result.get("data") if isinstance(result.get("data"), dict) else None
        sender = (data or {}).get("sender") if isinstance((data or {}).get("sender"), dict) else {}
        if (
            result.get("status") == "ok"
            and data
            and str(sender.get("user_id") or "") == str(session.get("account_id") or "")
            and (not (message.mention or message.quote) or _structured_reply_matches(data, message, receipt))
        ):
            return Delivery(state="verified", receipt=receipt)
        return Delivery(state="uncertain", reason="OneBot 回查未确认该消息")
