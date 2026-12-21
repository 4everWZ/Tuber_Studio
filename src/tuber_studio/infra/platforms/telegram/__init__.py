"""Telegram Bot API channel plugin with inline-button callbacks, polling, and webhook verification."""

from __future__ import annotations

import json
import re
import secrets

from tuber_studio.core.inbound import InboundKind
from tuber_studio.core.plugins import PluginMeta
from tuber_studio.core.social import (
    MAX_SOCIAL_VOICE_BYTES,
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
    Webhook,
)

from ..social_http import SocialHTTP, TransportError, download_media, required

_API = "https://api.telegram.org"
_TOKEN_RE = re.compile(r"^[0-9]{4,20}:[A-Za-z0-9_-]{20,128}$")
_CHAT_ID_RE = re.compile(r"^-?[0-9]{1,20}$")
_USER_ID_RE = re.compile(r"^[1-9][0-9]{0,15}$")
_SAFE_FILE_PATH_RE = re.compile(r"^[A-Za-z0-9_./-]{1,256}$")


def _display_name(user: dict) -> str:
    parts = [str(user.get("first_name") or "").strip(), str(user.get("last_name") or "").strip()]
    joined = " ".join(part for part in parts if part)
    return joined or str(user.get("username") or "").strip()


def _entity_text(text: str, offset, length) -> str:
    if not isinstance(text, str) or type(offset) is not int or type(length) is not int or offset < 0 or length <= 0:
        return ""
    raw = text.encode("utf-16-le")
    if (offset + length) * 2 > len(raw):
        return ""
    try:
        return raw[offset * 2:(offset + length) * 2].decode("utf-16-le")
    except UnicodeDecodeError:
        return ""


def _is_group_mentioned(session: dict, msg: dict, text: str) -> bool:
    bot_id = str(session.get("bot_id") or "")
    bot_username = str(session.get("username") or "").lower()
    reply = msg.get("reply_to_message")
    if isinstance(reply, dict) and str((reply.get("from") or {}).get("id") or "") == bot_id and bot_id:
        return True
    for entity in msg.get("entities") or ():
        if not isinstance(entity, dict):
            continue
        kind = entity.get("type")
        segment = _entity_text(text, entity.get("offset"), entity.get("length"))
        if not segment:
            continue
        if kind == "text_mention" and str((entity.get("user") or {}).get("id") or "") == bot_id and bot_id:
            return True
        if kind == "mention" and bot_username and segment.lower() == "@" + bot_username:
            return True
    return False


def _decode_callback(session: dict, cb: dict) -> Inbound | None:
    cb_id = str(cb.get("id") or "").strip()
    sender_obj = cb.get("from")
    msg = cb.get("message")
    data = cb.get("data")
    if not cb_id or not isinstance(sender_obj, dict) or not isinstance(msg, dict) or not isinstance(data, str) or not data:
        return None
    chat = msg.get("chat")
    if not isinstance(chat, dict):
        return None
    chat_type = chat.get("type")
    if chat_type == "private":
        scope = "direct"
    elif chat_type in {"group", "supergroup"}:
        scope = "group"
    else:
        return None
    sender_id = str(sender_obj.get("id") or "").strip()
    peer_id = str(chat.get("id") or "").strip()
    if not sender_id or not peer_id:
        return None
    if scope == "direct" and sender_id != peer_id:
        return None
    is_bot = bool(sender_obj.get("is_bot"))
    source_kind = (
        InboundKind.SERVICE
        if is_bot
        else (InboundKind.GROUP if scope == "group" else InboundKind.USER)
    )
    return Inbound(
        id=f"cb:{cb_id}",
        kind="callback",
        scope=scope,
        peer=peer_id,
        sender=sender_id,
        name=_display_name(sender_obj),
        callback_data=data[:256],
        callback_query_id=cb_id,
        source_kind=source_kind,
        at=float(msg.get("date") or 0),
        context={
            "chat_id": peer_id,
            "message_id": str(msg.get("message_id") or ""),
            "callback_query_id": cb_id,
            "bot_id": str(session.get("bot_id") or ""),
        },
    )


def _decode_membership(update_id: int, member_update: dict) -> Inbound | None:
    chat = member_update.get("chat")
    actor = member_update.get("from")
    new_member = member_update.get("new_chat_member")
    if not isinstance(chat, dict) or not isinstance(actor, dict) or not isinstance(new_member, dict):
        return None
    chat_type = chat.get("type")
    if chat_type == "private":
        scope = "direct"
    elif chat_type in {"group", "supergroup"}:
        scope = "group"
    else:
        return None
    status = str(new_member.get("status") or "")
    if status in {"member", "administrator"}:
        kind = "joined"
    elif status in {"left", "kicked"}:
        kind = "left"
    else:
        return None
    peer_id = str(chat.get("id") or "").strip()
    sender_id = str(actor.get("id") or "").strip()
    if not peer_id or not sender_id:
        return None
    return Inbound(
        id=f"member:{update_id}",
        kind=kind,
        scope=scope,
        peer=peer_id,
        sender=sender_id,
        at=float(member_update.get("date") or 0),
    )


