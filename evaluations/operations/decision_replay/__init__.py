"""Lightweight decision model independent replay & blind evaluation harness."""

from .backends import (
    FrozenProposalBackend,
    GatewayDecisionBackend,
    PipelineFixtureBackend,
    build_operation_config,
)
from .dataset import DEFAULT_DATASET_PATH, load_and_validate_dataset
from .metrics import (
    build_blind_packet,
    compute_candidate_stage_metrics,
    compute_multiturn_metrics,
    compute_reply_stage_metrics,
    concentration_delta,
    diff_replay_reports,
    evaluate_adoption_gate,
    missing_arm_metrics,
    safe_rate,
)
from .models import ARM_NAMES, PRIMARY_ARM_NAMES, ArmSpec, audit_model_independence
from .runner import run_decision_replay

__all__ = [
    "ARM_NAMES",
    "PRIMARY_ARM_NAMES",
    "ArmSpec",
    "DEFAULT_DATASET_PATH",
    "FrozenProposalBackend",
    "GatewayDecisionBackend",
    "PipelineFixtureBackend",
    "audit_model_independence",
    "build_blind_packet",
    "build_operation_config",
    "compute_candidate_stage_metrics",
    "compute_multiturn_metrics",
    "compute_reply_stage_metrics",
    "concentration_delta",
    "diff_replay_reports",
    "evaluate_adoption_gate",
    "load_and_validate_dataset",
    "missing_arm_metrics",
    "run_decision_replay",
    "safe_rate",
]
