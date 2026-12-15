"""Showcase video template, media slot, and audio pack plugins."""

from __future__ import annotations

from pathlib import Path

from .....core.plugins import PluginMeta
from ..hub import VideoPluginHub
from .audio_packs import FilesystemAudioPackPlugin
from .social_thread import SocialThreadCardPlugin
from .update_spotlight import UpdateSpotlightPlugin
from .visual_director_slot import VisualDirectorMediaSlotPlugin

__all__ = [
    "FilesystemAudioPackPlugin",
    "SocialThreadCardPlugin",
    "UpdateSpotlightPlugin",
    "VisualDirectorMediaSlotPlugin",
    "register_showcase_video_plugins",
]


def register_showcase_video_plugins(
    hub: VideoPluginHub,
    *,
    assets_root: Path | str | None = None,
) -> list[PluginMeta]:
    """Register showcase template, media slot, and audio pack plugins onto `hub`."""
    return [
        hub.register_template(SocialThreadCardPlugin(), replace=True),
        hub.register_template(UpdateSpotlightPlugin(), replace=True),
        hub.register_media_slot(VisualDirectorMediaSlotPlugin(), replace=True),
        hub.register_audio_pack(FilesystemAudioPackPlugin(assets_root=assets_root), replace=True),
    ]
