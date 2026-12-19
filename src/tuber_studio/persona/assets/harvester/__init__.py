"""Modular plugin-based meme harvester package."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from ....core.meme_plugins import MemeStyle, TagMode
from ....core.models import StrictModel
from ..memes import MAX_BYTES as MAX_MEME_BYTES
from ..memes import MemeInteractionLabels, MemeLabels, MemeLicense, MemeSource
from .kernel import (
    DEFAULT_HARVESTER_CONFIG,
    DISCARD_TTL_SECONDS,
    HARVESTER_CONFIG_KEY,
    IMAGE_EXTS,
    INBOX_BLOB_RE,
    SYNC_TICK_SECONDS,
    HarvesterConfigUpdate,
    MemeHarvester,
)
from .queue import MAX_QUEUE_ROWS, PENDING_BLOB_RE
from .sources import register_builtin_meme_source_plugins
from .sources.bilibili_comments import passes_comment_coarse_filter
from .vlm_screener import (
    CV_RE,
    GITHUB_TREE_RE,
    MAX_FEED_JSON_BYTES,
    MAX_REDIRECTS,
    RL_RE,
    VISION_PASS_CONFIDENCE,
    parse_public_https_url,
    retag_existing_gallery,
)


class MemeUpload(MemeLabels):
    private_target: str | None = Field(default=None, max_length=64)
    character: str | None = Field(default=None, min_length=1, max_length=50)
    title: str = Field(min_length=1, max_length=120)
    emotions: list[str] = Field(min_length=1, max_length=20)
    source: MemeSource
    license: MemeLicense
    content_base64: str = Field(min_length=4, max_length=((MAX_MEME_BYTES + 2) // 3) * 4)
    import_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    usage_scope: Literal["all_channels", "interaction_only"] = "all_channels"


class MemeAvailability(StrictModel):
    character: str | None = Field(default=None, min_length=1, max_length=50)
    enabled: bool | None = None
    usage_scope: Literal["all_channels", "interaction_only"] | None = None

    @model_validator(mode="after")
    def require_field(self):
        if self.enabled is None and self.usage_scope is None:
            raise ValueError("请提供 enabled 或 usage_scope")
        return self


class MemeInboxApprove(StrictModel):
    license_name: str | None = Field(default=None, min_length=1, max_length=300)
    license_url: str | None = Field(default=None, max_length=2048)
    license_note: str | None = Field(default=None, max_length=3000)
    title: str | None = Field(default=None, min_length=1, max_length=120)
    emotions: list[str] | None = Field(default=None, min_length=1, max_length=20)
    tags: list[str] | None = Field(default=None, max_length=12)
    description: str | None = Field(default=None, max_length=400)
    caption_text: str | None = Field(default=None, max_length=240)
    usage_triggers: list[str] | None = Field(default=None, max_length=8)
    meme_style: MemeStyle | None = None
    interaction_labels: MemeInteractionLabels | None = None
    usage_scope: Literal["all_channels", "interaction_only"] | None = None
    character: str | None = Field(default=None, min_length=1, max_length=50)


class MemeRetagBatchRequest(StrictModel):
    character: str | None = Field(default=None, min_length=1, max_length=50)
    mode: TagMode = "vlm_overwrite"
    only_missing: bool = True
    limit: int = Field(default=50, ge=1, le=200)
    asset_ids: list[str] | None = Field(default=None, min_length=1, max_length=200)


class MemePromoteGeneratedRequest(StrictModel):
    artifact_id: str | None = Field(default=None, min_length=1, max_length=64)
    content_base64: str | None = Field(default=None, min_length=4, max_length=((MAX_MEME_BYTES + 2) // 3) * 4)
    character: str | None = Field(default=None, min_length=1, max_length=50)
    title: str = Field(default="", max_length=120)
    emotions: list[str] | None = Field(default=None, min_length=1, max_length=20)
    tags: list[str] = Field(default_factory=list, max_length=12)
    description: str = Field(default="", max_length=400)
    caption_text: str = Field(default="", max_length=240)
    usage_triggers: list[str] = Field(default_factory=list, max_length=8)
    meme_style: MemeStyle = "scene_art"
    usage_scope: Literal["all_channels", "interaction_only"] = "all_channels"
    auto_tag: bool = True
    enabled: bool = True

    @model_validator(mode="after")
    def require_artifact_or_content(self):
        if not self.artifact_id and not self.content_base64:
            raise ValueError("请提供 artifact_id 或 content_base64")
        return self


class MemeInboxBatch(StrictModel):
    action: Literal["approve", "ignore", "reject"]
    item_ids: list[str] = Field(min_length=1, max_length=100)
    usage_scope: Literal["all_channels", "interaction_only"] | None = None
    character: str | None = Field(default=None, min_length=1, max_length=50)
    edits: dict[str, MemeInboxApprove] = Field(default_factory=dict, max_length=100)

    @model_validator(mode="after")
    def validate_edits(self):
        if self.edits.keys() - set(self.item_ids) or (self.edits and self.action != "approve"):
            raise ValueError("批量修改仅用于勾选的批准条目")
        return self


class MemeSourceCreate(StrictModel):
    kind: Literal["remote_feed", "bilibili_creator"]
    target_kind: Literal["manifest", "github_dir", "space_dynamic", "article", "readlist"] | None = None
    name: str = Field(min_length=1, max_length=120)
    url: str = Field(min_length=1, max_length=2048)
    enabled: bool = True
    auto_approve: bool = False
    sync_interval_hours: int | None = Field(default=None, ge=1, le=168)
    license_name: str = Field(default="", max_length=300)
    license_url: str = Field(default="", max_length=2048)
    license_note: str = Field(default="", max_length=3000)


class MemeSourcePatch(StrictModel):
    enabled: bool | None = None
    name: str | None = Field(default=None, min_length=1, max_length=120)
    auto_approve: bool | None = None
    sync_interval_hours: int | None = Field(default=None, ge=1, le=168)
    license_name: str | None = Field(default=None, max_length=300)
    license_url: str | None = Field(default=None, max_length=2048)
    license_note: str | None = Field(default=None, max_length=3000)


class MemeSyncRequest(StrictModel):
    source_id: str | None = Field(default=None, min_length=1, max_length=64)


class MemeHarvesterConfigPatch(HarvesterConfigUpdate):
    """Use the same validation as the harvester and control plane."""


__all__ = [
    "CV_RE",
    "DEFAULT_HARVESTER_CONFIG",
    "DISCARD_TTL_SECONDS",
    "GITHUB_TREE_RE",
    "HARVESTER_CONFIG_KEY",
    "HarvesterConfigUpdate",
    "IMAGE_EXTS",
    "INBOX_BLOB_RE",
    "MAX_FEED_JSON_BYTES",
    "MAX_QUEUE_ROWS",
    "MAX_REDIRECTS",
    "MemeAvailability",
    "MemeHarvester",
    "MemeHarvesterConfigPatch",
    "MemeInboxApprove",
    "MemeInboxBatch",
    "MemePromoteGeneratedRequest",
    "MemeRetagBatchRequest",
    "MemeSourceCreate",
    "MemeSourcePatch",
    "MemeSyncRequest",
    "MemeUpload",
    "PENDING_BLOB_RE",
    "RL_RE",
    "SYNC_TICK_SECONDS",
    "VISION_PASS_CONFIDENCE",
    "parse_public_https_url",
    "passes_comment_coarse_filter",
    "register_builtin_meme_source_plugins",
    "retag_existing_gallery",
]
