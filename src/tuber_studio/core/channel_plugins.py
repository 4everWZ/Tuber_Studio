"""L0 visual channels and optional isolated, receipt-backed delivery contracts."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import Field

from .errors import PlatformRejected
from .models import MAX_MEME_BYTES, StrictModel
from .plugins import PluginHealth, PluginMeta, PluginRegistry

LatencyBudget = Literal["instant_only", "fast_preferred", "async_ok"]
DeliveryStyle = Literal["bundled", "separate_message"]
AspectRatio = Literal["1:1", "3:4", "4:3", "16:9", "9:16"]
MemeScope = Literal["all_channels", "interaction_only"]

_DEFAULT_IMAGE_MIMES = ["image/png", "image/jpeg", "image/webp", "image/gif"]
VIDEO_COMMENT_CHANNEL = "bilibili_comment"


class VisualChannelProfile(StrictModel):
    """Declarative visual capability, latency, and delivery constraints for a channel."""

    channel_id: str = Field(min_length=1, max_length=64)
    platform: str = Field(min_length=1, max_length=64)
    latency_budget: LatencyBudget
    deferred_generation_allowed: bool = False
    delivery_style: DeliveryStyle = "bundled"
    max_attachments: int = Field(default=1, ge=0, le=9)
    allowed_meme_scopes: list[MemeScope] = Field(default_factory=lambda: ["all_channels", "interaction_only"])
    allowed_mimes: list[str] = Field(default_factory=lambda: list(_DEFAULT_IMAGE_MIMES))
    max_bytes: int = Field(default=MAX_MEME_BYTES, ge=0)
    meme_send_rate_cap: int = Field(default=0, ge=0)
    supports_comment_card: bool = False
    supports_evidence_plus_reaction: bool = False
    supports_generated_illustration: bool = True
    supports_image_only: bool = False
    supports_image_with_text: bool = True
    supports_native_emoji: bool = False
    supports_like: bool = False
    supports_dislike: bool = False
    default_aspect_ratio: AspectRatio = "1:1"

    def allows_image(self, mime: str, *, with_text: bool, size: int = 0) -> bool:
        return (
            self.max_attachments > 0 and self.max_bytes > 0 and 0 <= size <= self.max_bytes
            and mime in self.allowed_mimes
            and (self.supports_image_with_text if with_text else self.supports_image_only)
        )


@runtime_checkable
class ChannelPlugin(Protocol):
    """Protocol implemented by pluggable visual delivery channels."""

    meta: PluginMeta

    def visual_profile(self) -> VisualChannelProfile: ...
    def health(self) -> PluginHealth: ...


class PrivateIdentityChannel(ChannelPlugin, Protocol):
    """An opt-in private channel reads only the role's verified account bindings."""

    def bound_owner_uids(self, character: dict) -> tuple[str, ...]: ...


class ScopedVisualChannel(ChannelPlugin, Protocol):
    """An optional destination-specific restriction on the static visual profile."""

    def visual_profile_for(self, *, account_id: str, position: str) -> VisualChannelProfile: ...


class ChannelCapabilities(StrictModel):
    """Declared delivery operations. Availability still requires a live preflight."""

    actions: tuple[str, ...] = ()
    inbound_mentions: bool = False
    structured_mentions: bool = False
    threaded_replies: bool = False
    readback: bool = False
    public_identity: bool = False
    public_source: bool = False

    def tags(self) -> list[str]:
        tags = [f"action:{name}" for name in self.actions]
        if self.inbound_mentions:
            tags.append("inbound_mentions")
        if self.structured_mentions:
            tags.append("structured_mentions")
        if self.threaded_replies:
            tags.append("threaded_replies")
        if self.readback:
            tags.append("receipt_readback")
        if self.public_identity:
            tags.append("public_identity")
        if self.public_source:
            tags.append("public_source")
        return tags


class ChannelIdentity(StrictModel):
    """Public display data for one exact account, independent of local grants."""

    uid: str = Field(min_length=1)
    name: str = Field(min_length=1)


class PublicShareChannel(ChannelPlugin, Protocol):
    """The public address on this channel, independent of any private endpoints."""

    def public_share_target(self, character: dict) -> ChannelIdentity | None: ...


class ChannelSource(StrictModel):
    """A resource and optionally one explicitly addressed item in its discussion."""

    resource_id: str = Field(min_length=1)
    platform_id: str = Field(min_length=1)
    title: str
    item_id: str | None = None
    root_id: str | None = None
    author_uid: str | None = None
    author_name: str = ""
    text: str = ""


@runtime_checkable
class ChannelReader(ChannelPlugin, Protocol):
    """Optional scoped reads. No inbox traversal or mutation is implied."""

    async def public_identity(self, uid: str) -> ChannelIdentity: ...
    async def public_source(self, resource_id: str, *, item_id: str | None, root_id: str | None = None) -> ChannelSource: ...


