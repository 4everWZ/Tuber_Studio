"""L0 contracts and protocols for observation source plugins and observation items."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable
from uuid import UUID

from pydantic import Field, model_validator

from .models import StrictModel
from .plugins import PluginHealth, PluginMeta

ObservationKind = Literal[
    "system_evolution",
    "official_release",
    "platform_campaign",
    "watched_video_highlight",
    "own_post_followup",
    "operator_drop",
    "fictional_story",
    "desktop_perception",
]
SurfacePolicy = Literal["silent_store", "digest_only", "proactive_eligible"]

DESKTOP_PERCEPTION = "desktop_perception"
DESKTOP_OBSERVATION_ID_PREFIX = f"{DESKTOP_PERCEPTION}:"
DESKTOP_OBSERVATION_TITLE = "桌面状态"


class DesktopObservationEvent(StrictModel):
    """The state confirmed for a single submission from the Studio window."""

    event_id: UUID
    state: Literal["active", "idle"]

    @property
    def record_id(self) -> str:
        return f"{DESKTOP_OBSERVATION_ID_PREFIX}{self.event_id}"


def valid_desktop_scope(character_id: str, account_id: str) -> bool:
    return bool(
        character_id and character_id == character_id.strip()
        and account_id and account_id.isascii() and account_id.isdecimal()
        and not account_id.startswith("0")
    )


def is_desktop_observation(item: ObservationItem | dict[str, Any]) -> bool:
    raw = item if isinstance(item, dict) else {
        "kind": item.kind, "source_plugin_id": item.source_plugin_id, "id": item.id,
    }
    return (
        raw.get("kind") == DESKTOP_PERCEPTION
        or raw.get("source_plugin_id") == DESKTOP_PERCEPTION
        or str(raw.get("id") or "").strip().startswith(DESKTOP_OBSERVATION_ID_PREFIX)
    )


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
        if is_desktop_observation(self):
            self.validate_desktop_perception()
        return self

    def validate_desktop_perception(self) -> None:
        if (
            self.kind != DESKTOP_PERCEPTION
            or self.source_plugin_id != DESKTOP_PERCEPTION
            or self.scope != "owner"
            or self.fictional
            or self.surface_policy != "silent_store"
            or not valid_desktop_scope(self.character_id, self.account_id)
        ):
            raise ValueError("桌面状态必须绑定已核验的账号与角色，并仅供号主静默查阅")
        event = DesktopObservationEvent.model_validate(self.evidence)
        if (
            self.id != event.record_id or self.dedup_key != event.record_id
            or self.title != DESKTOP_OBSERVATION_TITLE or self.plain_fact != event.state
            or self.tags or self.occurred_at != self.observed_at
        ):
            raise ValueError("桌面观察记录只允许保存确认的状态及工坊生成的元数据")


class ObservationContext(StrictModel):
    """Execution context passed to observation source plugins during collection."""

    character_id: str = ""
    account_id: str = ""
    since_ts: float | None = None
    now_ts: float = Field(default_factory=time.time)
    cursor: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    extra: dict[str, Any] = Field(default_factory=dict)


class CalendarOpportunity(StrictModel):
    id: str = Field(min_length=1, max_length=80)
    title: str = Field(min_length=1, max_length=80)
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    source: str = Field(pattern=r"^https://", max_length=400)
    timezone: str = Field(min_length=1, max_length=80)


@runtime_checkable
class CalendarSource(Protocol):
    def calendar(self, now: datetime, timezone: str) -> list[CalendarOpportunity]: ...


class OwnerExperience(StrictModel):
    """A private, verifiable fact. Source IDs are for Studio inspection only."""

    source_id: str = Field(min_length=1, max_length=160)
    occurred_at: float = Field(ge=0, allow_inf_nan=False)
    kind: Literal["configuration", "probe", "trial", "comparison", "rollback", "capability"]
    fact: str = Field(min_length=1, max_length=600)


@runtime_checkable
class OwnerExperienceSource(Protocol):
    """Optional local read projection. Never collects or calls a remote service."""

    def owner_experiences(self, ctx: ObservationContext) -> list[OwnerExperience]: ...


@runtime_checkable
class CapabilityObserver(Protocol):
    """Optional observer for local provider and probe transitions."""

    def capture_capabilities(self, ctx: ObservationContext) -> None: ...


@runtime_checkable
class ObservationSourcePlugin(Protocol):
    """Protocol implemented by all observation collector plugins."""

    meta: PluginMeta

    async def collect(self, ctx: ObservationContext) -> list[ObservationItem]: ...
    def health(self) -> PluginHealth: ...
