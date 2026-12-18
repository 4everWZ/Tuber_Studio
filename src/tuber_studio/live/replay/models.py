from typing import Literal

from pydantic import Field, StrictBool, StrictInt, model_validator

from ...core.control_plane import ControlFieldSpec
from ...core.models import StrictModel
from ...infra.media.creative_space import DEFAULT_QUOTA_GIB, SpaceStatus


class ReplayPolicy(StrictModel):
    enabled: StrictBool = False
    retention_days: StrictInt = Field(default=5, ge=1, le=3650)
    quota_gib: StrictInt = Field(default=DEFAULT_QUOTA_GIB, ge=1, le=65536)


class ReplayUpdate(StrictModel):
    revision: str
    policy: ReplayPolicy


class ReplayEvent(StrictModel):
    source_at_ms: int | None = None
    at_ms: int
    kind: Literal["barrage", "speech", "emotion", "gap"]
    text: str = ""
    speaker: str = ""
    emotion: str = ""


class SegmentView(StrictModel):
    id: str
    asset_id: str
    state: str
    reason: str
    start_ms: int
    end_ms: int
    url: str


MIN_CLIP_MS = 1000


class ClipSpan(StrictModel):
    start_ms: StrictInt = Field(ge=0)
    end_ms: StrictInt = Field(gt=0)

    @model_validator(mode="after")
    def legal(self):
        if self.end_ms - self.start_ms < MIN_CLIP_MS:
            raise ValueError("每段选区至少一秒")
        return self


class CandidateView(StrictModel):
    ranges: list[ClipSpan] = Field(default_factory=list)
    id: str
    title: str
    reason: str
    state: str
    start_ms: int
    end_ms: int


class RecordingView(StrictModel):
    id: str
    session_id: str
    started_at: float
    expires_at: float | None
    duration_ms: int
    state: str
    reason: str
    segments: list[SegmentView]
    events: list[ReplayEvent]
    candidates: list[CandidateView]


class ClipView(StrictModel):
    ranges: list[ClipSpan] = Field(default_factory=list)
    id: str
    asset_id: str
    recording_id: str
    title: str
    url: str
    start_ms: int
    end_ms: int
    duration_ms: int
    events: list[ReplayEvent]


MAX_TITLE_CHARS = 120


class ReplayStatus(StrictModel):
    max_drift_ms: int
    min_clip_ms: int
    max_title_chars: int
    revision: str
    policy: ReplayPolicy
    fields: list[ControlFieldSpec]
    session_id: str
    live_state: str
    player_connected: bool
    streaming: bool | None
    warning: str
    recordings: list[RecordingView]
    clips: list[ClipView]
    space: SpaceStatus


class CaptureStart(StrictModel):
    session_id: str = Field(min_length=1, max_length=128)


class CaptureTicket(StrictModel):
    recording_id: str
    started_at: float
    segment_seconds: int
    max_bytes: int


class CaptureStop(StrictModel):
    recording_id: str
    interrupted: StrictBool = False


class ClipCreate(StrictModel):
    ranges: list[ClipSpan] = Field(default_factory=list)
    recording_id: str
    candidate_id: str = ""
    title: str = Field(min_length=1, max_length=MAX_TITLE_CHARS)
    start_ms: StrictInt = Field(ge=0)
    end_ms: StrictInt = Field(gt=0)

    @model_validator(mode="after")
    def valid_range(self):
        if self.end_ms - self.start_ms < MIN_CLIP_MS or not self.title.strip():
            raise ValueError("请输入标题，选段至少一秒")
        if self.ranges:
            if self.start_ms != self.ranges[0].start_ms or self.end_ms != self.ranges[-1].end_ms:
                raise ValueError("选区边界与首尾时码不符")
            if any(a.end_ms > b.start_ms for a, b in zip(self.ranges, self.ranges[1:])):
                raise ValueError("请按时间顺序选择互不重叠的时段")
        return self

    def spans(self):
        return self.ranges or [ClipSpan(start_ms=self.start_ms, end_ms=self.end_ms)]


class CandidateDiscard(StrictModel):
    recording_id: str
    candidate_id: str


class Protection(StrictModel):
    revision: str
    asset_id: str
    protected: StrictBool
