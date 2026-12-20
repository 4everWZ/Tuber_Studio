"""Shared handling of recurring, inconclusive platform receipt observations."""

import time

from ...core.errors import SendLimitReached


class ReconciliationPending(SendLimitReached):
    def __init__(self, *, queued_at=None):
        now = time.time()
        age = now - queued_at if queued_at is not None else 0
        super().__init__("平台提交结果待核对", now + min(6 * 3600, max(60, age)))


def same_unresolved_check(row, result):
    """Coalesce only adjacent identical misses within the same submission episode."""
    if result["status"] not in {"not_found", "unsupported", "ambiguous", "check_failed"} or result.get("receipt"):
        return False
    revisions = row["revisions"]
    if not revisions or revisions[-1]["phase"] != "reconciliation" or revisions[-1]["episode"] != row["episode"]:
        return False

    def evidence(check):
        return {k: v for k, v in check.items() if k not in {"checked_at", "observations"}}

    previous = row["feedback"].get("last_check")
    return isinstance(previous, dict) and evidence(previous) == evidence(result)
