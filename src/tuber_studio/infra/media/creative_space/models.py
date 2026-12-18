"""Stable read models shared by the owner workbench and read-only agent status."""

from typing import Literal

from pydantic import Field, StrictBool, field_validator

from ....core.models import StrictModel


class SpaceInsufficient(ValueError):
    """No capacity remains for this write. Existing assets stay untouched."""


class SpaceConflict(ValueError):
    """A stale selection cannot authorize a change."""


class AssetStatus(StrictModel):
    id: str
    name: str
    category: str
    size_bytes: int
    source: str
    protected: bool
    references: list[str]
    expires_at: float | None
    state: Literal["ready", "missing", "unclassified", "managed", "writing", "changed"]
    reclaimable: bool
    can_delete: bool
    can_protect: bool


class SpaceStatus(StrictModel):
    revision: str
    quota_bytes: int
    used_bytes: int
    reserved_bytes: int
    available_bytes: int
    protected_bytes: int
    reclaimable_bytes: int
    disk_free_bytes: int
    over_quota_bytes: int
    missing_count: int
    unclassified_count: int
    assets: list[AssetStatus]


class SpaceCleanup(StrictModel):
    revision: str = Field(min_length=1)
    asset_ids: list[str] = Field(min_length=1)
    confirm: StrictBool

    @field_validator("asset_ids")
    @classmethod
    def distinct(cls, ids):
        if not all(ids) or len(ids) != len(set(ids)):
            raise ValueError("请明确选择要清理的素材，每项只选一次")
        return ids


class CleanupResult(StrictModel):
    freed_bytes: int
    skipped: list[str]
    removed: list[str]
