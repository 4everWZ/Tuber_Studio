"""Data contracts and independent-model (non-LoRA alias) verification."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

ARM_NAMES: tuple[str, str, str] = (
    "legacy_pipeline",
    "improved_primary",
    "lightweight_decision",
)

LORA_CARD_KEYS: tuple[str, ...] = (
    "lora",
    "is_lora",
    "adapter",
    "adapter_name",
    "lora_name",
    "lora_path",
    "adapter_path",
)


@dataclass(frozen=True, slots=True)
class ArmSpec:
    arm_id: str
    label: str
    model_alias: str
    uses_hardened_guards: bool
    is_lightweight_candidate: bool = False


@dataclass(slots=True)
class ModelUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    latency_ms: float = 0.0
    model_calls: int = 0
    model_version: str = ""
    vram_mb: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "latency_ms": round(self.latency_ms, 2),
            "model_calls": self.model_calls,
            "model_version": self.model_version,
            "vram_mb": self.vram_mb,
        }


@dataclass(slots=True)
class ReplyStageRecord:
    case_id: str
    split: str
    bucket: str
    arm: str
    video_id: str
    thread_id: str
    actor_uid: str
    proposed_action: str
    final_action: str
    reason: str
    text: str
    guard_blocked_by: str
    acceptable: bool
    invalid_participation: bool
    false_like: bool
    missed_reply: bool
    critical_missed_reply: bool
    historical_selection: str
    acceptable_actions: list[str]
    usage: ModelUsage = field(default_factory=ModelUsage)
    diagnostic: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "split": self.split,
            "bucket": self.bucket,
            "arm": self.arm,
            "video_id": self.video_id,
            "thread_id": self.thread_id,
            "actor_uid": self.actor_uid,
            "proposed_action": self.proposed_action,
            "final_action": self.final_action,
            "reason": self.reason,
            "text": self.text,
            "guard_blocked_by": self.guard_blocked_by,
            "acceptable": self.acceptable,
            "invalid_participation": self.invalid_participation,
            "false_like": self.false_like,
            "missed_reply": self.missed_reply,
            "critical_missed_reply": self.critical_missed_reply,
            "historical_selection": self.historical_selection,
            "acceptable_actions": self.acceptable_actions,
            "usage": self.usage.to_dict(),
            "diagnostic": self.diagnostic,
        }


def _norm_token(value: Any) -> str:
    return str(value or "").strip().casefold()


def _base_identity(card: dict[str, Any]) -> str:
    for key in ("base_model", "weights_sha256", "model_path", "root", "model_version"):
        val = str(card.get(key) or "").strip()
        if val:
            return val
    return ""


def _has_lora_markers(card: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
    for key in LORA_CARD_KEYS:
        val = card.get(key)
        if val is True or (isinstance(val, str) and val.strip()) or (isinstance(val, (list, dict)) and val):
            reasons.append(f"model_card.{key}")
    if _norm_token(card.get("object")) in {"adapter", "lora", "lora_adapter"}:
        reasons.append("model_card.object=adapter")
    if str(card.get("parent") or "").strip():
        reasons.append("model_card.parent_set")
    for key in ("id", "owned_by", "root"):
        text = _norm_token(card.get(key))
        if "lora" in text or "adapter" in text:
            reasons.append(f"model_card.{key}_contains_lora_or_adapter")
    tags = card.get("tags")
    if isinstance(tags, list) and any("lora" in _norm_token(t) or "adapter" in _norm_token(t) for t in tags):
        reasons.append("model_card.tags_lora_or_adapter")
    return reasons


def audit_model_independence(
    primary_card: dict[str, Any] | None,
    lightweight_card: dict[str, Any] | None,
    *,
    execution_mode: str = "live_gateway",
) -> dict[str, Any]:
    """Verify the lightweight candidate is a genuine independent model and NOT an extra LoRA alias."""
    gateway_interface_requirements = [
        "GET /v1/models 每项返回 base_model、model_version、is_lora、parent（若为 LoRA 须显式标注，禁止伪装成独立底模）",
        "GET /v1/models 或 GET /healthz 可选返回各模型显存占用 vram_mb 与队列等待指标（不保存社交策略）",
    ]
    if execution_mode != "live_gateway":
        return {
            "verified": False,
            "is_lora_alias": False,
            "reason": "synthetic_local_mode_no_live_model_card",
            "primary_model": (primary_card or {}).get("id") or "synthetic-primary",
            "lightweight_model": (lightweight_card or {}).get("id") or "synthetic-lightweight",
            "primary_base_identity": (primary_card or {}).get("base_model") or "unmeasured_synthetic",
            "lightweight_base_identity": (lightweight_card or {}).get("base_model") or "unmeasured_synthetic",
            "lora_markers": [],
            "gateway_interface_requirements": gateway_interface_requirements,
        }

    if not isinstance(primary_card, dict) or not isinstance(lightweight_card, dict):
        return {
            "verified": False,
            "is_lora_alias": False,
            "reason": "missing_model_card",
            "primary_model": (primary_card or {}).get("id") if isinstance(primary_card, dict) else "",
            "lightweight_model": (lightweight_card or {}).get("id") if isinstance(lightweight_card, dict) else "",
            "primary_base_identity": "",
            "lightweight_base_identity": "",
            "lora_markers": [],
            "gateway_interface_requirements": gateway_interface_requirements,
        }

    primary_id = str(primary_card.get("id") or "").strip()
    light_id = str(lightweight_card.get("id") or "").strip()
    lora_markers = _has_lora_markers(lightweight_card)
    primary_base = _base_identity(primary_card)
    light_base = _base_identity(lightweight_card)
    light_parent = str(lightweight_card.get("parent") or "").strip()

    if not primary_id or not light_id or _norm_token(primary_id) == _norm_token(light_id):
        return {
            "verified": False,
            "is_lora_alias": True,
            "reason": "same_model_alias_as_primary",
            "primary_model": primary_id,
            "lightweight_model": light_id,
            "primary_base_identity": primary_base,
            "lightweight_base_identity": light_base,
            "lora_markers": lora_markers,
            "gateway_interface_requirements": gateway_interface_requirements,
        }

    if lora_markers:
        return {
            "verified": False,
            "is_lora_alias": True,
            "reason": "extra_lora_alias_rejected",
            "primary_model": primary_id,
            "lightweight_model": light_id,
            "primary_base_identity": primary_base,
            "lightweight_base_identity": light_base,
            "lora_markers": lora_markers,
            "gateway_interface_requirements": gateway_interface_requirements,
        }

    if light_parent and _norm_token(light_parent) in {_norm_token(primary_id), _norm_token(primary_base)}:
        return {
            "verified": False,
            "is_lora_alias": True,
            "reason": "lightweight_parent_points_to_primary",
            "primary_model": primary_id,
            "lightweight_model": light_id,
            "primary_base_identity": primary_base,
            "lightweight_base_identity": light_base,
            "lora_markers": ["model_card.parent_matches_primary"],
            "gateway_interface_requirements": gateway_interface_requirements,
        }

    if not primary_base or not light_base:
        return {
            "verified": False,
            "is_lora_alias": False,
            "reason": "gateway_model_card_missing_base_identity",
            "primary_model": primary_id,
            "lightweight_model": light_id,
            "primary_base_identity": primary_base,
            "lightweight_base_identity": light_base,
            "lora_markers": [],
            "gateway_interface_requirements": gateway_interface_requirements,
        }

    if _norm_token(primary_base) == _norm_token(light_base):
        return {
            "verified": False,
            "is_lora_alias": True,
            "reason": "shared_base_model_rejected",
            "primary_model": primary_id,
            "lightweight_model": light_id,
            "primary_base_identity": primary_base,
            "lightweight_base_identity": light_base,
            "lora_markers": ["shared_base_identity"],
            "gateway_interface_requirements": gateway_interface_requirements,
        }

    return {
        "verified": True,
        "is_lora_alias": False,
        "reason": "independent_base_model_confirmed",
        "primary_model": primary_id,
        "lightweight_model": light_id,
        "primary_base_identity": primary_base,
        "lightweight_base_identity": light_base,
        "lora_markers": [],
        "gateway_interface_requirements": [],
    }
