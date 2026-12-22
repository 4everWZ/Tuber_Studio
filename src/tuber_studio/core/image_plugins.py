"""L0 contracts, visual planning schemas, and protocols for image backend plugins."""

from __future__ import annotations

import time
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import Field, StrictBool, field_validator, model_validator

from .models import StrictModel
from .plugins import PluginHealth, PluginMeta

VisualRole = Literal["evidence", "reaction", "illustration", "text_only"]
GalleryFit = Literal["strong", "moderate", "weak", "none"]


IMAGE_REVIEW_CRITERIA = {
    "hat": "帽子", "accessory": "配饰", "outfit": "服装", "likeness": "角色外观", "composition": "构图",
}


class ImageTrialReview(StrictModel):
    criterion: str
    matches: StrictBool | None

    @field_validator("criterion")
    @classmethod
    def validate_criterion(cls, value: str) -> str:
        if value not in IMAGE_REVIEW_CRITERIA:
            raise ValueError("请选择已有核验目标")
        return value


class AdapterRef(StrictModel):
    """Reference to an image style/character adapter with bounded weight."""

    id: str = Field(min_length=1, max_length=120)
    scale: float = Field(default=0.85, gt=0.0, le=1.5)


class ImageCapabilities(StrictModel):
    """Runtime-reported capabilities of an image generation backend."""

    backend_id: str = Field(min_length=1, max_length=48)
    base_model: str = Field(min_length=1, max_length=160)
    revision: str = ""
    supported_sizes: list[str] = Field(default_factory=list)
    max_adapters: int = Field(default=2, ge=0, le=4)
    adapters: list[dict[str, Any]] = Field(default_factory=list)


IMAGE_PROMPT_LIMIT = 4000
_POSE_RULE = (
    "Use a natural, balanced pose. Knees track over feet. Strictly no inward knee collapse, "
    "no inward-pointing toes, no forced turnout."
)


def image_prompt(scene: str, guidance: str = "") -> str:
    """Reserve space for posture in both direct and plugin requests."""
    if not guidance and scene.endswith(_POSE_RULE) and len(scene) <= IMAGE_PROMPT_LIMIT:
        return scene
    budget = IMAGE_PROMPT_LIMIT - len(_POSE_RULE) - 1
    if guidance:
        guidance = guidance[:budget - min(len(scene), 3500) - 1]
        scene = scene[:budget - len(guidance) - 1] + "\n" + guidance
    return scene[:budget] + "\n" + _POSE_RULE


class ImageGenerationRequest(StrictModel):
    """Validated generation request submitted to an ImageBackendPlugin."""

    request_id: str = Field(default="", max_length=120)
    prompt: str = Field(min_length=1, max_length=IMAGE_PROMPT_LIMIT)

    @field_validator("prompt")
    @classmethod
    def enforce_pose(cls, value: str) -> str:
        return image_prompt(value)

    negative_prompt: str = Field(default="", max_length=2000)
    size: str = Field(default="1024x1024", min_length=1, max_length=32)
    aspect_ratio: str = Field(default="1:1", max_length=16)
    adapters: list[AdapterRef] = Field(default_factory=list)
    seed: int | None = None
    steps: int | None = Field(default=None, ge=1, le=200)
    guidance_scale: float | None = Field(default=None, ge=0.0, le=50.0)
    extra: dict[str, Any] = Field(default_factory=dict)


class ImageJobReceipt(StrictModel):
    """Status and receipt returned when submitting or polling an image job."""

    job_id: str = Field(min_length=1, max_length=120)
    backend_id: str = Field(min_length=1, max_length=48)
    status: Literal["queued", "running", "succeeded", "failed", "cancelled"] = "queued"
    submitted_at: float = Field(default_factory=time.time)
    updated_at: float | None = None
    error: str | None = None
    result_url: str | None = None
    mime_type: str | None = None
    sha256: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class VisualSlot(StrictModel):
    """Single planned visual slot (evidence, reaction, illustration, or text_only)."""

    role: VisualRole
    source_kind: Literal["comment_card", "screenshot", "video_frame", "gallery", "generated", "text_only"]
    asset_id: str | None = None
    sha256: str | None = None
    variant: Literal["q", "mature"] | None = None
    prompt: str = ""
    caption_text: str = ""
    adapters: list[AdapterRef] = Field(default_factory=list)
    width: int | None = None
    height: int | None = None


class VisualPlan(StrictModel):
    """Validated composition plan for channel visual attachments."""

    channel_id: str = Field(min_length=1, max_length=64)
    slots: list[VisualSlot] = Field(default_factory=list)
    gallery_fit: GalleryFit = "none"
    deferred: bool = False
    reason: str = ""

    @model_validator(mode="after")
    def validate_slot_composition(self) -> VisualPlan:
        roles = [slot.role for slot in self.slots]
        if roles.count("reaction") >= 2:
            raise ValueError("VisualPlan strictly forbids 2 or more slots with role='reaction'")
        if "illustration" in roles and "reaction" in roles:
            raise ValueError("VisualPlan strictly forbids mixing role='illustration' with role='reaction'")
        if "text_only" in roles and len(self.slots) > 1:
            raise ValueError("VisualPlan with role='text_only' must have it as the only slot")
        return self


@runtime_checkable
class ImageBackendPlugin(Protocol):
    """Protocol implemented by pluggable image generation backends."""

    meta: PluginMeta

    def capabilities(self) -> ImageCapabilities: ...
    async def submit_job(self, req: ImageGenerationRequest) -> ImageJobReceipt: ...
    async def poll_job(self, job_id: str) -> ImageJobReceipt: ...
    async def fetch_result(self, job_id: str) -> bytes | dict[str, Any]: ...
    async def cancel_job(self, job_id: str) -> bool | ImageJobReceipt: ...
    def health(self) -> PluginHealth: ...