class ChannelResult(StrictModel):
    status: Literal["ready", "unsupported", "rejected", "accepted", "verified", "uncertain"]
    reason: str = ""
    receipt: dict[str, Any] | None = None
    verification: dict[str, Any] | None = None
    rejection_code: int | None = None


class _AuthorizationDenied(Exception):
    """The owning service will re-raise its original quota or authority error."""


@runtime_checkable
class ChannelWriter(ChannelPlugin, Protocol):
    """Optional protocol. A visual capability alone never enables external writes."""

    async def preflight(self, target: dict, text: str) -> ChannelResult: ...
    async def submit(self, target: dict, text: str, *, before_send: Callable) -> ChannelResult: ...
    async def reconcile(
        self, target: dict, *, author_uid: str, text: str, started_at: float, receipt: dict | None
    ) -> ChannelResult: ...


BUILTIN_VISUAL_CHANNEL_PROFILES: dict[str, VisualChannelProfile] = {
    "owner_chat": VisualChannelProfile(
        channel_id="owner_chat",
        platform="studio",
        latency_budget="fast_preferred",
        deferred_generation_allowed=True,
        delivery_style="separate_message",
        max_attachments=1,
        allowed_meme_scopes=["all_channels", "interaction_only"],
    ),
    "bilibili_dynamic": VisualChannelProfile(
        channel_id="bilibili_dynamic",
        supports_like=True,
        platform="bilibili",
        latency_budget="async_ok",
        deferred_generation_allowed=False,
        delivery_style="bundled",
        max_attachments=9,
        allowed_meme_scopes=["all_channels"],
        supports_comment_card=True,
        supports_evidence_plus_reaction=True,
        default_aspect_ratio="3:4",
    ),
    VIDEO_COMMENT_CHANNEL: VisualChannelProfile(
        channel_id=VIDEO_COMMENT_CHANNEL,
        supports_like=True,
        platform="bilibili",
        latency_budget="async_ok",
        deferred_generation_allowed=False,
        delivery_style="bundled",
        max_attachments=1,
        allowed_meme_scopes=["all_channels", "interaction_only"],
    ),
    "bilibili_dm": VisualChannelProfile(
        channel_id="bilibili_dm",
        supports_image_only=True,
        platform="bilibili",
        latency_budget="fast_preferred",
        deferred_generation_allowed=True,
        delivery_style="separate_message",
        max_attachments=1,
        allowed_meme_scopes=["all_channels", "interaction_only"],
    ),
    "daily_digest": VisualChannelProfile(
        channel_id="daily_digest",
        platform="studio",
        latency_budget="async_ok",
        deferred_generation_allowed=False,
        delivery_style="bundled",
        max_attachments=1,
        allowed_meme_scopes=["all_channels", "interaction_only"],
        default_aspect_ratio="3:4",
    ),
    "code_video": VisualChannelProfile(
        channel_id="code_video",
        platform="video",
        latency_budget="async_ok",
        deferred_generation_allowed=False,
        delivery_style="bundled",
        max_attachments=1,
        allowed_meme_scopes=["all_channels"],
        default_aspect_ratio="16:9",
    ),
}


