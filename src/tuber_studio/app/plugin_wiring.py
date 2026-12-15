"""L4 runtime plugin hub assembly across all L0 Everything Plugin domains."""

from __future__ import annotations

from typing import Any

from ..agent.observations.registry import (
    ObservationPluginRegistry,
    register_builtin_observation_plugins,
)
from ..core.channel_plugins import ChannelPluginRegistry
from ..core.plugins import PluginDomain, PluginHub, PluginRegistry
from ..infra.platforms.bilibili.channel_plugin import register_builtin_channel_plugins
from ..live.plugins.registry import LivePluginRegistryAdapter
from ..persona.memory.observations import ObservationLedger

_GENERIC_DOMAINS: tuple[PluginDomain, ...] = (
    "meme_source",
    "image_backend",
    "video_template",
    "video_media_slot",
    "video_audio_pack",
    "skill",
)


def _runtime_snapshot(runtime: Any) -> dict[str, Any]:
    hub = getattr(runtime, "plugins", None)
    enabled_plugins: list[str] = []
    if hub is not None and callable(getattr(hub, "list_all_health", None)):
        enabled_plugins = sorted(h.plugin_id for h in hub.list_all_health() if h.enabled)
    adapters: list[str] = ["studio"]
    if getattr(runtime, "browsing", None) is not None or getattr(runtime, "account", None) is not None:
        adapters.append("bilibili")
    if getattr(runtime, "live", None) is not None:
        adapters.append("live")
    return {
        "enabled_plugins": enabled_plugins,
        "mounted_adapters": adapters,
    }


def build_runtime_plugin_hub(runtime: Any) -> PluginHub:
    """Build and populate the unified L0 PluginHub for a Runtime instance."""
    store = getattr(runtime, "store", None)
    hub = PluginHub()

    channel_registry = ChannelPluginRegistry(store=store)
    register_builtin_channel_plugins(channel_registry)
    hub.register_registry("channel", channel_registry)

    ledger = (
        ObservationLedger(store)
        if store is not None and getattr(store, "db", None) is not None
        else None
    )
    runtime.observation_ledger = ledger
    observation_registry = ObservationPluginRegistry(store=store)
    register_builtin_observation_plugins(
        observation_registry,
        ledger=ledger,
        store=store,
        browsing_provider=lambda: getattr(runtime, "browsing", None),
        settings=getattr(runtime, "settings", None),
        runtime_snapshot_provider=lambda: _runtime_snapshot(runtime),
    )
    hub.register_registry("observation", observation_registry)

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
