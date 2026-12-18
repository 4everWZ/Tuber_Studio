"""Portable activity contract. Plugins own execution, checkpoints and resource release."""

import asyncio
from typing import Protocol, runtime_checkable

from pydantic import Field

from .models import StrictModel
from .plugins import PluginMeta


class ActivityYield(asyncio.CancelledError):
    """A stage ceded its resources. Preserve a resumable checkpoint."""


class ActivityContext(StrictModel):
    now: float
    timezone: str
    account_id: str
    character_id: str
    character_version: int
    deadline: float | None = None
    fixed: bool = False
    occurrence: str = ""
    allowed: bool = False


class ActivityOffer(StrictModel):
    available: bool
    reason: str = ""
    phase: str = "idle"
    resources: list[str] = Field(default_factory=list)
    checkpoint: str = ""
    active: bool = False
    manual: bool = False
    pausable: bool = True
    minimum_seconds: int = Field(default=0, ge=0)
    demand: bool = True


@runtime_checkable
class ActivityPlugin(Protocol):
    meta: PluginMeta

    def inspect(self, ctx: ActivityContext) -> ActivityOffer: ...
    async def advance(self, ctx: ActivityContext) -> None: ...
    async def pause(self, ctx: ActivityContext, reason: str) -> None: ...
    async def close(self) -> None: ...
