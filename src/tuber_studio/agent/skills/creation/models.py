"""Requests and read models for deliberate creation and blind comparisons."""

from typing import Literal

from pydantic import Field, StrictFloat, field_validator

from ....core.editorial import ContentChannel, DurationPreset, VideoMode
from ....core.models import StrictModel
from ....core.video_creation import Factor, Topic


class TopicShelf(StrictModel):
    opportunities: list[Topic]


class Brief(StrictModel):
    topic: str = Field(min_length=1, max_length=160)
    evidence: str = Field(min_length=1, max_length=2000)

    @field_validator("topic", "evidence")
    @classmethod
    def not_empty(cls, v):
        if not v.strip():
            raise ValueError("请填写可公开的选题和依据")
        return v.strip()


class SelectTopic(StrictModel):
    id: str = Field(min_length=1, max_length=160)


class EditorialChoice(StrictModel):
    id: str = Field(max_length=160)
    channel: ContentChannel = "video"
    video_mode: VideoMode = "commentary"
    duration_preset: DurationPreset | None = None
    question: str = Field(max_length=400)
    development: str = Field(max_length=300)
    audience: str = Field(max_length=200)
    reason: str = Field(min_length=1, max_length=300)


class TrialRequest(StrictModel):
    factor: str = Field(min_length=1, max_length=80)
    value: StrictFloat = Field(allow_inf_nan=False)
    hypothesis: str = Field(min_length=1, max_length=500)
    expected_content_hash: str = Field(min_length=1, max_length=128)


class Vote(StrictModel):
    choice: Literal["a", "b", "neither"]
    note: str = Field(min_length=1, max_length=1000)


class FeedbackView(StrictModel):
    id: str
    platform_id: str
    observed_at: float
    metrics: dict[str, int]
    comments: list[str]


class ExperimentView(StrictModel):
    id: str
    base_job_id: str
    variant_job_id: str
    factor: str
    hypothesis: str
    note: str
    choice: Literal["pending", "a", "b", "neither"]
    a_url: str
    b_url: str
    created_at: float
    can_vote: bool
    winner_job_id: str


class EvolutionView(StrictModel):
    can_refresh: bool
    reason: str
    feedback: list[FeedbackView]
    experiments: list[ExperimentView]
    factors: list[Factor]
    applied_notes: list[str]
