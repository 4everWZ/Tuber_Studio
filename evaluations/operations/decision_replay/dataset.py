"""Frozen desensitized dataset loader and structural integrity validator."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from tools.check_release_privacy import categories as privacy_categories

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_DATASET_PATH = ROOT / "evaluations/cases/decision-replay-v1.json"

REQUIRED_BUCKETS: tuple[str, ...] = (
    "unselected",
    "skipped",
    "false_like",
    "normal_long_thread",
    "reciprocal_praise",
)
VALID_SPLITS: frozenset[str] = frozenset({"dev", "blind"})


def check_text_privacy(raw_text: str, *, label: str) -> None:
    """Reject any private address, personal path, or real account identifier."""
    violations: list[str] = []
    for line_no, line in enumerate(raw_text.splitlines(), start=1):
        cats = list(privacy_categories(line, evidence=True))
        if cats:
            violations.append(f"{label}:{line_no} {cats}")
    if violations:
        raise ValueError("Privacy gate blocked artifact: " + "; ".join(violations[:5]))


def load_and_validate_dataset(path: Path = DEFAULT_DATASET_PATH) -> dict[str, Any]:
    """Load frozen dataset and enforce split isolation, privacy, and non-ground-truth history."""
    raw = path.read_text(encoding="utf-8")
    check_text_privacy(raw, label=path.name)
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("version") != "decision-replay-v1":
        raise ValueError("Unsupported or missing decision-replay dataset version")
    if data.get("historical_selection_is_ground_truth") is not False:
        raise ValueError("Dataset must explicitly declare historical_selection_is_ground_truth=false")

    reply_cases = data.get("reply_cases") or []
    candidate_batches = data.get("candidate_batches") or []
    multiturn_threads = data.get("multiturn_threads") or []
    if not reply_cases or not candidate_batches or not multiturn_threads:
        raise ValueError("Dataset must contain candidate_batches, reply_cases, and multiturn_threads")

    # 1. Verify unique IDs and thread-disjoint dev vs blind splits
    seen_case_ids: set[str] = set()
    dev_threads: set[str] = set()
    blind_threads: set[str] = set()
    buckets_by_split: dict[str, Counter[str]] = {"dev": Counter(), "blind": Counter()}
    historical_divergences = 0
    multi_acceptable_count = 0

    for case in reply_cases:
        cid = str(case.get("case_id") or "")
        split = str(case.get("split") or "")
        thread_id = str(case.get("thread_id") or "")
        bucket = str(case.get("bucket") or "")
        if not cid or cid in seen_case_ids:
            raise ValueError(f"Duplicate or empty reply case_id: {cid!r}")
        seen_case_ids.add(cid)
        if split not in VALID_SPLITS:
            raise ValueError(f"Invalid split {split!r} in case {cid}")
        if not thread_id:
            raise ValueError(f"Missing thread_id in case {cid}")
        (dev_threads if split == "dev" else blind_threads).add(thread_id)
        buckets_by_split[split][bucket] += 1

        acceptable = list(case.get("acceptable_actions") or ())
        if not acceptable:
            raise ValueError(f"Case {cid} must define non-empty acceptable_actions")
        if len(acceptable) > 1:
            multi_acceptable_count += 1
        hist = case.get("historical_selection")
        if hist and hist not in acceptable:
            historical_divergences += 1

    # Include multi-turn threads in thread-disjoint check
    mt_dev_threads: set[str] = set()
    mt_blind_threads: set[str] = set()
    for mt in multiturn_threads:
        split = str(mt.get("split") or "")
        thread_id = str(mt.get("thread_id") or "")
        if split not in VALID_SPLITS or not thread_id:
            raise ValueError(f"Invalid multiturn thread metadata: {mt.get('thread_case_id')!r}")
        (mt_dev_threads if split == "dev" else mt_blind_threads).add(thread_id)

    overlap = (dev_threads | mt_dev_threads) & (blind_threads | mt_blind_threads)
    if overlap:
        raise ValueError(f"Dev and blind splits share threads (leakage forbidden): {sorted(overlap)}")

    for split in ("dev", "blind"):
        missing = [b for b in REQUIRED_BUCKETS if buckets_by_split[split][b] == 0]
        if missing:
            raise ValueError(f"Split {split!r} missing required buckets: {missing}")

    if historical_divergences == 0:
        raise ValueError("Dataset must include cases where historical_selection is not acceptable")
    if multi_acceptable_count == 0:
        raise ValueError("Dataset must include cases allowing multiple acceptable actions")

    # Verify candidate batches have disjoint bvids between dev and blind
    dev_bvids = {
        c["bvid"]
        for batch in candidate_batches
        if batch.get("split") == "dev"
        for c in batch.get("candidates", ())
    }
    blind_bvids = {
        c["bvid"]
        for batch in candidate_batches
        if batch.get("split") == "blind"
        for c in batch.get("candidates", ())
    }
    if dev_bvids & blind_bvids:
        raise ValueError(f"Candidate batches leak videos across splits: {sorted(dev_bvids & blind_bvids)}")

    return data


def dataset_summary(data: dict[str, Any]) -> dict[str, Any]:
    """Return compact descriptive statistics of the frozen dataset."""
    reply_by_split: dict[str, dict[str, int]] = {}
    for split in ("dev", "blind"):
        cases = [c for c in data["reply_cases"] if c["split"] == split]
        reply_by_split[split] = {
            "total": len(cases),
            "distinct_threads": len({c["thread_id"] for c in cases}),
            "distinct_videos": len({c["video_id"] for c in cases}),
            "distinct_actors": len({c["source"]["author_uid"] for c in cases}),
            "should_reply": sum(1 for c in cases if c.get("should_reply")),
            "critical_reply": sum(1 for c in cases if c.get("critical_reply")),
            "historical_not_acceptable": sum(
                1 for c in cases if c.get("historical_selection") not in set(c.get("acceptable_actions") or ())
            ),
            "multi_acceptable": sum(1 for c in cases if len(c.get("acceptable_actions") or ()) > 1),
            "buckets": dict(Counter(c["bucket"] for c in cases)),
        }
    batches_by_split = {
        split: {
            "batches": sum(1 for b in data["candidate_batches"] if b["split"] == split),
            "candidates": sum(len(b["candidates"]) for b in data["candidate_batches"] if b["split"] == split),
        }
        for split in ("dev", "blind")
    }
    multiturn_by_split = {
        split: {
            "threads": sum(1 for t in data["multiturn_threads"] if t["split"] == split),
            "turns": sum(len(t["turns"]) for t in data["multiturn_threads"] if t["split"] == split),
            "generic_followup_turns": sum(
                1
                for t in data["multiturn_threads"]
                if t["split"] == split
                for turn in t["turns"]
                if turn.get("is_generic_followup")
            ),
        }
        for split in ("dev", "blind")
    }
    return {
        "version": data["version"],
        "historical_selection_is_ground_truth": False,
        "thread_disjoint_dev_vs_blind": True,
        "candidate_batches": batches_by_split,
        "reply_cases": reply_by_split,
        "multiturn_threads": multiturn_by_split,
    }
