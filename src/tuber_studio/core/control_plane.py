"""L0 Control Plane contracts, risk tiers, diff/receipt models, and pure merge helpers."""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Literal, Protocol, runtime_checkable
from uuid import uuid4

from pydantic import Field, StrictBool, TypeAdapter

from .models import StrictModel, content_hash

RiskTier = Literal["T0", "T1", "T2"]
ControlScope = Literal["persistent", "session", "schedule"]
ControlDomain = Literal["live", "operations", "persona", "system"]
ControlKind = Literal["field", "preset", "action"]


class ControlFieldSpec(StrictModel):
    """Schema, risk tier, scope constraints, and model binding for a controllable item."""

    domain: ControlDomain
    target: str = Field(min_length=1, max_length=160)
    title: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    value_schema: dict[str, Any] = Field(default_factory=dict)
    risk_tier: RiskTier = "T0"
    allowed_scopes: list[ControlScope] = Field(default_factory=lambda: ["persistent"], min_length=1)
    kind: ControlKind = "field"
    settings_href: str = Field(default="", max_length=120)
    read_only: bool = False
    model_binding: str | None = Field(default=None, max_length=160)


def system_policy_specs(
    model: type[StrictModel],
    prefix: str,
    fields: dict[str, tuple[str, RiskTier]],
    *,
    settings_href: str = "#settings",
    writable_fields: frozenset[str] = frozenset(),
    session_fields: frozenset[str] = frozenset(),
) -> tuple[ControlFieldSpec, ...]:
    """Describe a workbench policy, allowing explicitly selected non-T2 fields to be edited."""
    return tuple(
        ControlFieldSpec(
            domain="system",
            target=f"system.{prefix}.{name}",
            title=title,
            value_schema=TypeAdapter(model.model_fields[name].rebuild_annotation()).json_schema(),
            model_binding=f"{model.__name__}.{name}",
            allowed_scopes=["persistent", "session"] if (name in session_fields and risk != "T2") else ["persistent"],
            risk_tier=risk,
            read_only=name not in writable_fields or risk == "T2",
            settings_href=settings_href,
        )
        for name, (title, risk) in fields.items()
    )


class ControlOp(StrictModel):
    """Single compiled control operation targeting a domain field, preset, or action."""

    op_id: str = Field(default_factory=lambda: uuid4().hex[:12], min_length=1, max_length=80)
    domain: ControlDomain
    target: str = Field(min_length=1, max_length=160)
    value: Any = None
    params: dict[str, Any] = Field(default_factory=dict)


class ControlBatch(StrictModel):
    """Validated batch of control operations bound to an explicit or inferred scope."""

    scope: ControlScope
    scope_source: Literal["explicit", "inferred"] = "explicit"
    schedule_ref: dict[str, Any] | None = None
    optimistic_scope_hash: str = Field(default="", max_length=128)
    ops: list[ControlOp] = Field(default_factory=list)


class ControlDiffItem(StrictModel):
    """Before/after state diff for a single operation in a preview or receipt."""

    op_id: str = Field(default="", max_length=80)
    domain: ControlDomain
    target: str = Field(min_length=1, max_length=160)
    title: str = Field(default="", max_length=120)
    kind: ControlKind = "field"
    risk_tier: RiskTier = "T0"
    allowed_scopes: list[ControlScope] = Field(default_factory=list)
    before: Any = None
    after: Any = None
    reversible: bool = True
    description: str = Field(default="", max_length=500)


class BlockedT2Item(StrictModel):
    """T2 operation blocked from chat execution with a direct UI settings link."""

    op_id: str = Field(default="", max_length=80)
    domain: ControlDomain
    target: str = Field(min_length=1, max_length=160)
    title: str = Field(default="", max_length=120)
    risk_tier: Literal["T2"] = "T2"
    settings_href: str = Field(default="", max_length=120)
    reason: str = Field(default="", max_length=300)


