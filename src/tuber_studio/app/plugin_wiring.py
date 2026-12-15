"""L4 runtime plugin hub assembly across all L0 Everything Plugin domains."""

from __future__ import annotations

from typing import Any

from ..core.channel_plugins import ChannelPluginRegistry
from ..core.plugins import PluginDomain, PluginHub, PluginRegistry
from ..infra.platforms.bilibili.channel_plugin import register_builtin_channel_plugins
from ..live.plugins.registry import LivePluginRegistryAdapter

_GENERIC_DOMAINS: tuple[PluginDomain, ...] = (
    "observation",
    "meme_source",
    "image_backend",
    "video_template",
    "video_media_slot",
    "video_audio_pack",
    "skill",
)


def build_runtime_plugin_hub(runtime: Any) -> PluginHub:
    """Build and populate the unified L0 PluginHub for a Runtime instance."""
    store = getattr(runtime, "store", None)
    hub = PluginHub()

    channel_registry = ChannelPluginRegistry(store=store)
    register_builtin_channel_plugins(channel_registry)
    hub.register_registry("channel", channel_registry)

    for domain in _GENERIC_DOMAINS:
        hub.register_registry(domain, PluginRegistry(domain, store=store))

    live_session = getattr(runtime, "live", None)
    live_plugins = getattr(live_session, "plugin_registry", None) or getattr(live_session, "plugins", None)
    if live_plugins is not None:
        hub.register_adapter(
            "live",
            LivePluginRegistryAdapter(
                live_plugins,
                host_provider=lambda: getattr(runtime, "live", None),
            ),
        )

    return hub
