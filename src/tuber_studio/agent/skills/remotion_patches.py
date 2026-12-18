"""Partial edits accepted by the video workbench, derived from production schemas."""

from typing import Any

from pydantic import Field, create_model

from ...core.models import StrictModel
from ...core.replay import ClipSpan
from .control_specs import VIDEO_CONTROL_SPECS
from .remotion_video import VideoProductionPolicy, VideoScriptPlan


class HighlightPlanArgs(StrictModel):
    clip_id: str = Field(min_length=1, max_length=128)
    title: str = Field(default="", max_length=80)
    ranges: list[ClipSpan] = Field(default_factory=list, max_length=24)


def _optional_fields(model, names):
    return {name: (model.model_fields[name].rebuild_annotation() | None, None) for name in names}


VideoPolicyPatch = create_model(
    "VideoPolicyPatch",
    __base__=StrictModel,
    __doc__="Partial update to VideoProductionPolicy.",
    **_optional_fields(VideoProductionPolicy, (spec.model_binding.split(".")[1] for spec in VIDEO_CONTROL_SPECS)),
)

# The domain validates scenes and sources after merging with the saved plan, with
# the active video plugin registry. Aspect ratio is derived from the dimensions.
VideoPlanPatch = create_model(
    "VideoPlanPatch",
    __base__=StrictModel,
    __doc__="Editable fields on a planned VideoScriptPlan prior to publishing.",
    **_optional_fields(VideoScriptPlan, (
        "title", "summary", "tags", "category_tid", "video_mode", "duration_preset",
        "fps", "width", "height", "include_avatar", "bgm_enabled", "line_pause_seconds", "scene_pause_seconds",
    )),
    scenes=(list[dict[str, Any]] | None, None),
    sources=(list[dict[str, Any]] | None, None),
)
