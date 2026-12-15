"""L0 contracts, built-in profiles, and registry for visual channel plugins."""

from __future__ import annotations

from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import Field

from .models import MAX_MEME_BYTES, StrictModel
from .plugins import PluginHealth, PluginMeta, PluginRegistry

LatencyBudget = Literal["instant_only", "fast_preferred", "async_ok"]
DeliveryStyle = Literal["bundled", "separate_message"]
AspectRatio = Literal["1:1", "3:4", "4:3", "16:9", "9:16"]
MemeScope = Literal["all_channels", "interaction_only"]

_DEFAULT_IMAGE_MIMES = ["image/png", "image/jpeg", "image/webp", "image/gif"]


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
    default_aspect_ratio: AspectRatio = "1:1"


@runtime_checkable
class ChannelPlugin(Protocol):
    """Protocol implemented by pluggable visual delivery channels."""

    meta: PluginMeta

    def visual_profile(self) -> VisualChannelProfile: ...
    def health(self) -> PluginHealth: ...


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
    "bilibili_comment": VisualChannelProfile(
        channel_id="bilibili_comment",
        platform="bilibili",
        latency_budget="async_ok",
        deferred_generation_allowed=False,
        delivery_style="bundled",
        max_attachments=1,
        allowed_meme_scopes=["all_channels", "interaction_only"],
    ),
    "bilibili_dm": VisualChannelProfile(
        channel_id="bilibili_dm",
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

    def resolve_visual_profile(self, channel_id: str) -> VisualChannelProfile:
        """Resolve visual profile from enabled plugins first, then built-in channel profiles."""
        direct = self.get(channel_id)
        if direct is not None and self.is_enabled(channel_id):
            ok, result, error = self.run_isolated(channel_id, direct.visual_profile)
            if ok and result is not None:
                return VisualChannelProfile.model_validate(result)
            if channel_id not in BUILTIN_VISUAL_CHANNEL_PROFILES:
                raise ValueError(f"Failed to resolve channel profile {channel_id!r}: {error}")

        for plugin in self.enabled_plugins():
            pid = plugin.meta.id
            if pid == channel_id:
                continue
            ok, result, _ = self.run_isolated(pid, plugin.visual_profile)
            if ok and result is not None:
                profile = VisualChannelProfile.model_validate(result)
                if profile.channel_id == channel_id:
                    return profile

        builtin = BUILTIN_VISUAL_CHANNEL_PROFILES.get(channel_id)
        if builtin is not None:
            return builtin.model_copy(deep=True)
        raise ValueError(f"Unknown visual channel profile: {channel_id!r}")
