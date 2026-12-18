"""Conversation transports extend the channel registry, independently of visual delivery."""

from collections.abc import Callable
from typing import Any, Literal, Protocol

from pydantic import Field, model_validator

from .channel_plugins import ChannelPlugin, VisualChannelProfile
from .models import StrictModel
from .plugins import PluginHealth, PluginMeta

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


class Login(StrictModel):
    state: Literal["pending", "connected"]
    session: dict
    account_id: str = Field(default="", max_length=256)
    name: str = ""
    capabilities: list[str] = Field(default_factory=list)
    qr_url: str = ""
    reason: str = ""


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
    kind: Literal["message", "joined", "left", "revoked"] = "message"
    at: float = Field(0, ge=0, allow_inf_nan=False)
    context: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_sender(self):
        if self.kind == "message" and self.scope == "direct" and self.sender != self.peer:
            raise ValueError("私聊发送人不匹配")
        return self


class Batch(StrictModel):
    events: list[Inbound] = Field(default_factory=list)
    cursor: str = ""


class Webhook(StrictModel):
    events: list[Inbound] = Field(default_factory=list)
    status: int = 200
    body: dict = Field(default_factory=dict)


class Outbound(StrictModel):
    id: str
    scope: Scope
    peer: str
    text: str
    reply_to: str = ""
    quote: bool = False
    mention: str = ""
    context: dict = Field(default_factory=dict)


class Delivery(StrictModel):
    state: Literal["verified", "accepted", "uncertain", "rejected"]
    receipt: str = ""
    reason: str = ""


class SocialChannel(ChannelPlugin, Protocol):
    def social_profile(self) -> SocialProfile: ...
    async def login(self, fields: dict[str, str], session: dict) -> Login: ...
    async def poll(self, session: dict, cursor: str) -> Batch: ...
    async def callback(self, session: dict, headers: dict[str, str], body: bytes) -> Webhook: ...
    async def send(self, session: dict, message: Outbound, before_send: Callable[[], None]) -> Delivery: ...
    async def readback(self, session: dict, message: Outbound, receipt: str) -> Delivery: ...
    async def logout(self, session: dict) -> None: ...


class SocialAdapter:
    """Safe defaults for optional transport capabilities."""

    meta: PluginMeta

    def social_profile(self) -> SocialProfile:
        raise NotImplementedError

    def visual_profile(self) -> VisualChannelProfile:
        profile = self.social_profile()
        return VisualChannelProfile(
            channel_id=self.meta.id,
            platform=profile.platform,
            latency_budget="fast_preferred",
            max_attachments=0,
            allowed_mimes=[],
            supports_generated_illustration=False,
        )

    def health(self) -> PluginHealth:
        return PluginHealth(plugin_id=self.meta.id, domain="channel", enabled=True, status="ready")

    async def poll(self, session, cursor):
        return Batch(cursor=cursor)

    async def callback(self, session, headers, body):
        return Webhook(status=404)

    async def readback(self, session, message, receipt):
        return Delivery(state="uncertain", receipt=receipt, reason="此渠道无法核实原消息")

    async def logout(self, session):
        return None
