"""Built-in visual channel plugins and Bilibili channel plugin implementations (L1)."""

from __future__ import annotations

from collections.abc import Mapping

from ....core.channel_plugins import (
    BUILTIN_VISUAL_CHANNEL_PROFILES,
    ChannelPlugin,
    ChannelPluginRegistry,
    VisualChannelProfile,
)
from ....core.plugins import PluginHealth, PluginMeta

_CHANNEL_DISPLAY_NAMES: dict[str, tuple[str, str]] = {
    "owner_chat": ("号主对话", "工作室本地/网页与号主直接对话的图文展示渠道。"),
    "bilibili_dynamic": ("B 站动态", "B 站公开动态发布渠道（支持最多 9 图、评论卡与证据配图）。"),
    "bilibili_comment": ("B 站评论", "B 站视频主评与楼内回复渠道（支持单图配图与表情）。"),
    "bilibili_dm": ("B 站私信", "B 站私信互动渠道（支持独立追发配图或表情）。"),
    "daily_digest": ("日常日报", "每日运营摘要与汇总播报展示渠道。"),
    "code_video": ("代码/技术视频", "面向视频成片产出的横屏视觉通道。"),
}


def _profile_capabilities(profile: VisualChannelProfile) -> list[str]:
    caps = [
        f"platform:{profile.platform}",
        f"latency:{profile.latency_budget}",
        f"delivery:{profile.delivery_style}",
        f"aspect:{profile.default_aspect_ratio}",
    ]
    if profile.deferred_generation_allowed:
        caps.append("deferred_generation")
    if profile.supports_comment_card:
        caps.append("comment_card")
    if profile.supports_evidence_plus_reaction:
        caps.append("evidence_plus_reaction")
    if profile.supports_generated_illustration:
        caps.append("generated_illustration")
    return caps


class BuiltinChannelPlugin:
    """Generic L1 ChannelPlugin wrapping a declared VisualChannelProfile."""

    def __init__(
        self,
        profile: VisualChannelProfile,
        *,
        name: str | None = None,
        description: str | None = None,
        version: str = "1.0.0",
        default_enabled: bool = True,
    ) -> None:
        self._profile = profile.model_copy(deep=True)
        default_name, default_desc = _CHANNEL_DISPLAY_NAMES.get(
            self._profile.channel_id,
            (self._profile.channel_id, f"Visual channel plugin for {self._profile.platform}."),
        )
        self.meta = PluginMeta(
            id=self._profile.channel_id,
            domain="channel",
            name=name or default_name,
            version=version,
            description=description if description is not None else default_desc,
            default_enabled=default_enabled,
            requires=[],
            capabilities=_profile_capabilities(self._profile),
            origin="builtin",
        )

    def visual_profile(self) -> VisualChannelProfile:
        """Return a defensive copy of the channel's declared visual profile."""
        return self._profile.model_copy(deep=True)

    def health(self) -> PluginHealth:
        """Return nominal ready health snapshot for this channel plugin."""
        return PluginHealth(
            plugin_id=self.meta.id,
            domain="channel",
            enabled=True,
            status="ready",
            reason="",
        )


class BilibiliChannelPlugin(BuiltinChannelPlugin):
    """Bilibili-platform visual channel plugin conforming to L0 ChannelPlugin."""

    def __init__(
        self,
        profile: VisualChannelProfile,
        *,
        name: str | None = None,
        description: str | None = None,
        version: str = "1.0.0",
        default_enabled: bool = True,
    ) -> None:
        if profile.platform != "bilibili":
            raise ValueError(f"BilibiliChannelPlugin requires platform='bilibili', got {profile.platform!r}")
        super().__init__(
            profile,
            name=name,
            description=description,
            version=version,
            default_enabled=default_enabled,
        )


def build_builtin_channel_plugin(profile: VisualChannelProfile) -> ChannelPlugin:
    """Instantiate the appropriate ChannelPlugin implementation for a built-in profile."""
    if profile.platform == "bilibili":
        return BilibiliChannelPlugin(profile)
    return BuiltinChannelPlugin(profile)


def register_builtin_channel_plugins(
    registry: ChannelPluginRegistry,
    *,
    profiles: Mapping[str, VisualChannelProfile] | None = None,
    replace: bool = False,
) -> list[PluginMeta]:
    """Register all built-in visual channel plugins (Bilibili + studio/video) into registry."""
    source = profiles if profiles is not None else BUILTIN_VISUAL_CHANNEL_PROFILES
    registered: list[PluginMeta] = []
    for profile in source.values():
        plugin = build_builtin_channel_plugin(profile)
        registered.append(registry.register(plugin, replace=replace))
    return registered
