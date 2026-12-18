"""Review completed illustration jobs without exposing prompts, configuration or private messages."""

from __future__ import annotations

from typing import Any

from ....core.image_plugins import IMAGE_REVIEW_CRITERIA, ImageTrialReview
from ....core.models import content_hash
from ....core.observations import ObservationContext, OwnerExperience

_SCOPE = """
    j.trial_input IS NOT NULL AND j.finished_at <= ?
    AND json_extract(j.scope, '$.character_id') = ?
    AND json_extract(j.scope, '$.account_id') = ?
    AND json_extract(j.scope, '$.channel') IN ('dynamic','daily_digest','comment','video_asset')
"""
_COMPLETED = f"""
    FROM operation_image_jobs j
    JOIN operation_image_artifacts a
      ON j.job_id=a.job_id AND j.artifact_id=a.artifact_id AND j.scope=a.scope
    JOIN operation_image_gateway_receipts g ON j.job_id=g.job_id
    WHERE {_SCOPE} AND j.status='ready' AND j.remote_id<>'' AND length(a.content)>0
"""


def _scope(ctx: ObservationContext) -> tuple[float, str, str]:
    return ctx.now_ts, ctx.character_id, ctx.account_id


def _different_version(after, before) -> bool:
    if not after["model"] or not before["model"]:
        return False
    if after["model"] != before["model"]:
        return True
    return bool(after["revision"] and before["revision"] and after["revision"] != before["revision"])


def _prior(after, earlier):
    for before in earlier:
        if (after["trial_input"] == before["trial_input"] and _different_version(after, before)
                and after["remote_id"] != before["remote_id"]
                and after["sha256"] != before["sha256"]):
            return before["artifact_id"]
    return None


class ImageTrials:
    """Durable input binding and optional operator verdicts for illustration artifacts."""

    def __init__(self, store: Any):
        self.store = store
        store.db.executescript("""
            CREATE TABLE IF NOT EXISTS operation_image_trial_reviews(
                artifact_id TEXT PRIMARY KEY REFERENCES operation_image_artifacts(artifact_id) ON DELETE CASCADE,
                sha256 TEXT NOT NULL, criterion TEXT NOT NULL,
                matches INTEGER NOT NULL CHECK(matches IN (0,1)), observed_at REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS operation_image_trial_time
            ON operation_image_jobs(status, finished_at DESC) WHERE trial_input IS NOT NULL;
        """)

    def begin(self, job_id: str, payload: dict) -> None:
        # Hash the actual submitted request including reference, size and adapters.
        # A reused brief, prompt alone, or old job lacking the binding cannot form a pair.
        self.store.execute(
            "UPDATE operation_image_jobs SET status='submitting',trial_input=?,finished_at=NULL WHERE job_id=?",
            (content_hash(payload), job_id),
        )

    def items(self, ctx: ObservationContext) -> list[dict]:
        rows = self.store.all(f"""
            WITH completed AS (
                SELECT a.artifact_id, a.model, a.revision, a.sha256,
                       j.trial_input, j.finished_at, j.remote_id, j.rowid AS sequence
                {_COMPLETED}
                ORDER BY j.finished_at DESC, j.rowid DESC LIMIT 24
            )
            SELECT c.*, r.criterion, r.matches, r.observed_at
            FROM completed c LEFT JOIN operation_image_trial_reviews r
              ON r.artifact_id=c.artifact_id AND r.sha256=c.sha256 AND r.observed_at<=?
            ORDER BY c.finished_at DESC, c.sequence DESC
        """, (*_scope(ctx), ctx.now_ts))
        items = []
        for i, row in enumerate(rows):
            review = None
            if row["criterion"] in IMAGE_REVIEW_CRITERIA:
                review = {
                    "criterion": row["criterion"], "matches": bool(row["matches"]), "observed_at": row["observed_at"],
                }
            items.append({
                "artifact_id": row["artifact_id"],
                "created_at": row["finished_at"],
                "prior_artifact_id": _prior(row, rows[i + 1:]),
                "review": review,
            })
        return items

    def preview(self, ctx: ObservationContext, artifact_id: str) -> bytes | None:
        row = self.store.one(
            f"SELECT a.content {_COMPLETED} AND a.artifact_id=?", (*_scope(ctx), artifact_id),
        )
        return row["content"] if row else None

    def review(self, ctx: ObservationContext, artifact_id: str, review: ImageTrialReview) -> bool:
        row = self.store.one(
            f"SELECT a.sha256 {_COMPLETED} AND a.artifact_id=?", (*_scope(ctx), artifact_id),
        )
        if not row:
            return False
        if review.matches is None:
            self.store.execute("DELETE FROM operation_image_trial_reviews WHERE artifact_id=?", (artifact_id,))
        else:
            self.store.execute(
                "INSERT INTO operation_image_trial_reviews(artifact_id,sha256,criterion,matches,observed_at) "
                "VALUES (?,?,?,?,?) ON CONFLICT(artifact_id) DO UPDATE SET "
                "sha256=excluded.sha256,criterion=excluded.criterion,matches=excluded.matches,observed_at=excluded.observed_at "
                "WHERE sha256!=excluded.sha256 OR criterion!=excluded.criterion OR matches!=excluded.matches",
                (artifact_id, row["sha256"], review.criterion, int(review.matches), ctx.now_ts),
            )
        return True

    def owner_experiences(self, ctx: ObservationContext) -> list[OwnerExperience]:
        items = self.items(ctx)
        by_id = {item["artifact_id"]: item for item in items}
        facts = []
        # Keep the latest sample of each type. Routine renders should not displace a reviewed comparison.
        seen = set()
        paired = set()
        for index, item in enumerate(items):
            review = item["review"]
            if item["artifact_id"] in paired or (not review and index):
                continue
            prior = by_id.get(item["prior_artifact_id"])
            previous = prior and prior["review"]
            at = item["created_at"]
            kind = "trial"
            if review:
                target = IMAGE_REVIEW_CRITERIA[review["criterion"]]
                at = review["observed_at"]
                result = "符合要求" if review["matches"] else "没画对"
                if previous and previous["criterion"] == review["criterion"]:
                    kind = "comparison"
                    paired.add(prior["artifact_id"])
                    at = max(at, previous["observed_at"])
                    before = "符合要求" if previous["matches"] else "没画对"
                    fact = f"同一要求用两个绘图版本各完成了一张。号主核对了{target}，前一张{before}，后一张{result}。"
                else:
                    fact = f"这次配图完成了，号主核对过{target}，{result}。"
            elif prior:
                fact = "同一要求用两个绘图版本都画出了图，画面细节还没有核对。"
            else:
                fact = "这次配图拿到了成图，画面细节还没有核对。"
            key = (kind, review["criterion"] if review else None)
            if key not in seen:
                facts.append(OwnerExperience(
                    source_id=f"image:{item['artifact_id']}", occurred_at=at, kind=kind, fact=fact,
                ))
                seen.add(key)

        failed = self.store.one(f"""
            SELECT j.job_id, j.finished_at, g.state FROM operation_image_jobs j
            LEFT JOIN operation_image_gateway_receipts g ON g.job_id=j.job_id
            WHERE {_SCOPE} AND j.status='failed' ORDER BY j.finished_at DESC LIMIT 1
        """, _scope(ctx))
        if failed:
            fact = ("绘图服务回报这次任务失败了。" if failed["state"] == "failed"
                    else "这次尝试配图没拿到可核验的成图。")
            facts.append(OwnerExperience(
                source_id=f"image_job:{failed['job_id']}", occurred_at=failed["finished_at"], kind="trial", fact=fact,
            ))
        return facts
