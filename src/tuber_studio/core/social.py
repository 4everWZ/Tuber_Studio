"""Conversation transports extend the channel registry, independently of visual delivery."""

from typing import Any, Literal, Protocol

from pydantic import Field, model_validator

from .channel_plugins import ChannelCapabilities, ChannelPlugin, VisualChannelProfile
from .inbound import InboundKind
from .models import MAX_MEME_BYTES, StrictModel
from .plugins import PluginHealth, PluginMeta

MAX_SOCIAL_VOICE_BYTES = 5 * 1024 * 1024
MAX_SOCIAL_VOICE_MS = 60_000
SOCIAL_VOICE_SPEED = 1.25
Scope = Literal["direct", "group"]


class SessionExpired(Exception):
    """The remote service has withdrawn this identity."""


class LoginField(StrictModel):
    key: str
    label: str
    secret: bool = False
    required: bool = True
    placeholder: str = ""


class SocialProfile(StrictModel):
    id: str
    name: str
    platform: str
    description: str
    fields: list[LoginField] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)
    polling: bool = False
    webhook: bool = False
    voice_codec: Literal["", "wav", "mp3", "silk"] = ""


class Login(StrictModel):
    state: Literal["pending", "connected"]
    session: dict
    account_id: str = Field(default="", max_length=256)
    name: str = ""
    capabilities: list[str] = Field(default_factory=list)
    qr_url: str = ""
    reason: str = ""


class SocialActionButton(StrictModel):
    label: str = Field(min_length=1, max_length=64)
    callback_data: str = Field(min_length=1, max_length=64)


class Inbound(StrictModel):
    id: str = Field(min_length=1, max_length=256)
    scope: Scope
    peer: str = Field(min_length=1, max_length=256)
    sender: str = Field(min_length=1, max_length=256)
    text: str = Field(default="", max_length=20000)
    name: str = Field(default="", max_length=256)
    mentioned: bool = False
    quote: str = Field(default="", max_length=256)
    forwarded: bool = False
    voice: bool = False
    kind: Literal["message", "joined", "left", "revoked", "callback"] = "message"
    callback_data: str = Field(default="", max_length=256)
    callback_query_id: str = Field(default="", max_length=256)
    # Existing typed message adapters vouch for the authenticated session scope.
    # A transport carrying mixed events must classify notices before this boundary.
    source_kind: InboundKind = Field(default_factory=lambda data: (
        InboundKind.GROUP if data.get("scope") == "group" else InboundKind.USER
    ))
    at: float = Field(0, ge=0, allow_inf_nan=False)
    context: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_sender(self):
        if self.kind in {"joined", "left", "revoked"}:
            self.source_kind = InboundKind.SYSTEM
        elif self.kind == "callback":
            if not self.callback_data:
                raise ValueError("回调事件缺少动作载荷")
            if self.source_kind in (InboundKind.USER, InboundKind.GROUP) and (
                (self.source_kind == InboundKind.GROUP) != (self.scope == "group")
            ):
                raise ValueError("消息来源与会话类型不一致")
            if self.scope == "direct" and self.sender != self.peer:
                raise ValueError("私聊发送人不匹配")
        elif self.conversational and (self.source_kind == InboundKind.GROUP) != (self.scope == "group"):
            raise ValueError("消息来源与会话类型不一致")
        if self.kind == "message" and self.scope == "direct" and self.sender != self.peer:
            raise ValueError("私聊发送人不匹配")
        return self

    @property
    def conversational(self) -> bool:
        return self.kind == "message" and self.source_kind in (InboundKind.USER, InboundKind.GROUP)


class Batch(StrictModel):
    events: list[Inbound] = Field(default_factory=list)
    cursor: str = ""


class Webhook(StrictModel):
    events: list[Inbound] = Field(default_factory=list)
    status: int = 200
    body: dict = Field(default_factory=dict)


class SocialImage(StrictModel):
    """Only the registered identity and fingerprint survive for receipt lookup."""

    meme_id: str = Field(min_length=1)
    mime: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    content: bytes = Field(default=b"", exclude=True, repr=False, max_length=MAX_MEME_BYTES)


