"""Transactional storage extensions. A packed value never depends on an external file."""
import sqlite3
import zlib
from typing import Literal, Protocol

from pydantic import Field, StrictBool, model_validator

from .models import StrictModel
from .plugins import PluginMeta

MAX_BLOCK_BYTES = 16 * 1024 * 1024


def pack(data: bytes) -> bytes:
    if len(data) > MAX_BLOCK_BYTES:
        raise ValueError("历史归档块过大")
    return zlib.compress(data, level=6)


def unpack(data: bytes) -> bytes:
    decoder = zlib.decompressobj()
    try:
        raw = decoder.decompress(data, MAX_BLOCK_BYTES + 1)
    except zlib.error as error:
        raise ValueError("历史归档块校验失败") from error
    if not decoder.eof or decoder.unused_data or len(raw) > MAX_BLOCK_BYTES:
        raise ValueError("历史归档块长度或结束标记无效")
    return raw


class HistoryStoragePlugin(Protocol):
    """The caller owns the transaction. Implementations own their data and restore path."""

    meta: PluginMeta

    def setup(self, db: sqlite3.Connection) -> None: ...

    def stats(self, db: sqlite3.Connection, cutoff: float) -> dict[str, int]: ...

    def process(self, db: sqlite3.Connection, action: str, cutoff: float, limit: int) -> int: ...


class HistoryRequest(StrictModel):
    domain: str = Field(pattern=r"^[a-z0-9_]{1,48}$")
    action: Literal["archive", "restore", "prune", "enable_prune", "disable_prune"]
    retention_days: int | None = Field(default=None, ge=1, le=365, strict=True)

    @model_validator(mode="after")
    def retention_scope(self):
        if self.retention_days is not None and self.action != "enable_prune":
            raise ValueError("仅启用或调整自动清理时可指定保留期限")
        return self


class HistoryConfirmation(StrictModel):
    token: str = Field(min_length=20, max_length=128)
    confirm: StrictBool


class HistoryPreview(StrictModel):
    token: str
    count: int
    description: str
    expires_at: float


class HistoryResult(StrictModel):
    processed: int


class ArchiveCounts(StrictModel):
    eligible: int = Field(ge=0)
    archived: int = Field(ge=0)
    original_bytes: int = Field(ge=0)
    stored_bytes: int = Field(ge=0)
    prunable: int = Field(ge=0)


class HistoryItem(ArchiveCounts):
    id: str
    name: str
    error: str | None
    supports_automatic_prune: bool = False
    automatic_prune: bool = False
    retention_days: int | None = None


class HistoryStatus(StrictModel):
    allocated_pages: dict[str, int] = Field(default_factory=dict)
    database_bytes: int
    reusable_bytes: int
    wal_bytes: int
    busy: bool
    last_run: float | None
    error: str | None
    items: list[HistoryItem]
    hot_days: int
    automatic: bool
