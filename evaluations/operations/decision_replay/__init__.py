"""Lightweight decision model independent replay & 3-arm blind evaluation harness."""

from .dataset import DEFAULT_DATASET_PATH, load_and_validate_dataset
from .metrics import (
    build_blind_packet,
    compute_candidate_stage_metrics,
    compute_multiturn_metrics,
    compute_reply_stage_metrics,
    concentration_delta,
    evaluate_adoption_gate,
    safe_rate,
)
from .models import ARM_NAMES, ArmSpec, audit_model_independence
from .runner import run_decision_replay

__all__ = [
    "ARM_NAMES",
    "ArmSpec",
    "DEFAULT_DATASET_PATH",
    "audit_model_independence",
    "build_blind_packet",
    "compute_candidate_stage_metrics",
    "compute_multiturn_metrics",
    "compute_reply_stage_metrics",
    "concentration_delta",
    "evaluate_adoption_gate",
    "load_and_validate_dataset",
    "run_decision_replay",
    "safe_rate",
]