class ControlPlanPreview(StrictModel):
    """Dry-run preview separating executable ops from T2 blocks with optimistic scope hash."""

    batch_id: str = Field(default_factory=lambda: uuid4().hex[:12], min_length=1, max_length=80)
    scope: ControlScope
    scope_source: Literal["explicit", "inferred"] = "explicit"
    dual_scope: bool = False
    schedule_ref: dict[str, Any] | None = None
    max_risk_tier: RiskTier = "T0"
    optimistic_scope_hash: str = Field(default="", max_length=128)
    preview_version: str = Field(default="", max_length=128)
    expires_at: float | None = None
    executable_ops: list[ControlOp] = Field(default_factory=list)
    diffs: list[ControlDiffItem] = Field(default_factory=list)
    blocked_t2_ops: list[BlockedT2Item] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


RESTRICTED_T2_OPERATION_TARGETS: frozenset[str] = frozenset(
    {
        "browsing.top_level_auto_publish",
        "browsing.reply_auto_publish",
        "browsing.owner_mention_auto_publish",
        "browsing.comment_like_auto_publish",
        "browsing.video_like_auto_publish",
        "browsing.video_fav_auto_publish",
        "browsing.video_coin_auto_publish",
        "browsing.dynamic_like_auto_publish",
        "dynamics.auto_publish",
        "messages.auto_send",
    }
)


class T2ApprovalCreateRequest(StrictModel):
    """Explicit owner request to stage a dedicated restricted T2 auto-publish/auto-send switch change."""

    domain: Literal["operations"] = "operations"
    target: str = Field(min_length=1, max_length=160)
    value: StrictBool
    ttl_seconds: int = Field(default=180, ge=30, le=300)
    reason: str = Field(default="", max_length=300)


class T2ApprovalConfirmRequest(StrictModel):
    """Explicit one-time second confirmation payload for Studio T2 approval execution."""

    preview_version: str = Field(min_length=1, max_length=128)
    expected_value: StrictBool
    confirm_token: str = Field(min_length=1, max_length=128)


class T2ApprovalSummary(StrictModel):
    """Canonical high-risk T2 confirmation view shared by Studio capsule, API, and external channels."""

    approval_id: str = Field(min_length=1, max_length=80)
    request_id: str = Field(min_length=1, max_length=160)
    status: Literal["pending", "applied", "cancelled", "expired", "stale"]
    domain: Literal["operations"] = "operations"
    target: str = Field(min_length=1, max_length=160)
    title: str = Field(default="", max_length=120)
    risk_tier: Literal["T2"] = "T2"
    scope: Literal["persistent"] = "persistent"
    before: bool
    after: bool
    preview_version: str = Field(min_length=1, max_length=128)
    state_hash: str = Field(min_length=1, max_length=128)
    origin_source: str = Field(min_length=1, max_length=120)
    origin_channel: str = Field(default="", max_length=64)
    origin_thread_id: str = Field(default="", max_length=256)
    reason: str = Field(default="", max_length=300)
    created_at: float = 0.0
    expires_at: float = 0.0
    second_confirm_token: str = Field(default="", max_length=128)
    audit_batch_id: str = Field(default="", max_length=80)
    resolved_by: dict[str, Any] | None = None
    resolution_reason: str = Field(default="", max_length=300)


class ControlApprovalSummary(StrictModel):
    """Canonical approval payload shared across Studio Chat, workbench UI, and authorized external channels."""

    request_id: str = Field(min_length=1, max_length=160)
    status: Literal["pending", "applied", "cancelled", "expired"]
    scope: ControlScope
    scope_source: Literal["explicit", "inferred"] = "explicit"
    dual_scope: bool = False
    max_risk_tier: RiskTier = "T1"
    optimistic_scope_hash: str = Field(default="", max_length=128)
    preview_version: str = Field(default="", max_length=128)
    expires_at: float | None = None
    created_at: float = 0.0
    diffs: list[ControlDiffItem] = Field(default_factory=list)
    blocked_t2_ops: list[BlockedT2Item] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    executable_op_ids: list[str] = Field(default_factory=list)
    resolved_by: dict[str, Any] | None = None


