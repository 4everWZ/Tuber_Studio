"""Server-side contract for scoped, reviewable changes to an existing workbench resource."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal, Protocol

from pydantic import Field, model_validator

from .control_plane import ControlFieldSpec
from .models import StrictModel
from .plugins import PluginMeta


class ResourceField(StrictModel):
    path: str = Field(min_length=1, max_length=120)
    label: str = Field(min_length=1, max_length=120)
    kind: Literal["text", "list"] = "text"
    aliases: list[str] = Field(default_factory=list)
    max_length: int = Field(default=0, ge=0)


class ResourceSnapshot(StrictModel):
    resource_id: str
    title: str
    revision: str
    values: dict[str, Any]
    expires_at: float | None = None


class ResourceChange(StrictModel):
    path: str
    label: str
    before: Any
    after: Any


class ResourcePlan(StrictModel):
    changes: list[ResourceChange]
    impacts: list[str] = Field(default_factory=list)


class ResourceRevision(StrictModel):
    revision: str
    previous_revision: str
    created_at: float
    changes: list[ResourceChange]
    proposal_id: str = ""
    origin: str = "manual"
    expires_at: float | None = None
    can_undo: bool = False


class ResourceCapability(StrictModel):
    id: str
    title: str
    keywords: list[str]
    fields: list[ResourceField]
    resource_id: str


class ResourceUndo(StrictModel):
    request_id: str = Field(min_length=1, max_length=128)
    revision: str = Field(min_length=1, max_length=128)
    expected_revision: str = Field(min_length=1, max_length=128)


class ResourceDesign(StrictModel):
    request_id: str = Field(min_length=1, max_length=128)
    goal: str = Field(min_length=1, max_length=3000)
    fields: list[str] = Field(default_factory=list, max_length=64)
    expected_revision: str = Field(min_length=1, max_length=128)
    duration_minutes: int | None = Field(default=None, ge=1, le=10080, strict=True)
    proposal_only: bool = Field(default=False, strict=True)
    exact: dict[str, str | list[str]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_request(self):
        if not self.goal.strip() or not self.request_id.strip():
            raise ValueError("请明确设计目标和请求编号")
        if len(set(self.fields)) != len(self.fields) or (self.exact and set(self.exact) != set(self.fields)):
            raise ValueError("精确修改必须与授权字段一致，不能重复")
        return self


class ResourceFeedback(StrictModel):
    text: str = Field(min_length=1, max_length=1500)


class ResourceEdit(StrictModel):
    path: str
    value: str | list[str]


class ResourceDraft(StrictModel):
    rationale: str = Field(min_length=1, max_length=1500)
    edits: list[ResourceEdit] = Field(min_length=1, max_length=64)


class ResourceProposal(ResourcePlan):
    id: str
    plugin_id: str
    resource_id: str
    title: str
    status: Literal["suggestion", "pending", "applied", "cancelled", "conflict", "expired"]
    goal: str
    rationale: str
    revision: str = ""
    expected_revision: str
    feedback: str = ""
    duration_minutes: int | None = None
    created_at: float
    expires_at: float | None = None
    origin: str
    undo_revision: str = ""
    batch_id: str = ""


class ResourceState(StrictModel):
    capability: ResourceCapability
    snapshot: ResourceSnapshot
    history: list[ResourceRevision]
    proposals: list[ResourceProposal]


class ResourcePlugin(Protocol):
    meta: PluginMeta
    keywords: tuple[str, ...]

    def active_resource_id(self) -> str: ...
    def control_spec(self) -> ControlFieldSpec: ...
    def fields(self) -> list[ResourceField]: ...
    def snapshot(self, resource_id: str) -> ResourceSnapshot: ...
    def history(self, resource_id: str) -> list[ResourceRevision]: ...
    def preview(
        self, resource_id: str, patch: dict, *, undo_revision: str = "", duration_minutes: int | None = None
    ) -> ResourcePlan: ...
    async def apply(
        self, resource_id: str, patch: dict, *, expected_revision: str, undo_revision: str = "",
        duration_minutes: int | None = None, proposal_id: str, verify: Callable[[], None],
    ) -> ResourceRevision: ...
    async def expire(self) -> None: ...
