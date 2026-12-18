"""Capture, media and topic selection contracts independent of a codec or character."""

from pathlib import Path
from typing import Protocol

from pydantic import Field, StrictInt, model_validator

from .models import StrictModel
from .plugins import PluginMeta

SEGMENT_SECONDS = 30
SEGMENT_BYTES = 24 * 1024**2
MAX_DRIFT_MS = 200


MIN_CLIP_MS = 1000


class ClipSpan(StrictModel):
    start_ms: StrictInt = Field(ge=0)
    end_ms: StrictInt = Field(gt=0)

    @model_validator(mode="after")
    def legal(self):
        if self.end_ms - self.start_ms < MIN_CLIP_MS:
            raise ValueError("每段选区至少一秒")
        return self


class MeasuredMedia(Protocol):
    duration_ms: int
    size_bytes: int


class ReplayMediaPlugin(Protocol):
    meta: PluginMeta

    def estimate_bytes(self, duration_ms: int) -> int: ...
    async def probe(self, source: Path) -> MeasuredMedia: ...
    async def compress(self, source: Path, target: Path) -> MeasuredMedia: ...
    async def extract(self, parts: list[tuple[Path, int, int]], target: Path) -> MeasuredMedia: ...


class HighlightSelector(Protocol):
    meta: PluginMeta

    def propose(self, events: list[dict], duration_ms: int) -> list[dict]: ...