class ControlExecutionReceipt(StrictModel):
    """Persisted execution receipt returned after committing a control batch."""

    batch_id: str = Field(min_length=1, max_length=80)
    request_id: str = Field(default="", max_length=160)
    scope: ControlScope
    status: Literal["applied", "rolled_back", "partial", "blocked", "noop"] = "applied"
    max_risk_tier: RiskTier = "T0"
    applied_ops: list[ControlOp] = Field(default_factory=list)
    diffs: list[ControlDiffItem] = Field(default_factory=list)
    blocked_t2_ops: list[BlockedT2Item] = Field(default_factory=list)
    active_overrides: dict[str, Any] = Field(default_factory=dict)
    undoable: bool = True
    undone_at: float | None = None
    created_at: float = 0.0


class ControlUndoResult(StrictModel):
    """Outcome of undoing a committed control batch with drift conflict reporting."""

    batch_id: str = Field(min_length=1, max_length=80)
    status: Literal["undone", "conflict", "not_reversible", "already_undone"]
    restored_ops: list[ControlDiffItem] = Field(default_factory=list)
    conflicts: list[dict[str, Any]] = Field(default_factory=list)
    undone_at: float | None = None
    error: str | None = None


@runtime_checkable
class DomainControlProvider(Protocol):
    """Contract implemented by each L3 domain provider and registered in ControlRegistry."""

    domain: ControlDomain

    def specs(self) -> list[ControlFieldSpec]: ...

    def resolve_risk_tier(
        self,
        target: str,
        value: Any = None,
        params: dict[str, Any] | None = None,
    ) -> RiskTier: ...

    def expand_macros(self, ops: list[ControlOp]) -> list[ControlOp]: ...

    def read_snapshot(self, runtime: Any, *, scope: ControlScope = "session") -> dict[str, Any]: ...

    def read_value(self, runtime: Any, target: str, *, scope: ControlScope = "session") -> Any: ...

    def apply_op(
        self,
        runtime: Any,
        op: ControlOp,
        *,
        scope: ControlScope = "session",
        schedule_ref: dict[str, Any] | None = None,
    ) -> Any: ...

    def clear_overrides(self, runtime: Any) -> Any: ...

    def active_overrides(self, runtime: Any) -> dict[str, Any]: ...

    def internal_only_fields(self) -> dict[str, str]: ...


def compute_scope_hash(identity: Any, snapshots: Any) -> str:
    """Compute a deterministic optimistic-concurrency hash for identity + domain snapshots."""
    return content_hash([identity, snapshots])


def expand_dotted_dict(data: dict[str, Any]) -> dict[str, Any]:
    """Expand dotted-path keys (e.g. 'scene.oc_variant') into a nested dictionary."""
    result: dict[str, Any] = {}
    for key, value in data.items():
        if not isinstance(key, str) or not key:
            continue
        if isinstance(value, dict) and "." not in key:
            nested = expand_dotted_dict(value)
            existing = result.get(key)
            if isinstance(existing, dict):
                result[key] = merge_effective_dict(existing, nested)
            else:
                result[key] = nested
            continue
        parts = key.split(".")
        cursor = result
        for part in parts[:-1]:
            if part not in cursor or not isinstance(cursor[part], dict):
                cursor[part] = {}
            cursor = cursor[part]
        leaf = parts[-1]
        if isinstance(value, dict) and isinstance(cursor.get(leaf), dict):
            cursor[leaf] = merge_effective_dict(cursor[leaf], expand_dotted_dict(value))
        else:
            cursor[leaf] = deepcopy(value)
    return result


def flatten_dotted_dict(data: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    """Flatten nested dictionaries into dotted-path keys while keeping leaf lists/dicts intact."""
    flat: dict[str, Any] = {}
    for key, value in data.items():
        full_key = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict) and value:
            flat.update(flatten_dotted_dict(value, full_key))
        else:
            flat[full_key] = deepcopy(value)
    return flat


def merge_effective_dict(base: dict[str, Any], overrides: dict[str, Any] | None) -> dict[str, Any]:
    """Deep-merge overrides onto a copy of base without mutating either input."""
    merged = deepcopy(base)
    if not overrides:
        return merged
    expanded = expand_dotted_dict(overrides)
    for key, value in expanded.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = merge_effective_dict(merged[key], value)
        else:
            merged[key] = deepcopy(value)
    return merged
