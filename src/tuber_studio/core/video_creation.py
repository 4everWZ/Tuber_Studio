"""Data contracts shared by creative input, verified feedback and offline comparison plugins."""

from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import Field

from .models import StrictModel
from .plugins import PluginMeta


def production_account(runtime, browsing=None):
    account = getattr(runtime, "account", None)
    operations = getattr(runtime, "operations", None)
    return str(
        getattr(account, "display_account_id", lambda: "")()
        or getattr(browsing or getattr(runtime, "browsing", None), "account", "")
        or (operations.policy().get("account_id") if operations else "")
        or ""
    )


@dataclass(frozen=True)
class Creator:
    account_id: str
    character_id: str
    character_version: int

    def key(self):
        return (self.account_id, self.character_id, self.character_version)


class Topic(StrictModel):
    id: str = Field(min_length=1, max_length=160)
    kind: str = Field(min_length=1, max_length=40)
    topic: str = Field(min_length=1, max_length=400)
    evidence: str = Field(min_length=1, max_length=2000)
    source_label: str
    reason: str
    created_at: float = 0
    removable: bool = False
    story_audit: dict = Field(default_factory=dict, exclude=True)
    memory_id: str = Field(default="", exclude=True)
    interest_version: str = Field(default="", exclude=True)
    public_kind: str = "operator_topic"
    clip_id: str = ""
    watched: dict[str, Any] | None = Field(default=None, exclude=True)


class VideoTopicPlugin(Protocol):
    meta: PluginMeta

    def topics(self, scope: Creator, now: float) -> list[Topic]: ...


class AudienceSample(StrictModel):
    platform_id: str
    metrics: dict[str, int]
    comments: list[str]


class VideoFeedbackPlugin(Protocol):
    meta: PluginMeta

    def supports(self, job: dict) -> bool: ...
    async def collect(self, job: dict) -> AudienceSample: ...
    def readback(self, job: dict, result: dict) -> AudienceSample: ...


class Factor(StrictModel):
    id: str
    label: str
    unit: str
    min: float
    max: float
    step: float
    value: float


class VideoExperimentPlugin(Protocol):
    meta: PluginMeta

    def factors(self, plan: dict) -> list[Factor]: ...
    def revise(self, plan: dict, factor: str, value: float) -> dict: ...
    def apply(self, defaults: dict, factor: str, value: float) -> None: ...
