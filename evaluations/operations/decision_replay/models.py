"""Data contracts and independent-model (non-LoRA alias / missing model) verification."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

PRIMARY_ARM_NAMES: tuple[str, str] = (
    "ablation_unguarded_primary",
    "guarded_primary",
)
ARM_NAMES: tuple[str, str, str] = (
    "ablation_unguarded_primary",
    "guarded_primary",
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

GATEWAY_INTERFACE_REQUIREMENTS: tuple[str, ...] = (
    "GET /llm/v1/models（或 /v1/models）每项显式返回 base_model、model_version、is_lora、parent（若为 LoRA 须显式标注，禁止伪装成独立底模）",
    "GET /llm/v1/models 或 GET /healthz 可选返回各已加载模型的 vram_mb 与队列等待指标（网关不保存社交策略）",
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
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    latency_ms: float | None = None
    model_calls: int = 0
    model_version: str = ""
    vram_mb: float | None = None
    measured: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "latency_ms": round(self.latency_ms, 2) if self.latency_ms is not None else None,
            "model_calls": self.model_calls,
            "model_version": self.model_version,
            "vram_mb": self.vram_mb,
            "measured": self.measured,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> ModelUsage:
        if not isinstance(data, dict):
            return cls()
        return cls(
            prompt_tokens=data.get("prompt_tokens"),
            completion_tokens=data.get("completion_tokens"),
            total_tokens=data.get("total_tokens"),
            latency_ms=data.get("latency_ms"),
            model_calls=int(data.get("model_calls") or 0),
            model_version=str(data.get("model_version") or ""),
            vram_mb=data.get("vram_mb"),
            measured=bool(data.get("measured")),
        )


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
    lightweight_alias: str = "",
) -> dict[str, Any]:
    """Verify lightweight candidate is an independent model; reject LoRA aliases or missing models."""
    reqs = list(GATEWAY_INTERFACE_REQUIREMENTS)
    primary_id = str((primary_card or {}).get("id") or "").strip() if isinstance(primary_card, dict) else ""
    light_id = (
        str(lightweight_card.get("id") or "").strip()
        if isinstance(lightweight_card, dict)
        else str(lightweight_alias or "").strip()
    )
    primary_base = _base_identity(primary_card) if isinstance(primary_card, dict) else ""
    light_base = _base_identity(lightweight_card) if isinstance(lightweight_card, dict) else ""

    if execution_mode == "fixture_pipeline":
        return {
            "verified": False,
            "lightweight_present": False,
            "is_lora_alias": False,
            "reason": "fixture_pipeline_mode_no_live_models",
            "primary_model": primary_id or "fixture",
            "lightweight_model": light_id or "unconfigured",
            "primary_base_identity": "未测（夹具模式）",
            "lightweight_base_identity": "未测（夹具模式）",
            "lora_markers": [],
            "gateway_interface_requirements": reqs,
        }

    if execution_mode == "replay_proposals":
        return {
            "verified": False,
            "lightweight_present": isinstance(lightweight_card, dict) and bool(light_id),
            "is_lora_alias": False,
            "reason": "replay_proposals_mode_cross_version_only",
            "primary_model": primary_id,
            "lightweight_model": light_id or "missing",
            "primary_base_identity": primary_base or "from_frozen_proposals",
            "lightweight_base_identity": light_base or "missing",
            "lora_markers": [],
            "gateway_interface_requirements": reqs,
        }

    if not isinstance(primary_card, dict) or not primary_id:
        return {
            "verified": False,
            "lightweight_present": False,
            "is_lora_alias": False,
            "reason": "missing_primary_model_card",
            "primary_model": primary_id,
            "lightweight_model": light_id,
            "primary_base_identity": "",
            "lightweight_base_identity": "",
            "lora_markers": [],
            "gateway_interface_requirements": reqs,
        }

    if not isinstance(lightweight_card, dict) or not str(lightweight_card.get("id") or "").strip():
        return {
            "verified": False,
            "lightweight_present": False,
            "is_lora_alias": False,
            "reason": "lightweight_model_unavailable_on_gateway",
            "primary_model": primary_id,
            "lightweight_model": light_id or "未配置/未部署",
            "primary_base_identity": primary_base or primary_id,
            "lightweight_base_identity": "缺失（网关未就绪）",
            "lora_markers": [],
            "gateway_interface_requirements": reqs,
        }

    lora_markers = _has_lora_markers(lightweight_card)
    light_parent = str(lightweight_card.get("parent") or "").strip()

    if _norm_token(primary_id) == _norm_token(light_id):
        return {
            "verified": False,
            "lightweight_present": True,
            "is_lora_alias": True,
            "reason": "same_model_alias_as_primary",
            "primary_model": primary_id,
            "lightweight_model": light_id,
            "primary_base_identity": primary_base,
            "lightweight_base_identity": light_base,
            "lora_markers": lora_markers,
            "gateway_interface_requirements": reqs,
        }

    if lora_markers:
        return {
            "verified": False,
            "lightweight_present": True,
            "is_lora_alias": True,
            "reason": "extra_lora_alias_rejected",
            "primary_model": primary_id,
            "lightweight_model": light_id,
            "primary_base_identity": primary_base,
            "lightweight_base_identity": light_base,
            "lora_markers": lora_markers,
            "gateway_interface_requirements": reqs,
        }

    if light_parent and _norm_token(light_parent) in {_norm_token(primary_id), _norm_token(primary_base)}:
        return {
            "verified": False,
            "lightweight_present": True,
            "is_lora_alias": True,
            "reason": "lightweight_parent_points_to_primary",
            "primary_model": primary_id,
            "lightweight_model": light_id,
            "primary_base_identity": primary_base,
            "lightweight_base_identity": light_base,
            "lora_markers": ["model_card.parent_matches_primary"],
            "gateway_interface_requirements": reqs,
        }

    if not primary_base or not light_base:
        return {
            "verified": False,
            "lightweight_present": True,
            "is_lora_alias": False,
            "reason": "gateway_model_card_missing_base_identity",
            "primary_model": primary_id,
            "lightweight_model": light_id,
            "primary_base_identity": primary_base,
            "lightweight_base_identity": light_base,
            "lora_markers": [],
            "gateway_interface_requirements": reqs,
        }

    if _norm_token(primary_base) == _norm_token(light_base):
        return {
            "verified": False,
            "lightweight_present": True,
            "is_lora_alias": True,
            "reason": "shared_base_model_rejected",
            "primary_model": primary_id,
            "lightweight_model": light_id,
            "primary_base_identity": primary_base,
            "lightweight_base_identity": light_base,
            "lora_markers": ["shared_base_identity"],
            "gateway_interface_requirements": reqs,
        }

    return {
        "verified": True,
        "lightweight_present": True,
        "is_lora_alias": False,
        "reason": "independent_base_model_confirmed",
        "primary_model": primary_id,
        "lightweight_model": light_id,
        "primary_base_identity": primary_base,
        "lightweight_base_identity": light_base,
        "lora_markers": [],
        "gateway_interface_requirements": [],
    }