class ChannelPluginRegistry(PluginRegistry[ChannelPlugin]):
    """Channel plugin registry with declarative built-in profile resolution fallback."""

    def __init__(self, *, store: Any = None) -> None:
        super().__init__("channel", store=store)

    def bind_social(self, directory):
        self._social_directory = directory

    def set_enabled(self, plugin_id: str, enabled: bool):
        result = super().set_enabled(plugin_id, enabled)
        directory = getattr(self, "_social_directory", None)
        if not enabled and directory and directory.account(plugin_id):
            directory.revoke(plugin_id)
        return result

    def private_endpoints(self, character):
        directory = getattr(self, "_social_directory", None)
        return directory.owner_endpoints(character) if directory else {}

    def relationship_links(self, character):
        directory = getattr(self, "_social_directory", None)
        return directory.relationships(character) if directory else {}

    def private_actors(self, character: dict) -> tuple[tuple[str, str], ...]:
        def read(plugin: PrivateIdentityChannel):
            try:
                platform = VisualChannelProfile.model_validate(plugin.visual_profile()).platform
                uids = plugin.bound_owner_uids(deepcopy(character))
                if not isinstance(uids, tuple) or not all(
                    isinstance(uid, str) and 0 < len(uid) <= 256 and uid.strip() == uid for uid in uids
                ):
                    raise ValueError
                return [(platform, uid) for uid in uids]
            except Exception:
                raise ValueError("invalid private channel binding") from None

        result = []
        for meta in self.list_meta():
            if "owner_private_identity" not in meta.capabilities or not self.is_enabled(meta.id):
                continue
            outcome = self.run_isolated(meta.id, read, self.get(meta.id))
            if outcome.ok:
                result.extend(outcome.result)
        result.extend(self.private_endpoints(character))
        return tuple(dict.fromkeys(result))

    def delivery_capabilities(self, channel_id: str) -> ChannelCapabilities:
        meta = self.get_meta(channel_id)
        tags = meta.capabilities if meta and self.is_enabled(channel_id) else []
        return ChannelCapabilities(
            actions=tuple(tag.removeprefix("action:") for tag in tags if tag.startswith("action:")),
            inbound_mentions="inbound_mentions" in tags,
            structured_mentions="structured_mentions" in tags,
            threaded_replies="threaded_replies" in tags,
            readback="receipt_readback" in tags,
            public_identity="public_identity" in tags,
            public_source="public_source" in tags,
        )

    def public_share_target(self, channel_id: str, character: dict) -> ChannelIdentity | None:
        """Project one optional destination. The owning domain still authorizes each action."""
        meta = self.get_meta(channel_id)
        if not meta or "public_share_target" not in meta.capabilities or not self.is_enabled(channel_id):
            return None
        caps = self.delivery_capabilities(channel_id)
        if not (caps.readback and caps.public_identity and caps.actions):
            return None

        def read(plugin: PublicShareChannel):
            try:
                value = plugin.public_share_target(deepcopy(character))
                if value is None:
                    return None
                identity = ChannelIdentity.model_validate(value)
                if not identity.uid.strip() or not identity.name.strip():
                    raise ValueError
                return identity
            except Exception:
                raise ValueError("invalid public channel binding") from None

        result = self.run_isolated(channel_id, read, self.get(channel_id))
        return result.result if result.ok else None

    async def _public_read(self, channel_id, method, key, timeout_seconds, **kwargs):
        plugin = self.get(channel_id)
        if plugin is None or not getattr(self.delivery_capabilities(channel_id), method):
            raise ValueError("渠道没有启用所需的公开读取能力")

        async def invoke():
            try:
                value = await getattr(plugin, method)(key, **kwargs)
                if method == "public_identity":
                    identity = ChannelIdentity.model_validate(value)
                    if identity.uid != key:
                        raise ValueError
                    return identity
                source = ChannelSource.model_validate(value)
                if (source.resource_id != key or source.item_id != kwargs["item_id"]
                        or (kwargs.get("root_id") is not None and source.root_id != kwargs["root_id"])):
                    raise ValueError
                return source
            except TimeoutError:
                raise TimeoutError("channel read timed out") from None
            except Exception:
                raise ValueError("channel read failed") from None

        result = await self.arun_isolated(channel_id, invoke, timeout_seconds=timeout_seconds)
        if not result.ok or not self.is_enabled(channel_id) or self.get(channel_id) is not plugin:
            raise ValueError("渠道没有核实指定公开来源")
        return result.result

    async def public_identity(self, channel_id, uid, *, timeout_seconds=30.0) -> ChannelIdentity:
        return await self._public_read(channel_id, "public_identity", uid, timeout_seconds)

    async def public_source(self, channel_id, resource_id, *, item_id=None, root_id=None, timeout_seconds=30.0) -> ChannelSource:
        kwargs = {"root_id": root_id} if root_id is not None else {}
        return await self._public_read(channel_id, "public_source", resource_id, timeout_seconds, item_id=item_id, **kwargs)

    async def _delivery_call(self, channel_id, plugin, method, target, timeout_seconds, **kwargs):
        capabilities = self.delivery_capabilities(channel_id)
        if not capabilities.actions or not capabilities.readback or self.get(channel_id) is not plugin:
            return ChannelResult(status="unsupported", reason="channel_unavailable")
        if "action" in target and target["action"] not in capabilities.actions:
            return ChannelResult(status="unsupported", reason="action_unavailable")
        if target.get("mentions") and not capabilities.structured_mentions:
            return ChannelResult(status="unsupported", reason="mentions_unavailable")

        async def invoke():
            try:
                incoming = deepcopy(target) if method == "preflight" else target
                result = ChannelResult.model_validate(await getattr(plugin, method)(incoming, **kwargs))
                if method == "preflight" and incoming != target:
                    raise ValueError("channel preflight mutated target")
                valid = {
                    "preflight": {"ready", "unsupported", "rejected"},
                    "submit": {"accepted", "uncertain", "unsupported", "rejected"},
                    "reconcile": {"verified", "uncertain", "unsupported"},
                }
                if result.status not in valid[method] or (
                    result.status in {"accepted", "verified"} and not result.receipt
                ):
                    raise ValueError
                return result
            except _AuthorizationDenied:
                return ChannelResult(status="rejected", reason="authorization_denied")
            except PlatformRejected as exc:
                if method == "submit":
                    return ChannelResult(status="rejected", reason="platform_rejected", rejection_code=exc.code)
                raise RuntimeError("channel read failed") from None
            except TimeoutError:
                raise TimeoutError("channel timeout") from None
            except Exception:
                # Raw plugin exceptions may contain credentials or private message bodies.
                raise RuntimeError("channel call failed") from None

        ok, result, error = await self.arun_isolated(channel_id, invoke, timeout_seconds=timeout_seconds)
        if ok:
            return result
        reason = "channel_timeout" if (error or "").startswith("TimeoutError") else "channel_failed"
        self.record_health(channel_id, "degraded", reason=reason)
        return ChannelResult(status="rejected" if method == "preflight" else "uncertain", reason=reason)

    async def preflight(self, channel_id, target, text, *, timeout_seconds=30.0) -> ChannelResult:
        return await self._delivery_call(
            channel_id, self.get(channel_id), "preflight", deepcopy(target), timeout_seconds, text=text
        )

    async def submit(self, channel_id, target, text, *, before_send, timeout_seconds=30.0) -> ChannelResult:
        """Guard the one write boundary. Never retry an operation whose outcome is unknown."""
        if not callable(before_send):
            return ChannelResult(status="rejected", reason="authorization_required")
        plugin = self.get(channel_id)
        snapshot = deepcopy(target)
        checked = await self.preflight(channel_id, snapshot, text, timeout_seconds=timeout_seconds)
        if checked.status != "ready":
            return checked
        outgoing = deepcopy(snapshot)
        authorized = closed = False
        denied = None

        def authorize():
            nonlocal authorized, denied
            if closed or authorized or denied is not None:
                raise ValueError("该提交凭据已失效")
            if not self.is_enabled(channel_id) or self.get(channel_id) is not plugin or outgoing != snapshot:
                raise ValueError("渠道或发送目标已变化")
            try:
                before_send()
            except Exception as exc:
                denied = exc
                raise _AuthorizationDenied from None
            authorized = True

        try:
            result = await self._delivery_call(
                channel_id, plugin, "submit", outgoing, timeout_seconds, text=text, before_send=authorize
            )
        finally:
            closed = True
        if denied is not None:
            raise denied
        if authorized and result.status not in {"accepted", "uncertain"} and result.rejection_code is None:
            return ChannelResult(status="uncertain", reason="missing_receipt")
        if not authorized and result.status in {"accepted", "uncertain"}:
            self.record_health(channel_id, "degraded", reason="write_not_authorized")
            return ChannelResult(status="rejected", reason=result.reason or "write_not_authorized")
        return result

    async def reconcile(self, channel_id, target, *, author_uid, text, started_at, receipt=None, timeout_seconds=30.0):
        """Read the original attempt only, independent of the current write transport."""
        return await self._delivery_call(
            channel_id, self.get(channel_id), "reconcile", deepcopy(target), timeout_seconds,
            author_uid=author_uid, text=text, started_at=started_at, receipt=deepcopy(receipt),
        )

    def read_visual_profile(
        self, plugin_id: str, *, account_id: str = "", position: str = "",
    ) -> VisualChannelProfile | None:
        """Keep invalid plugin output inside the same isolation boundary as raised errors."""
        if position and not self.is_enabled(plugin_id):
            return None

        def read():
            try:
                plugin = self.get(plugin_id)
                scoped = getattr(plugin, "visual_profile_for", None)
                if position and scoped:
                    value = scoped(account_id=account_id, position=position)
                else:
                    value = plugin.visual_profile()
                return VisualChannelProfile.model_validate(value)
            except Exception:
                raise ValueError("invalid channel profile") from None

        outcome = self.run_isolated(plugin_id, read)
        return outcome.result if outcome.ok else None

    def resolve_visual_profile(self, channel_id: str) -> VisualChannelProfile:
        """Resolve visual profile from enabled plugins first, then built-in channel profiles."""
        direct = self.get(channel_id)
        if direct is not None and self.is_enabled(channel_id):
            profile = self.read_visual_profile(channel_id)
            if profile is not None:
                return profile
            if channel_id not in BUILTIN_VISUAL_CHANNEL_PROFILES:
                raise ValueError(f"Failed to resolve channel profile {channel_id!r}")

        for plugin in self.enabled_plugins():
            pid = plugin.meta.id
            if pid == channel_id:
                continue
            profile = self.read_visual_profile(pid)
            if profile is not None and profile.channel_id == channel_id:
                return profile

        builtin = BUILTIN_VISUAL_CHANNEL_PROFILES.get(channel_id)
        if builtin is not None:
            return builtin.model_copy(deep=True)
        raise ValueError(f"Unknown visual channel profile: {channel_id!r}")
