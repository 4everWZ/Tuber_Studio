"""Clean compatibility re-exports of objective temporal & volatile tail helpers."""

from __future__ import annotations

from .temporal import (
    MEDIA_ANTI_HALLUCINATION_CUE,
    VOLATILE_RULE_ANCHOR,
    build_activity_recency_hint,
    build_volatile_tail,
    format_relative_elapsed,
    format_volatile_clock,
)

__all__ = [
    "MEDIA_ANTI_HALLUCINATION_CUE",
    "VOLATILE_RULE_ANCHOR",
    "build_activity_recency_hint",
    "build_volatile_tail",
    "format_relative_elapsed",
    "format_volatile_clock",
]