class VoiceInput(StrictModel):
    """Ephemeral authenticated platform transcript or encoded audio."""

    content: bytes = Field(default=b"", exclude=True, repr=False, max_length=MAX_SOCIAL_VOICE_BYTES)
    transcript: str = Field(default="", max_length=20000)

    @model_validator(mode="after")
    def one_source(self):
        if bool(self.content) == bool(self.transcript.strip()):
            raise ValueError("语音来源不完整或冲突")
        return self


class SocialVoice(StrictModel):
    codec: Literal["wav", "mp3", "silk"]
    duration_ms: int = Field(gt=0, le=MAX_SOCIAL_VOICE_MS)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    content: bytes = Field(default=b"", exclude=True, repr=False, max_length=MAX_SOCIAL_VOICE_BYTES)


class BeforeSend(Protocol):
    """Revalidate before staging media. Only the final submit consumes the write."""

    def __call__(self, *, upload: bool = False) -> None: ...


class Outbound(StrictModel):
    id: str
    scope: Scope
    peer: str
    text: str
    reply_to: str = ""
    quote: bool = False
    mention: str = ""
    context: dict = Field(default_factory=dict)
    image: SocialImage | None = None
    voice: SocialVoice | None = None
    buttons: list[list[SocialActionButton]] = Field(default_factory=list)

    @model_validator(mode="after")
    def voice_only(self):
        if self.voice and (self.image or self.mention or self.quote or self.buttons or not self.text.strip()):
            raise ValueError("语音只支持独立发送，需保留口播原文")
        if self.buttons and (self.image or not self.text.strip()):
            raise ValueError("交互按钮仅支持附带在正文消息上")
        return self


class Delivery(StrictModel):
    state: Literal["verified", "accepted", "uncertain", "rejected"]
    receipt: str = ""
    reason: str = ""


class OwnerChannelPermissions(StrictModel):
    chat: bool = False
    proactive_chat: bool = False
    group_chat: bool = False
    delegation: bool = False
    high_risk_confirmation: bool = False
    media: bool = False
    image_send: bool = False
    gif_send: bool = False
    voice_send: bool = False
    voice_receive: bool = False
    quote: bool = False
    mentions: bool = False
    mention_send: bool = False
    inline_buttons: bool = False
    incoming_calls: bool = False
    realtime_call: bool = False


class OwnerChannelGrant(StrictModel):
    channel: str
    platform: str
    enabled: bool
    connected: bool
    account_id: str = ""
    owner_uid: str = ""
    binding: str = ""
    epoch: str = ""
    thread_id: str = ""
    mode: Literal["manual", "draft", "auto"] = "manual"
    capabilities: list[str] = Field(default_factory=list)
    permissions: OwnerChannelPermissions = Field(default_factory=OwnerChannelPermissions)
    override_active: bool = False
    override_expires_at: float | None = None


class OwnerAuthorizationView(StrictModel):
    scope_key: str
    account_id: str
    character_id: str
    character_version: str
    preferred_contact_channel: str = ""
    studio_incoming_calls: bool = False
    emergency: bool = False
    channels: list[OwnerChannelGrant] = Field(default_factory=list)


class VerifiedDirectMessageEvent(StrictModel):
    event_id: str
    wire_id: str
    channel: str
    platform: str
    account_id: str
    scope_key: str
    thread_id: str
    owner_uid: str
    binding: str
    epoch: str
    text: str
    voice: bool = False
    quoted: bool = False
    forwarded: bool = False
    at: float
    is_approval_response: bool = False


class ProactiveDeliveryRequest(StrictModel):
    request_id: str = Field(min_length=1, max_length=256)
    reason: str = Field(min_length=1, max_length=4000)
    matter_id: str = Field(default="", max_length=256)
    task_source: str = Field(default="", max_length=256)
    channel: str = Field(default="", max_length=64)
    origin_thread_id: str = Field(default="", max_length=256)
    text: str = Field(default="", max_length=4000)
    meme_id: str = Field(default="", max_length=256)
    voice: bool = False
    expires_at: float | None = Field(default=None, gt=0)
    expected_binding: str = Field(default="", max_length=128)
    expected_epoch: str = Field(default="", max_length=128)


