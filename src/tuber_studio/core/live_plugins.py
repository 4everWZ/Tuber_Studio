"""L0 contracts, schemas, and protocols for pluggable live games, shows, and capabilities."""

from __future__ import annotations

from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import Field

from .models import StrictModel
from .plugins import PluginMeta

PluginCategory = Literal["game", "show", "music", "capability"]
PluginSlot = Literal["stage_activity", "canvas_overlay", "audio_stage", "none"]
GracefulBoundary = Literal["immediate", "round_end", "song_end", "step_end"]
RotationTrigger = Literal["manual", "round_end", "duration", "vote"]
GiftEffectKind = Literal["sentiment", "overtime_extend", "overtime_energy", "plugin_action", "custom"]
RoomStatusSection = Literal["all", "time", "plugins", "schedule", "music", "gifts", "account"]
LIVE_SOURCE_PROOF_KEY = "_live_source_proof"


class LiveSourceProof(StrictModel):
    """Opaque, plugin-owned evidence requiring validation before public delivery."""

    plugin_id: str = Field(min_length=1, max_length=48)
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class PluginActionSpec(StrictModel):
    """Declarative action exposed by a live plugin for UI, chat control, and gift triggers."""

    action: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=64)
    description: str = Field(default="", max_length=240)
    params_schema: dict[str, Any] = Field(default_factory=dict)
    supports_chat: bool = True
    supports_live: bool = True
    supports_silent: bool = False
    requires_confirmation: bool = False


def live_action_acknowledged(result: dict[str, Any]) -> bool:
    """An accepted domain result may still only be enqueued; do not issue a new receipt for failure/no-op."""
    return (
        bool(result) and result.get("changed") is not False and result.get("executed") is not False
        and result.get("ok") is not False and not result.get("error")
        and result.get("status") not in {"failed", "blocked", "rejected", "uncertain", "unconfirmed", "cancelled", "skipped"}
    )


class GiftSemanticRule(StrictModel):
    """Rule mapping a live gift (by name and/or coin range) to meaning and optional effect."""

    id: str = Field(default="", max_length=64)
    gift_names: list[str] = Field(default_factory=list, max_length=32)
    min_coin: int = Field(default=0, ge=0, le=1_000_000)
    max_coin: int | None = Field(default=None, ge=0, le=1_000_000)
    meaning: str = Field(min_length=1, max_length=240)
    effect_kind: GiftEffectKind = "sentiment"
    target_plugin_id: str | None = Field(default=None, max_length=48)
    action: str | None = Field(default=None, max_length=64)
    action_params: dict[str, Any] = Field(default_factory=dict)
    energy_bonus: float = Field(default=0.0, ge=0.0, le=10000.0)
    extend_minutes: int = Field(default=0, ge=0, le=240)
    require_plugin_enabled: bool = True
    priority: int = Field(default=100, ge=0, le=10000)
    enabled: bool = True


class GiftCatalogConfig(StrictModel):
    """Operator-configured gift semantics catalog persisted without hardcoded OC defaults."""

    rules: list[GiftSemanticRule] = Field(default_factory=list, max_length=200)
    unmatched_default_meaning: str = Field(
        default="感谢支持，收到了观众的礼物心意",
        min_length=1,
        max_length=240,
    )


class GiftResolution(StrictModel):
    """Structured outcome from resolving and executing a live gift event."""

    gift_name: str = ""
    coins: int = 0
    count: int = 1
    sender_name: str = ""
    matched_rule_id: str | None = None
    meaning: str = ""
    effect_kind: GiftEffectKind = "sentiment"
    executed: bool = False
    blocked_reason: str | None = None
    target_plugin_id: str | None = None
    action: str | None = None
    effect_result: dict[str, Any] = Field(default_factory=dict)


