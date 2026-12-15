"""L0 contracts and protocols for observation source plugins and observation items."""

from __future__ import annotations

import time
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import Field, model_validator

from .models import StrictModel
from .plugins import PluginHealth, PluginMeta

ObservationKind = Literal[
    "system_evolution",
    "official_release",
    "watched_video_highlight",
    "own_post_followup",
    "operator_drop",
    "fictional_story",
]
SurfacePolicy = Literal["silent_store", "digest_only", "proactive_eligible"]


class ObservationItem(StrictModel):
    """Structured observation record with strict separation of facts from fictional stories."""

    id: str = Field(min_length=1, max_length=120)
    source_plugin_id: str = Field(min_length=1, max_length=48)
    kind: ObservationKind
    scope: Literal["public", "owner"]
    fictional: bool = False
    title: str = Field(min_length=1, max_length=120)
    plain_fact: str = Field(min_length=1, max_length=600)
    evidence: dict[str, Any] = Field(default_factory=dict)
    self_relevance: float = Field(ge=0.0, le=1.0)
    novelty: float = Field(ge=0.0, le=1.0)
    surface_policy: SurfacePolicy = "silent_store"
    dedup_key: str = Field(min_length=1, max_length=240)
    occurred_at: float
    observed_at: float
    character_id: str = ""
    account_id: str = ""
    tags: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_fictional_matches_kind(self) -> ObservationItem:
        if self.kind == "fictional_story" and not self.fictional:
            raise ValueError("kind='fictional_story' must set fictional=True")
        if self.kind != "fictional_story" and self.fictional:
            raise ValueError("fictional=True is forbidden when kind != 'fictional_story'")
        return self


class ObservationContext(StrictModel):
    """Execution context passed to observation source plugins during collection."""

    character_id: str = ""
    account_id: str = ""
    since_ts: float | None = None
    now_ts: float = Field(default_factory=time.time)
    cursor: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    extra: dict[str, Any] = Field(default_factory=dict)


@runtime_checkable
class ObservationSourcePlugin(Protocol):
    """Protocol implemented by all observation collector plugins."""

    meta: PluginMeta

    async def collect(self, ctx: ObservationContext) -> list[ObservationItem]: ...
    def health(self) -> PluginHealth: ...