def _decode_message(session: dict, msg: dict) -> Inbound | None:
    chat = msg.get("chat")
    if not isinstance(chat, dict):
        return None
    chat_type = chat.get("type")
    if chat_type == "private":
        scope = "direct"
    elif chat_type in {"group", "supergroup"}:
        scope = "group"
    else:
        return None
    peer_id = str(chat.get("id") or "").strip()
    msg_id = msg.get("message_id")
    if not peer_id or type(msg_id) is not int:
        return None
    sender_obj = msg.get("from") if isinstance(msg.get("from"), dict) else None
    sender_id = str((sender_obj or {}).get("id") or "").strip()
    if not sender_id:
        return None
    if scope == "direct" and sender_id != peer_id:
        return None
    is_service = bool((sender_obj or {}).get("is_bot")) or isinstance(msg.get("sender_chat"), dict)
    source_kind = (
        InboundKind.SERVICE
        if is_service
        else (InboundKind.GROUP if scope == "group" else InboundKind.USER)
    )
    forwarded = any(
        key in msg
        for key in ("forward_origin", "forward_from", "forward_from_chat", "forward_date", "forward_sender_name")
    )
    reply_obj = msg.get("reply_to_message")
    quote = str(reply_obj["message_id"]) if isinstance(reply_obj, dict) and reply_obj.get("message_id") else ""
    text = msg.get("text") if isinstance(msg.get("text"), str) else ""
    voice_obj = msg.get("voice") if isinstance(msg.get("voice"), dict) else None
    is_voice = bool(
        not is_service
        and not text
        and voice_obj
        and isinstance(voice_obj.get("file_id"), str)
        and voice_obj["file_id"].strip()
    )
    if not text and not is_voice:
        return None
    context: dict = {
        "chat_id": peer_id,
        "message_id": str(msg_id),
        "bot_id": str(session.get("bot_id") or ""),
        "sender_uid": sender_id,
        "sender_name": _display_name(sender_obj or {}),
    }
    if is_voice and voice_obj:
        context["voice_source"] = {
            "file_id": voice_obj["file_id"].strip(),
            "file_size": int(voice_obj.get("file_size") or 0),
        }
    return Inbound(
        id=str(msg_id),
        kind="message",
        scope=scope,
        peer=peer_id,
        sender=sender_id,
        name=_display_name(sender_obj or {}),
        text="" if is_voice else text,
        voice=is_voice,
        mentioned=_is_group_mentioned(session, msg, text) if scope == "group" else False,
        quote=quote,
        forwarded=forwarded,
        source_kind=source_kind,
        at=float(msg.get("date") or 0),
        context=context,
    )


def _decode_update(session: dict, update: dict) -> Inbound | None:
    if not isinstance(update, dict):
        return None
    if isinstance(update.get("callback_query"), dict):
        return _decode_callback(session, update["callback_query"])
    if isinstance(update.get("my_chat_member"), dict) and isinstance(update.get("update_id"), int):
        return _decode_membership(update["update_id"], update["my_chat_member"])
    if isinstance(update.get("message"), dict):
        return _decode_message(session, update["message"])
    return None


