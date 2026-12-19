"""Portable backup metadata and the owner-facing rotation contract."""

from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, Self

from pydantic import Field, StrictBool, StrictInt, model_validator

from .models import StrictModel
from .plugins import PluginMeta

BACKUP_ID = r"^[0-9a-f]{7,40}-[0-9]{8}T[0-9]{6}Z$"


@dataclass(frozen=True)
class BackupFile:
    id: str
    created_at: float
    revision: str
    size: int
    compressed: bool
    verified: bool
    pinned: bool
    signature: str
    problem: str = ""


class BackupStore(Protocol):
    meta: PluginMeta

    def locked(self) -> AbstractContextManager: ...
    def inventory(self) -> list[BackupFile]: ...
    def verify(self, item: BackupFile) -> BackupFile: ...
    def compress(self, item: BackupFile) -> BackupFile: ...
    def pin(self, item: BackupFile, protected: bool) -> None: ...
    def remove(self, item: BackupFile) -> None: ...
    def ingest(self, source: Path, identity: str, *, pinned: bool = False) -> BackupFile: ...


class BackupPolicy(StrictModel):
    enabled: StrictBool
    latest: StrictInt = Field(title="最近备份份数", ge=2, le=20)
    daily: StrictInt = Field(title="每日回退点（天）", ge=0, le=31)
    weekly: StrictInt = Field(title="每周回退点（周）", ge=0, le=12)
    monthly: StrictInt = Field(title="每月回退点（月）", ge=0, le=12)


def default_policy() -> BackupPolicy:
    return BackupPolicy(enabled=True, latest=3, daily=7, weekly=4, monthly=3)


class BackupItem(StrictModel):
    id: str
    created_at: float
    revision: str
    size: int
    compressed: bool
    verified: bool
    pinned: bool
    problem: str
    action: Literal["keep", "compress", "verify", "remove", "blocked"]
    reason: str


class BackupPolicyField(StrictModel):
    key: str
    label: str
    minimum: int
    maximum: int


def policy_fields() -> list[BackupPolicyField]:
    return [
        BackupPolicyField(key=key, label=field["title"], minimum=field["minimum"], maximum=field["maximum"])
        for key, field in BackupPolicy.model_json_schema()["properties"].items()
        if field["type"] == "integer"
    ]


class BackupStatus(StrictModel):
    policy_fields: list[BackupPolicyField]
    available: bool
    name: str
    policy: BackupPolicy
    items: list[BackupItem]
    total_bytes: int
    busy: bool
    last_run: float | None
    report: str
    error: str | None
    revision: str


class BackupRequest(StrictModel):
    action: Literal["rotate", "pin", "unpin", "policy"]
    revision: str = Field(min_length=1, max_length=128)
    id: str | None = Field(default=None, pattern=BACKUP_ID)
    policy: BackupPolicy | None = None

    @model_validator(mode="after")
    def validate_action(self) -> Self:
        if (self.action in ("pin", "unpin")) != (self.id is not None):
            raise ValueError("仅保护和取消保护需要指定备份")
        if (self.action == "policy") != (self.policy is not None):
            raise ValueError("仅保存轮转策略需要完整的保留规则")
        return self


class BackupPreview(StrictModel):
    token: str
    expires_at: float
    description: str
    remove_ids: list[str]
    reclaimable_bytes: int
