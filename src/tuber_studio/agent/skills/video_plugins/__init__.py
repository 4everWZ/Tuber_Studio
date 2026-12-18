"""Pluggable Remotion templates, media slots, and audio packs (`VideoPluginHub`)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ....core.plugins import PluginHub, PluginMeta, PluginRegistry
from .builtin_templates import BuiltinVideoTemplatePlugin, register_builtin_video_templates
from .highlight import HighlightSlot
from .hub import (
    ALL_TEMPLATES,
    VideoPluginHub,
    get_video_plugin_hub,
    set_default_video_plugin_hub,
    set_hub_bootstrapper,
)
from .showcase import (
    FilesystemAudioPackPlugin,
    SocialThreadCardPlugin,
    UpdateSpotlightPlugin,
    VisualDirectorMediaSlotPlugin,
    register_showcase_video_plugins,
)

__all__ = [
    "ALL_TEMPLATES",
    "BuiltinVideoTemplatePlugin",
    "FilesystemAudioPackPlugin",
    "SocialThreadCardPlugin",
    "UpdateSpotlightPlugin",
    "VideoPluginHub",
    "VisualDirectorMediaSlotPlugin",
    "get_video_plugin_hub",
    "register_all_video_plugins",
    "register_builtin_video_templates",
    "register_showcase_video_plugins",
    "set_default_video_plugin_hub",
]


def register_all_video_plugins(
    target: VideoPluginHub | PluginHub,
    *,
    assets_root: Path | str | None = None,
    store: Any = None,
) -> list[PluginMeta]:
    """Assemble all built-in + showcase video plugins onto a VideoPluginHub or L0 PluginHub."""
    if isinstance(target, PluginHub):
        t_reg = target.get_registry("video_template")
        m_reg = target.get_registry("video_media_slot")
        a_reg = target.get_registry("video_audio_pack")
        if not isinstance(t_reg, PluginRegistry):
            t_reg = PluginRegistry("video_template", store=store)
            target.register_registry("video_template", t_reg)
        if not isinstance(m_reg, PluginRegistry):
            m_reg = PluginRegistry("video_media_slot", store=store)
            target.register_registry("video_media_slot", m_reg)
        if not isinstance(a_reg, PluginRegistry):
            a_reg = PluginRegistry("video_audio_pack", store=store)
            target.register_registry("video_audio_pack", a_reg)
        video_hub = VideoPluginHub(
            store=store,
            templates=t_reg,
            media_slots=m_reg,
            audio_packs=a_reg,
        )
    else:
        video_hub = target

    metas = register_builtin_video_templates(video_hub)
    metas.extend(register_showcase_video_plugins(video_hub, assets_root=assets_root))
    metas.append(video_hub.register_media_slot(HighlightSlot(), replace=True))
    return metas


set_hub_bootstrapper(lambda hub: register_all_video_plugins(hub))
