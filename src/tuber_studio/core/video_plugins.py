"""L0 contracts, aspect presets, and protocols for video template, media slot, and audio pack plugins."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from pydantic import Field

from .models import StrictModel
from .plugins import PluginHealth, PluginMeta


class AspectPreset(StrictModel):
    """Render resolution and aspect ratio preset for video compositions."""

    id: str = Field(min_length=1, max_length=48)
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    aspect_ratio: str = Field(min_length=1, max_length=16)
    fps: int = Field(default=30, gt=0, le=120)
    label: str = ""


ASPECT_PRESETS: dict[str, AspectPreset] = {
    "landscape_1080p": AspectPreset(
        id="landscape_1080p",
        width=1920,
        height=1080,
        aspect_ratio="16:9",
        label="1080p 横屏",
    ),
    "landscape_720p": AspectPreset(
        id="landscape_720p",
        width=1280,
        height=720,
        aspect_ratio="16:9",
        label="720p 横屏",
    ),
    "vertical_1080p": AspectPreset(
        id="vertical_1080p",
        width=1080,
        height=1920,
        aspect_ratio="9:16",
        label="1080p 竖屏",
    ),
}


class VideoTemplateManifest(StrictModel):
    """Declarative manifest describing a Remotion/video composition template plugin."""

    id: str = Field(pattern=r"^[a-z0-9_]{1,48}$")
    name: str = Field(min_length=1, max_length=120)
    description: str = ""
    composition_id: str = Field(min_length=1, max_length=120)
    supported_presets: list[str] = Field(
        default_factory=lambda: ["landscape_1080p", "landscape_720p", "vertical_1080p"]
    )
    default_preset: str = "landscape_1080p"
    props_schema: dict[str, Any] = Field(default_factory=dict)
    required_slots: list[str] = Field(default_factory=list)
    optional_slots: list[str] = Field(default_factory=list)
    min_duration_seconds: float = Field(default=5.0, gt=0)
    max_duration_seconds: float = Field(default=600.0, gt=0)


@runtime_checkable
class VideoTemplatePlugin(Protocol):
    """Protocol implemented by pluggable video composition templates."""

    meta: PluginMeta
    manifest: VideoTemplateManifest

    def build_props(self, context: dict[str, Any], *, preset: AspectPreset) -> dict[str, Any]: ...
    def health(self) -> PluginHealth: ...


@runtime_checkable
class VideoMediaSlotPlugin(Protocol):
    """Protocol implemented by video media slot providers (shots, overlays, cards)."""

    meta: PluginMeta
    slot_kind: str

    async def resolve_media(self, request: dict[str, Any]) -> dict[str, Any]: ...


@runtime_checkable
class OriginalMediaSlotPlugin(VideoMediaSlotPlugin, Protocol):
    """Look up an immutable public cut before resolving its media for rendering."""

    def describe_clip(self, runtime: Any, clip_id: str, *, automatic: bool = False) -> dict[str, Any]: ...


@runtime_checkable
class VideoAudioPackPlugin(Protocol):
    """Protocol implemented by curated video BGM and sound effect packs."""

    meta: PluginMeta

    def list_tracks(self) -> list[dict[str, Any]]: ...
    def resolve_track(self, track_id: str) -> dict[str, Any] | None: ...