class TelegramChannel(SocialAdapter):
    meta = PluginMeta(id="telegram", name="Telegram 机器人", domain="channel", capabilities=["social"])
    image_mimes = ("image/png", "image/jpeg", "image/gif", "image/webp")

    def __init__(self, transport=None):
        self.http = SocialHTTP(transport)
        self.declare_interactions()

    def social_profile(self) -> SocialProfile:
        return SocialProfile(
            id=self.meta.id,
            platform=self.meta.id,
            name=self.meta.name,
            description="Telegram 官方 Bot API 渠道。支持轮询或密钥验签回调、单聊与群聊、引用、图片、语音及交互确认按钮，不支持实时电话。",
            fields=[
                LoginField(key="bot_token", label="Bot Token", secret=True),
                LoginField(
                    key="webhook_secret",
                    label="回调密钥（可选，启用 Webhook 时必填）",
                    secret=True,
                    required=False,
                    placeholder="用于校验 X-Telegram-Bot-Api-Secret-Token",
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
                "image_direct",
                "image_group",
                "gif_direct",
                "gif_group",
                "voice_direct",
                "voice_group",
                "receive_voice_direct",
                "receive_voice_group",
                "inline_buttons",
            ],
            polling=True,
            webhook=True,
            voice_codec="mp3",
        )

    def _bot_url(self, token: str, method: str) -> str:
        return f"{_API}/bot{token}/{method}"

    async def login(self, fields: dict[str, str], session: dict) -> Login:
        token = required(fields, "bot_token")
        if not _TOKEN_RE.fullmatch(token):
            raise ValueError("Telegram Bot Token 格式无效")
        webhook_secret = (fields.get("webhook_secret") or "").strip()
        if webhook_secret and not re.fullmatch(r"[A-Za-z0-9_-]{8,256}", webhook_secret):
            raise ValueError("Telegram 回调密钥仅支持 8–256 位字母、数字、下划线或连字符")
        status, data = await self.http.request("GET", self._bot_url(token, "getMe"))
        if status == 401:
            raise SessionExpired
        result = data.get("result") if isinstance(data.get("result"), dict) else None
        if status != 200 or data.get("ok") is not True or not result or result.get("is_bot") is not True:
            raise ValueError("无法核实 Telegram 机器人身份")
        bot_id = str(result.get("id") or "").strip()
        if not bot_id.isdigit():
            raise ValueError("Telegram 机器人编号无效")
        username = str(result.get("username") or "").strip()
        name = _display_name(result) or self.meta.name
        return Login(
            state="connected",
            session={
                "bot_token": token,
                "bot_id": bot_id,
                "username": username,
                "webhook_secret": webhook_secret,
            },
            account_id=bot_id,
            name=name,
            capabilities=self.social_profile().capabilities,
        )

    async def poll(self, session: dict, cursor: str) -> Batch:
        token = required(session, "bot_token")
        offset = int(cursor) if (cursor and cursor.isdigit()) else 0
        status, data = await self.http.request(
            "POST",
            self._bot_url(token, "getUpdates"),
            data={
                "offset": offset,
                "timeout": 25,
                "allowed_updates": ["message", "callback_query", "my_chat_member"],
            },
            timeout=35,
        )
        if status == 401:
            raise SessionExpired
        if status != 200 or data.get("ok") is not True or not isinstance(data.get("result"), list):
            raise ValueError("Telegram 轮询拉取失败")
        events: list[Inbound] = []
        next_offset = offset
        for update in data["result"]:
            if isinstance(update, dict) and isinstance(update.get("update_id"), int):
                next_offset = max(next_offset, update["update_id"] + 1)
            event = _decode_update(session, update)
            if event is not None:
                events.append(event)
        next_cursor = str(next_offset) if next_offset else cursor
        return Batch(events=events, cursor=next_cursor)

    async def callback(self, session: dict, headers: dict[str, str], body: bytes) -> Webhook:
        secret = str(session.get("webhook_secret") or "")
        if not secret:
            return Webhook(status=403)
        lower = {k.lower(): v for k, v in headers.items()}
        provided = lower.get("x-telegram-bot-api-secret-token", "")
        if not provided or not secrets.compare_digest(secret, provided):
            return Webhook(status=403)
        try:
            update = json.loads(body)
        except ValueError:
            return Webhook(status=400)
        event = _decode_update(session, update)
        return Webhook(events=[event] if event else [], status=200, body={"ok": True})

    async def download_voice(self, session: dict, context: dict) -> VoiceInput:
        source = context.get("voice_source")
        if not isinstance(source, dict) or not isinstance(source.get("file_id"), str) or not source["file_id"]:
            raise ValueError("Telegram 语音来源无效")
        token = required(session, "bot_token")
        status, data = await self.http.request(
            "POST",
            self._bot_url(token, "getFile"),
            data={"file_id": source["file_id"]},
        )
        if status == 401:
            raise SessionExpired
        result = data.get("result") if isinstance(data.get("result"), dict) else None
        file_path = str((result or {}).get("file_path") or "")
        if status != 200 or data.get("ok") is not True or not _SAFE_FILE_PATH_RE.fullmatch(file_path) or ".." in file_path:
            raise ValueError("无法定位 Telegram 语音文件")
        content = await download_media(
            self.http.transport,
            f"{_API}/file/bot{token}/{file_path}",
            limit=MAX_SOCIAL_VOICE_BYTES,
        )
        return VoiceInput(content=content)

    async def answer_callback(self, session: dict, callback_query_id: str, text: str = "") -> None:
        if not callback_query_id:
            return
        token = required(session, "bot_token")
        await self.http.request(
            "POST",
            self._bot_url(token, "answerCallbackQuery"),
            data={"callback_query_id": callback_query_id, "text": text[:180]},
            timeout=10,
        )

    async def send(self, session: dict, message: Outbound, before_send: BeforeSend) -> Delivery:
        if not self.accepts_content(message):
            return Delivery(state="rejected", reason="Telegram 不支持当前消息内容组合")
        if not _CHAT_ID_RE.fullmatch(message.peer):
            return Delivery(state="rejected", reason="Telegram 会话编号格式无效")
        token = required(session, "bot_token")
        if message.quote and (not message.reply_to or not message.reply_to.isdigit()):
            return Delivery(state="rejected", reason="Telegram 引用缺少有效的原消息编号")
        mention_label = ""
        if message.mention:
            context = message.context
            if (message.scope != "group" or not _USER_ID_RE.fullmatch(message.mention)
                    or not message.reply_to or context.get("message_id") != message.reply_to
                    or context.get("chat_id") != message.peer or context.get("bot_id") != session.get("bot_id")
                    or context.get("sender_uid") != message.mention):
                return Delivery(state="rejected", reason="Telegram 提及缺少已核实的群消息发送人")
            name = str(context.get("sender_name") or "").strip() or message.mention
            mention_label = "@" + name

        try:
            if message.voice:
                form = {"chat_id": message.peer, "duration": str(max(1, round(message.voice.duration_ms / 1000)))}
                files = {"audio": ("voice.mp3", message.voice.content, "audio/mpeg")}
                status, data = await self.http.request(
                    "POST",
                    self._bot_url(token, "sendAudio"),
                    form=form,
                    files=files,
                    before_send=before_send,
                )
            elif message.image:
                is_gif = message.image.mime == "image/gif"
                method = "sendAnimation" if is_gif else "sendPhoto"
                field = "animation" if is_gif else "photo"
                ext = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}.get(
                    message.image.mime, "bin"
                )
                form = {"chat_id": message.peer}
                files = {field: (f"image.{ext}", message.image.content, message.image.mime)}
                status, data = await self.http.request(
                    "POST",
                    self._bot_url(token, method),
                    form=form,
                    files=files,
                    before_send=before_send,
                )
            else:
                payload: dict = {"chat_id": message.peer, "text": message.text}
                if mention_label:
                    payload["text"] = mention_label + " " + message.text
                    payload["entities"] = [{
                        "type": "text_link", "offset": 0, "length": len(mention_label.encode("utf-16-le")) // 2,
                        "url": f"tg://user?id={message.mention}",
                    }]
                if message.quote and message.reply_to:
                    payload["reply_parameters"] = {"message_id": int(message.reply_to)}
                if message.buttons:
                    payload["reply_markup"] = {
                        "inline_keyboard": [
                            [{"text": btn.label, "callback_data": btn.callback_data} for btn in row]
                            for row in message.buttons
                        ]
                    }
                status, data = await self.http.request(
                    "POST",
                    self._bot_url(token, "sendMessage"),
                    data=payload,
                    before_send=before_send,
                )
        except TransportError:
            return Delivery(state="uncertain", reason="Telegram 发送结果待核对")

        if status == 401:
            raise SessionExpired
        if status >= 500:
            return Delivery(state="uncertain", reason="Telegram 服务暂不可用，结果待核对")
        result = data.get("result") if isinstance(data.get("result"), dict) else None
        if status == 200 and data.get("ok") is True and result and result.get("message_id") is not None:
            if mention_label:
                verified = str((result.get("chat") or {}).get("id") or "") == message.peer and any(
                    isinstance(entity, dict) and entity.get("type") == "text_mention"
                    and str((entity.get("user") or {}).get("id") or "") == message.mention
                    and entity.get("offset") == 0
                    and _entity_text(result.get("text", ""), entity.get("offset"), entity.get("length")) == mention_label
                    for entity in result.get("entities") or ()
                )
                verified = verified and result.get("text") == mention_label + " " + message.text
                if message.quote:
                    verified = verified and str((result.get("reply_to_message") or {}).get("message_id") or "") == message.reply_to
                if not verified:
                    return Delivery(state="uncertain", receipt=str(result["message_id"]), reason="Telegram 未核实原消息的真实提及")
            return Delivery(state="verified", receipt=str(result["message_id"]))
        if 400 <= status < 500 or data.get("ok") is False:
            return Delivery(state="rejected", reason=f"Telegram 拒绝发送（{data.get('error_code', status)}）")
        return Delivery(state="uncertain", reason="Telegram 回执不完整")


def register_builtin_telegram_channels(registry) -> None:
    registry.register(TelegramChannel())
