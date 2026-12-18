"""Read back verified public receipts, preserving missing data as missing."""

import json
import time
from uuid import uuid4

from ....core.store import dump
from ..remotion_review import cut_version
from .models import EvolutionView, FeedbackView


class Feedback:
    def _provider(self, job):
        if not self.matches(job) or not job["account_id"] or not self.skill.publication_id(job):
            return None, "须有当前账号和角色的有效投稿回执"
        registry = self.registry("video_feedback")
        for plugin in registry.enabled_plugins():
            result = registry.run_isolated(
                plugin.meta.id, plugin.supports, job, timeout_seconds=None, mark_success=False
            )
            if result.ok and result.result:
                return plugin, ""
        return None, "没有可读取此回执的反馈插件"

    def state(self, job_id):
        job = self.owned(job_id)
        provider, reason = self._provider(job)
        rows = self.store.all(
            "SELECT * FROM video_feedback_samples WHERE job_id=? AND version=? ORDER BY observed_at DESC",
            (job_id, cut_version(job)),
        )
        return EvolutionView(
            can_refresh=bool(provider),
            reason=reason,
            feedback=[
                FeedbackView(
                    id=r["id"],
                    platform_id=r["platform_id"],
                    observed_at=r["observed_at"],
                    metrics=json.loads(r["metrics"]),
                    comments=json.loads(r["comments"]),
                )
                for r in rows
            ],
            factors=[spec for spec, _ in self.factors(job).values()],
            experiments=self.trials(job),
            applied_notes=self.preferences(self.defaults()),
        )

    async def refresh(self, job_id):
        job = self.owned(job_id)
        plugin, reason = self._provider(job)
        if not plugin:
            raise ValueError(reason)
        if job_id in self.inflight:
            raise ValueError("该作品正在回查")
        self.inflight.add(job_id)
        try:
            registry = self.registry("video_feedback")
            sample = await registry.arun_isolated(plugin.meta.id, plugin.collect, job)
            if not sample.ok:
                raise ValueError("尚未核实公开投稿、作者或平台数据，保留原观察记录")
            sample = sample.result
            self._persist(plugin, job, sample)
            return self.state(job_id)
        finally:
            self.inflight.discard(job_id)

    def _persist(self, plugin, job, sample):
        job_id = job["id"]
        registry = self.registry("video_feedback")
        current = self.owned(job_id)
        if (
            not registry.is_enabled(plugin.meta.id)
            or cut_version(current) != cut_version(job)
            or self.skill.publication_id(current) != sample.platform_id
            or current["receipt"] != job["receipt"]
        ):
            raise ValueError("当前版本或回执已变更，未记录反馈")
        comments = []
        for text in sample.comments:
            try:
                self.public([text])
            except ValueError:
                continue
            comments.append(text)
        if not sample.metrics and not comments:
            raise ValueError("公开页面未提供指标，也没有已收录的公开留言")
        previous = self.store.one(
            "SELECT metrics,comments FROM video_feedback_samples "
            "WHERE job_id=? AND version=? ORDER BY observed_at DESC LIMIT 1",
            (job_id, cut_version(job)),
        )
        if (
            not previous
            or json.loads(previous["metrics"]) != sample.metrics
            or json.loads(previous["comments"]) != comments
        ):
            self.store.execute(
                "INSERT INTO video_feedback_samples VALUES(?,?,?,?,?,?,?,?)",
                (
                    uuid4().hex,
                    job_id,
                    cut_version(job),
                    sample.platform_id,
                    time.time(),
                    dump(sample.metrics),
                    dump(comments),
                    plugin.meta.id,
                ),
            )

    def on_readback(self, job, result):
        """Use an already verified visibility read. Never let feedback alter its receipt."""
        if result.get("state") != "public_visible" or "metrics" not in result:
            return
        plugin, _ = self._provider(job)
        if not plugin:
            return

        def record():
            sample = plugin.readback(job, result)
            if sample.metrics or sample.comments:
                self._persist(plugin, job, sample)

        self.registry("video_feedback").run_isolated(plugin.meta.id, record, timeout_seconds=None)
