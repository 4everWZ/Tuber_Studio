"""Protocol and adapter helpers for live room entry capability and source trust."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from pydantic import Field

from ...core.live_plugins import (
    GiftResolution,
    LiveSessionHost,
    PluginEventOutcome,
    PluginManifest,
)
from ...core.models import StrictModel

DEFAULT_ENTRY_UNAVAILABLE_REASON = "当前平台未挂载原生入场事件解析适配器，可信入场不可用"


class LiveEntryCapability(StrictModel):
    """Declarative room-entry parsing capability and trust policy for a platform adapter."""

    platform: str = Field(min_length=1, max_length=64)
    native_entry_supported: bool = False
    confirmed_sources: tuple[str, ...] = ()
    requires_verified_account: bool = True
    unavailable_reason: str = Field(default=DEFAULT_ENTRY_UNAVAILABLE_REASON, max_length=240)


class LiveEntryValidation(StrictModel):
    """Outcome of validating an incoming entry activity against registered adapters."""

    accepted: bool
    source: str = ""
    reason: str = ""
    unavailable: bool = False


@runtime_checkable
class LiveEntrySourcePlugin(Protocol):
    """Optional LivePlugin protocol for adapters declaring room-entry capability and trust rules."""

    def entry_capability(self) -> LiveEntryCapability: ...

    def validate_entry_event(
        self,
        host: LiveSessionHost | None,
        event: Any,
        entry_meta: dict[str, Any],
        *,
        session_id: str,
        verified_account_id: str | None = None,
    ) -> LiveEntryValidation: ...


@runtime_checkable
class LiveEntryResolver(Protocol):
    """Narrow protocol consumed by LivePresenceLedger without depending on concrete adapters."""

    def entry_capabilities(self) -> list[LiveEntryCapability]: ...

    def entry_capability_for(self, platform: str) -> LiveEntryCapability: ...

    def validate_entry_event(
        self,
        host: Any,
        event: Any,
        entry_meta: dict[str, Any],
        *,
        session_id: str,
        verified_account_id: str | None = None,
    ) -> LiveEntryValidation: ...


class DeclaredEntrySourcePlugin:
    """Reusable LivePlugin + LiveEntrySourcePlugin base backed by a declarative capability."""

    emits_action_receipt: bool = False

    def __init__(self, manifest: PluginManifest, capability: LiveEntryCapability) -> None:
        self.manifest = PluginManifest.model_validate(manifest)
        self._capability = LiveEntryCapability.model_validate(capability)

    def entry_capability(self) -> LiveEntryCapability:
        return self._capability.model_copy(deep=True)

    def validate_entry_event(
        self,
        host: LiveSessionHost | None,
        event: Any,
        entry_meta: dict[str, Any],
        *,
        session_id: str,
        verified_account_id: str | None = None,
    ) -> LiveEntryValidation:
        cap = self._capability
        if not cap.native_entry_supported:
            return LiveEntryValidation(
                accepted=False,
                unavailable=True,
                reason=cap.unavailable_reason or DEFAULT_ENTRY_UNAVAILABLE_REASON,
            )
        source = str(entry_meta.get("source") or "").strip()
        if not source or source not in cap.confirmed_sources:
            return LiveEntryValidation(
                accepted=False,
                unavailable=False,
                reason="入场来源未在已注册适配器声明的已确认来源内，未知不认",
            )
        if cap.requires_verified_account and not str(verified_account_id or "").strip():
            return LiveEntryValidation(
                accepted=False,
                unavailable=False,
                reason="该平台入场事件缺少已核验账号绑定，不记为可信入场",
            )
        return LiveEntryValidation(accepted=True, source=source, reason="ok", unavailable=False)

    def status(self, host: LiveSessionHost) -> dict[str, Any]:
        return self._capability.model_dump()

    def is_active(self, host: LiveSessionHost) -> bool:
        return bool(self._capability.native_entry_supported and host.state == "live")

    def has_blocking_task(self, host: LiveSessionHost) -> bool:
        return False

    async def on_activate(self, host: LiveSessionHost) -> dict[str, Any]:
        return {"plugin_id": self.manifest.id, **self._capability.model_dump()}

    async def on_deactivate(self, host: LiveSessionHost, *, graceful: bool = True) -> dict[str, Any]:
        return {"plugin_id": self.manifest.id, "graceful": graceful}

    async def on_event(
        self,
        host: LiveSessionHost,
        event: Any,
        gift_resolution: GiftResolution | None = None,
    ) -> PluginEventOutcome | None:
        return None

    async def on_tick(self, host: LiveSessionHost, *, now: float | None = None) -> dict[str, Any] | None:
        return None

    async def execute_action(
        self,
        host: LiveSessionHost,
        action: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        raise ValueError(f"入场适配器插件 {self.manifest.id} 不支持动作: {action}")

    def prompt_context(self, host: LiveSessionHost, event: Any = None) -> dict[str, Any] | None:
        return None


def build_mock_entry_source_plugin() -> DeclaredEntrySourcePlugin:
    """Build the local studio/mock entry adapter registered at the live plugin wiring boundary."""
    return DeclaredEntrySourcePlugin(
        manifest=PluginManifest(
            id="mock_entry_source",
            name="工作台模拟入场适配器",
            category="capability",
            description="为工作台本地模拟直播事件声明可信入场来源与校验边界",
            exclusive_slots=["none"],
            can_rotate=False,
            graceful_boundary="immediate",
            default_enabled=True,
        ),
        capability=LiveEntryCapability(
            platform="mock",
            native_entry_supported=True,
            confirmed_sources=("mock_entry",),
            requires_verified_account=False,
            unavailable_reason="",
        ),
    )


def build_builtin_entry_source_plugins() -> tuple[DeclaredEntrySourcePlugin, ...]:
    """Return built-in live entry source adapters actually backed by real event parsers.

    Real external platforms currently have no native live-room entry event parser in this
    repository, so none are declared native-entry-capable by default (fail-closed unavailable).
    """
    return (build_mock_entry_source_plugin(),)