class PluginManifest(StrictModel):
    """Static metadata, mutex constraints, actions, and gift defaults for a live plugin."""

    id: str = Field(pattern=r"^[a-z0-9_]{1,48}$")
    name: str = Field(min_length=1, max_length=80)
    category: PluginCategory
    description: str = Field(default="", max_length=400)
    exclusive_slots: list[PluginSlot] = Field(default_factory=list)
    conflicts_with: list[str] = Field(default_factory=list)
    config_mutex_groups: list[str] = Field(default_factory=list)
    requires: list[str] = Field(default_factory=list)
    can_rotate: bool = True
    graceful_boundary: GracefulBoundary = "immediate"
    default_enabled: bool = True
    default_layout: Literal["chat", "karaoke", "game"] | None = None
    actions: list[PluginActionSpec] = Field(default_factory=list)
    default_gift_effects: list[GiftSemanticRule] = Field(default_factory=list)
    supports_live_tool: bool = False
    live_tool_schema: dict[str, Any] | None = None
    supports_chat_control: bool = True

    def to_plugin_meta(self) -> PluginMeta:
        """Convert this LivePlugin manifest to a unified L0 PluginMeta."""
        capabilities = [f"category:{self.category}"]
        for slot in self.exclusive_slots:
            if slot != "none":
                capabilities.append(f"slot:{slot}")
        if self.supports_live_tool:
            capabilities.append("live_tool")
        if self.supports_chat_control:
            capabilities.append("chat_control")
        for spec in self.actions:
            capabilities.append(f"action:{spec.action}")
        return PluginMeta(
            id=self.id,
            domain="live",
            name=self.name,
            description=self.description,
            default_enabled=self.default_enabled,
            requires=list(self.requires),
            capabilities=capabilities,
            origin="builtin",
        )


class LivePluginSessionConfig(StrictModel):
    """Active/persisted plugin combination, slot selection, and rotation settings."""

    enabled_plugins: list[str] = Field(default_factory=list)
    active_slot_plugins: dict[str, str] = Field(default_factory=dict)
    rotation_enabled: bool = False
    rotation_pool: list[str] = Field(default_factory=list)
    rotation_trigger: RotationTrigger = "manual"
    rotation_interval_minutes: int = Field(default=20, ge=1, le=360)
    plugin_settings: dict[str, dict[str, Any]] = Field(default_factory=dict)


class MutexConflictItem(StrictModel):
    """Single config-time or runtime mutex conflict detected across plugins."""

    layer: Literal["config", "runtime"]
    kind: Literal[
        "conflicts_with",
        "mutex_group",
        "missing_requirement",
        "slot_not_rotatable",
        "exclusive_slot",
        "unknown_plugin",
    ]
    plugin_id: str
    other_plugin_id: str | None = None
    slot: PluginSlot | None = None
    mutex_group: str | None = None
    reason: str


class MutexValidationResult(StrictModel):
    """Result of two-layer plugin mutex and dependency validation."""

    valid: bool
    conflicts: list[MutexConflictItem] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    normalized_config: LivePluginSessionConfig | None = None


class PluginEventOutcome(StrictModel):
    """Result emitted when a live plugin handles an incoming room event."""

    plugin_id: str
    kind: str
    handled: bool = True
    needs_llm_reply: bool = True
    summary: str = ""
    data: dict[str, Any] = Field(default_factory=dict)
    fallback_text: str | None = None
    suppress_further_dispatch: bool = False


@runtime_checkable
class LiveSessionHost(Protocol):
    """Host interface passed into LivePlugin implementations without coupling to LiveSession."""

    store: Any
    settings: Any
    runtime: Any
    state: str
    session_id: str | None
    interactive_rules: Any
    overtime_theater: Any
    cold_director: Any
    media: Any
    online_songs: Any
    activity_filter: Any
    game_livestream: Any
    draw_and_guess: Any
    turtle_soup: Any
    roast_radio: Any

    def timezone(self) -> str: ...
    def options(self) -> Any: ...
    def fine_settings(self) -> dict[str, Any]: ...
    async def send_overlay(self, message: dict[str, Any]) -> Any: ...


@runtime_checkable
class LivePlugin(Protocol):
    """Protocol implemented by all built-in and external live plugins."""

    manifest: PluginManifest

    def status(self, host: LiveSessionHost) -> dict[str, Any]: ...
    def is_active(self, host: LiveSessionHost) -> bool: ...
    def has_blocking_task(self, host: LiveSessionHost) -> bool: ...
    async def on_activate(self, host: LiveSessionHost) -> dict[str, Any]: ...
    async def on_deactivate(self, host: LiveSessionHost, *, graceful: bool = True) -> dict[str, Any]: ...
    async def on_event(
        self,
        host: LiveSessionHost,
        event: Any,
        gift_resolution: GiftResolution | None = None,
    ) -> PluginEventOutcome | None: ...
    async def on_tick(self, host: LiveSessionHost, *, now: float | None = None) -> dict[str, Any] | None: ...
    async def execute_action(
        self,
        host: LiveSessionHost,
        action: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...
    def prompt_context(self, host: LiveSessionHost, event: Any = None) -> dict[str, Any] | None: ...


@runtime_checkable
class LiveSourceValidator(Protocol):
    """Optional plugin contract for revocable public evidence."""

    def validate_source_proof(self, host: LiveSessionHost, digest: str) -> bool: ...