class ProactiveDeliveryReceipt(StrictModel):
    request_id: str
    channel: str
    thread_id: str
    message_id: str
    state: Literal["verified", "accepted", "uncertain", "rejected"]
    receipt: str = ""
    reason: str = ""
    binding: str = ""
    epoch: str = ""
    matter_id: str = ""
    task_source: str = ""
    at: float = 0.0


class SocialChannel(ChannelPlugin, Protocol):
    def social_profile(self) -> SocialProfile: ...
    async def login(self, fields: dict[str, str], session: dict) -> Login: ...
    async def poll(self, session: dict, cursor: str) -> Batch: ...
    async def callback(self, session: dict, headers: dict[str, str], body: bytes) -> Webhook: ...
    async def download_voice(self, session: dict, context: dict) -> VoiceInput: ...
    async def send(self, session: dict, message: Outbound, before_send: BeforeSend) -> Delivery: ...
    async def readback(self, session: dict, message: Outbound, receipt: str) -> Delivery: ...
    async def logout(self, session: dict) -> None: ...


class SocialAdapter:
    """Safe defaults for optional transport capabilities."""

    meta: PluginMeta
    image_mimes: tuple[str, ...] = ()
    image_bytes: int = MAX_MEME_BYTES

    def social_profile(self) -> SocialProfile:
        raise NotImplementedError

    def declare_interactions(self) -> None:
        """Publish interaction capabilities from the same profile used for session grants."""
        capabilities = set(self.social_profile().capabilities)
        interactions = ChannelCapabilities(
            inbound_mentions="mentions" in capabilities,
            structured_mentions="mention_send" in capabilities,
            threaded_replies="quote" in capabilities,
            readback="readback" in capabilities,
        )
        self.meta = self.meta.model_copy(update={
            "capabilities": list(dict.fromkeys(self.meta.capabilities + interactions.tags())),
        })

    def visual_profile(self) -> VisualChannelProfile:
        profile = self.social_profile()
        return VisualChannelProfile(
            channel_id=self.meta.id,
            platform=profile.platform,
            latency_budget="fast_preferred",
            max_attachments=int(bool(self.image_mimes)),
            allowed_mimes=list(self.image_mimes),
            max_bytes=self.image_bytes,
            supports_image_only=bool(self.image_mimes),
            supports_image_with_text=False,
            supports_generated_illustration=False,
        )

    def accepts_content(self, message: Outbound) -> bool:
        profile = self.social_profile()
        if message.buttons:
            if (
                "inline_buttons" not in profile.capabilities
                or message.image
                or message.voice
                or not message.text.strip()
            ):
                return False
        if message.voice:
            return bool(
                message.voice.content
                and message.voice.codec == profile.voice_codec
                and f"voice_{message.scope}" in profile.capabilities
            )
        image = message.image
        if not image:
            return bool(message.text.strip())
        return bool(
            image.content
            and not message.mention
            and not message.quote
            and self.visual_profile().allows_image(
                image.mime, with_text=bool(message.text), size=len(image.content)
            )
        )

    def health(self) -> PluginHealth:
        return PluginHealth(plugin_id=self.meta.id, domain="channel", enabled=True, status="ready")

    async def download_voice(self, session: dict, context: dict) -> VoiceInput:
        raise ValueError("渠道未提供语音读取")

    async def answer_callback(self, session: dict, callback_query_id: str, text: str = "") -> None:
        return None

    async def poll(self, session, cursor):
        return Batch(cursor=cursor)

    async def callback(self, session, headers, body):
        return Webhook(status=404)

    async def readback(self, session, message, receipt):
        return Delivery(state="uncertain", receipt=receipt, reason="此渠道无法核实原消息")

    async def logout(self, session):
        return None
