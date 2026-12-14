"""Strict Pydantic models for Always-On Background Goals and durable checkpoints."""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from ...core.control_plane import RiskTier
from ...core.models import StrictModel

GoalTrigger = Literal["manual", "schedule", "event", "state_change"]
GoalDomain = Literal["research", "bilibili", "game", "creative", "general"]
GoalStatus = Literal["active", "waiting_approval", "paused", "completed", "cancelled", "failed"]
GoalScope = Literal["owner", "public"]
GoalStepStatus = Literal[
    "pending",
    "running",
    "completed",
    "waiting_approval",
    "approved",
    "rejected",
    "failed",
    "skipped",
    "cancelled",
]

_MAX_CHECKPOINT_STATE_BYTES = 64_000
_MAX_PENDING_ACTION_BYTES = 16_000
_MAX_APPROVAL_BYTES = 16_000
_MAX_METADATA_BYTES = 16_000


def _check_json_size(value: Any, max_bytes: int, field_name: str) -> Any:
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > max_bytes:
        raise ValueError(f"{field_name} 超出大小限制（最大 {max_bytes} 字节）")
    return value


class GoalCheckpoint(StrictModel):
    """Durable, restart-safe execution checkpoint for an Always-On goal."""

    step_index: int = Field(default=0, ge=0)
    cursor: str | None = Field(default=None, max_length=256)
    last_step_id: str | None = Field(default=None, max_length=120)
    completed_steps: list[str] = Field(default_factory=list, max_length=200)
    pending_action: dict[str, Any] | None = None
    approved_receipts: list[dict[str, Any]] = Field(default_factory=list, max_length=50)
    state: dict[str, Any] = Field(default_factory=dict)
    attempts: int = Field(default=0, ge=0)
    consecutive_failures: int = Field(default=0, ge=0)
    depth: int = Field(default=0, ge=0, le=1)
    notes: str = Field(default="", max_length=1000)

    @field_validator("state")
    @classmethod
    def _bounded_state(cls, value: dict[str, Any]) -> dict[str, Any]:
        return _check_json_size(value, _MAX_CHECKPOINT_STATE_BYTES, "checkpoint.state")

    @field_validator("pending_action")
    @classmethod
    def _bounded_pending_action(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is not None:
            _check_json_size(value, _MAX_PENDING_ACTION_BYTES, "checkpoint.pending_action")
        return value

    @field_validator("approved_receipts")
    @classmethod
    def _bounded_receipts(cls, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        _check_json_size(value, _MAX_CHECKPOINT_STATE_BYTES, "checkpoint.approved_receipts")
        return value


class GoalCreate(StrictModel):
    """Validated creation payload for a persistent Always-On goal."""

    goal_id: str | None = Field(default=None, min_length=1, max_length=120)
    account_id: str = Field(default="", max_length=100)
    character_id: str = Field(default="", max_length=100)
    scope: GoalScope = "owner"
    domain: GoalDomain = "general"
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=4000)
    trigger: GoalTrigger = "manual"
    trigger_config: dict[str, Any] = Field(default_factory=dict)
    priority: int = Field(default=50, ge=0, le=100)
    risk_tier: RiskTier = "T0"
    requires_approval: bool = False
    max_retries: int = Field(default=3, ge=0, le=20)
    backoff_base_seconds: float = Field(default=30.0, ge=0.0, le=86400.0)
    backoff_max_seconds: float = Field(default=3600.0, ge=0.0, le=86400.0)
    next_run_at: float | None = Field(default=None, ge=0.0)
    checkpoint: GoalCheckpoint = Field(default_factory=GoalCheckpoint)
    metadata: dict[str, Any] = Field(default_factory=dict)
    dedup_key: str | None = Field(default=None, max_length=240)

    @field_validator("title")
    @classmethod
    def _clean_title(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("目标标题不能为空")
        return cleaned

    @field_validator("description")
    @classmethod
    def _clean_description(cls, value: str) -> str:
        return value.strip()

    @field_validator("trigger_config", "metadata")
    @classmethod
    def _bounded_dicts(cls, value: dict[str, Any]) -> dict[str, Any]:
        return _check_json_size(value, _MAX_METADATA_BYTES, "goal_config")

    @model_validator(mode="after")
    def _validate_backoff_and_depth(self) -> GoalCreate:
        if self.backoff_max_seconds > 0 and self.backoff_base_seconds > self.backoff_max_seconds:
            raise ValueError("backoff_max_seconds 必须大于或等于 backoff_base_seconds")
        meta_depth = self.metadata.get("depth")
        if meta_depth is not None:
            if not isinstance(meta_depth, int) or isinstance(meta_depth, bool) or meta_depth < 0 or meta_depth > 1:
                raise ValueError("目标派发深度必须满足 0 <= depth <= 1")
        return self


class GoalPatch(StrictModel):
    """Partial update payload for mutating an existing Always-On goal."""

    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=4000)
    status: GoalStatus | None = None
    trigger: GoalTrigger | None = None
    trigger_config: dict[str, Any] | None = None
    priority: int | None = Field(default=None, ge=0, le=100)
    risk_tier: RiskTier | None = None
    requires_approval: bool | None = None
    max_retries: int | None = Field(default=None, ge=0, le=20)
    backoff_base_seconds: float | None = Field(default=None, ge=0.0, le=86400.0)
    backoff_max_seconds: float | None = Field(default=None, ge=0.0, le=86400.0)
    next_run_at: float | None = Field(default=None, ge=0.0)
    clear_next_run_at: bool = False
    last_run_at: float | None = Field(default=None, ge=0.0)
    last_error: str | None = Field(default=None, max_length=1000)
    clear_last_error: bool = False
    checkpoint: GoalCheckpoint | None = None
    approval_payload: dict[str, Any] | None = None
    clear_approval_payload: bool = False
    pending_task_control: Literal["pause", "resume", "cancel"] | None = None
    clear_pending_task_control: bool = False
    metadata: dict[str, Any] | None = None

    @field_validator("title")
    @classmethod
    def _clean_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("目标标题不能为空")
        return cleaned

    @field_validator("approval_payload")
    @classmethod
    def _bounded_approval(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is not None:
            _check_json_size(value, _MAX_APPROVAL_BYTES, "approval_payload")
        return value

    @field_validator("trigger_config", "metadata")
    @classmethod
    def _bounded_dicts(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is not None:
            _check_json_size(value, _MAX_METADATA_BYTES, "goal_patch_config")
        return value


class AlwaysOnGoal(StrictModel):
    """Canonical persisted Always-On goal record."""

    id: str = Field(min_length=1, max_length=120)
    account_id: str = Field(default="", max_length=100)
    character_id: str = Field(default="", max_length=100)
    scope: GoalScope = "owner"
    domain: GoalDomain = "general"
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=4000)
    trigger: GoalTrigger = "manual"
    trigger_config: dict[str, Any] = Field(default_factory=dict)
    status: GoalStatus = "active"
    priority: int = Field(default=50, ge=0, le=100)
    risk_tier: RiskTier = "T0"
    requires_approval: bool = False
    max_retries: int = Field(default=3, ge=0, le=20)
    backoff_base_seconds: float = Field(default=30.0, ge=0.0, le=86400.0)
    backoff_max_seconds: float = Field(default=3600.0, ge=0.0, le=86400.0)
    next_run_at: float | None = None
    last_run_at: float | None = None
    last_error: str | None = None
    checkpoint: GoalCheckpoint = Field(default_factory=GoalCheckpoint)
    approval_payload: dict[str, Any] | None = None
    pending_task_control: Literal["pause", "resume", "cancel"] | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    dedup_key: str | None = None
    created_at: float
    updated_at: float


class GoalStepRecord(StrictModel):
    """Persisted step execution / approval receipt entry in `always_on_goal_steps`."""

    id: str = Field(min_length=1, max_length=120)
    goal_id: str = Field(min_length=1, max_length=120)
    step_index: int = Field(ge=0)
    action: str = Field(default="execute", min_length=1, max_length=120)
    status: GoalStepStatus
    risk_tier: RiskTier = "T0"
    input_payload: dict[str, Any] = Field(default_factory=dict)
    output_payload: dict[str, Any] = Field(default_factory=dict)
    approval_payload: dict[str, Any] | None = None
    approval_receipt: dict[str, Any] | None = None
    error: str | None = None
    created_at: float
    updated_at: float


class GoalExecutionResult(StrictModel):
    """Structured outcome returned by an injected goal task executor."""

    status: Literal["continue", "blocked", "completed", "waiting_approval", "awaiting_approval", "paused", "failed"] = "completed"
    step_id: str | None = Field(default=None, max_length=120)
    action: str = Field(default="execute", min_length=1, max_length=120)
    summary: str = Field(default="", max_length=500)
    checkpoint: GoalCheckpoint | dict[str, Any] | None = None
    state_patch: dict[str, Any] | None = None
    cursor: str | None = Field(default=None, max_length=256)
    output: dict[str, Any] = Field(default_factory=dict)
    requires_approval: bool = False
    risk_tier: RiskTier = "T0"
    external_publication: bool = False
    irreversible: bool = False
    high_risk: bool = False
    approval_payload: dict[str, Any] | None = None
    next_run_at: float | None = Field(default=None, ge=0.0)
    error: str | None = Field(default=None, max_length=1000)


_HIGH_RISK_ACTION_PREFIXES = (
    "publish_",
    "post_",
    "send_dm",
    "delete_",
    "update_credentials",
    "auto_publish",
    "modify_control_t2",
)
_HIGH_RISK_ACTIONS = frozenset(
    {
        "publish_dynamic",
        "publish_comment",
        "publish_video",
        "send_dm",
        "external_publish",
        "irreversible_action",
        "t2_setting_change",
    }
)


def is_high_risk_action_name(action: str | None) -> bool:
    """Return True when an action name implies external publication, deletion, or T2 change."""
    name = str(action or "").strip().lower()
    return bool(name) and (
        name in _HIGH_RISK_ACTIONS or any(name.startswith(prefix) for prefix in _HIGH_RISK_ACTION_PREFIXES)
    )


def higher_risk_tier(a: RiskTier, b: RiskTier) -> RiskTier:
    """Return the stricter of two Control Plane risk tiers."""
    order = {"T0": 0, "T1": 1, "T2": 2}
    return a if order.get(a, 0) >= order.get(b, 0) else b


def normalize_execution_result(raw: Any) -> GoalExecutionResult:
    """Normalize dict/string executor output into a strict `GoalExecutionResult`."""
    if isinstance(raw, GoalExecutionResult):
        return raw
    if isinstance(raw, dict):
        payload = dict(raw)
        if "status" not in payload:
            if payload.get("requires_approval") or payload.get("approval_payload"):
                payload["status"] = "waiting_approval"
            elif payload.get("done") is False:
                payload["status"] = "continue"
            else:
                payload["status"] = "completed"
        payload.pop("done", None)
        if "receipt" in payload and "output" not in payload:
            payload["output"] = payload.pop("receipt")
        if "message" in payload and "summary" not in payload:
            payload["summary"] = str(payload.pop("message") or "")
        return GoalExecutionResult.model_validate(payload)
    return GoalExecutionResult(status="completed", summary=str(raw or ""))


def matching_approval_receipt(goal: AlwaysOnGoal, *, now: float) -> dict[str, Any] | None:
    """Return an unconsumed, unexpired approval receipt matching the current step_index."""
    step_index = goal.checkpoint.step_index
    consumed = {str(x) for x in goal.checkpoint.state.get("_consumed_approval_ids", ())}
    for receipt in reversed(goal.checkpoint.approved_receipts):
        if receipt.get("decision") != "approved":
            continue
        approval_id = str(receipt.get("approval_id") or "")
        if approval_id and approval_id in consumed:
            continue
        expires_at = receipt.get("expires_at")
        if expires_at is not None and float(expires_at) <= now:
            continue
        if int(receipt.get("step_index", -1)) == step_index:
            return receipt
    return None


def assess_pre_execution_risk(goal: AlwaysOnGoal) -> tuple[bool, RiskTier, str, dict[str, Any]]:
    """Determine whether executing the current goal step requires T1/T2 approval first."""
    pending = goal.checkpoint.pending_action if isinstance(goal.checkpoint.pending_action, dict) else {}
    meta = goal.metadata if isinstance(goal.metadata, dict) else {}
    action_name = str(pending.get("action") or meta.get("action") or "execute")
    explicit_tier: RiskTier = "T0"
    for candidate in (pending.get("risk_tier"), meta.get("risk_tier"), goal.risk_tier):
        if candidate in ("T0", "T1", "T2"):
            explicit_tier = higher_risk_tier(explicit_tier, candidate)  # type: ignore[arg-type]

    high_risk_flag = bool(
        pending.get("external_publication")
        or pending.get("irreversible")
        or meta.get("external_publication")
        or meta.get("irreversible")
        or is_high_risk_action_name(action_name)
    )
    flagged_risky = bool(
        goal.requires_approval
        or pending.get("requires_approval")
        or pending.get("high_risk")
        or meta.get("high_risk")
        or high_risk_flag
    )
    if flagged_risky and explicit_tier == "T0":
        explicit_tier = "T2" if high_risk_flag else "T1"
    needs_approval = flagged_risky or explicit_tier in {"T1", "T2"}
    details = {
        "action": action_name,
        "summary": str(pending.get("summary") or meta.get("approval_summary") or f"执行 {goal.title}"),
        "reason": str(pending.get("reason") or f"操作风险等级为 {explicit_tier}，需确认后执行"),
        "target": pending.get("target") or meta.get("target"),
        "preview": pending.get("preview") or meta.get("preview"),
    }
    return needs_approval, explicit_tier, action_name, details
