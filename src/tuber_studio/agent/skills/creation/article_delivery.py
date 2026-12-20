"""Account-scoped opt-in, single submission, reconciliation and immutable article feedback."""

import hashlib
import json
import time
from uuid import uuid4

from ....core.articles import ArticleReceipt
from ....core.models import content_hash
from ....core.store import dump


class Delivery:
    def can_illustrate(self):
        return self.runtime.operation_images.can_generate()

    def _policy_key(self):
        return "article_policy:" + content_hash(list(self.creation.scope().key()))

    def grant(self):
        return self.store.get(self._policy_key(), "") or ""

    def policy(self):
        return {"auto_publish_enabled": bool(self.grant())}

    def configure(self, policy):
        if policy.auto_publish_enabled and not self.creation.scope().account_id:
            raise ValueError("先连接创作账号")
        self.store.set(
            self._policy_key(), (self.grant() or uuid4().hex) if policy.auto_publish_enabled else ""
        )
        return self.policy()

    def _registry(self):
        return self.creation.registry("article_publisher")

    def blocked(self, body):
        registry = self._registry()
        reason = "未启用专栏投稿渠道"
        for plugin in registry.enabled_plugins():
            result = registry.run_isolated(
                plugin.meta.id,
                plugin.blocked,
                self.creation.scope().account_id,
                body,
                timeout_seconds=None,
                mark_success=False,
            )
            if result.ok and result.result == "":
                return plugin, ""
            reason = result.result if result.ok else "投稿渠道能力核验失败"
        return None, reason

    @staticmethod
    def image_scope(row):
        return {
            "account_id": row["account_id"],
            "character_id": row["character_id"],
            "channel": "article",
            "source_id": row["id"],
        }

    def image(self, key, identity):
        row = self.owned(key)
        self.source(row["source_id"], row["source_version"])
        if not self.can_illustrate():
            raise ValueError("配图授权已关闭")
        try:
            asset = self.runtime.operation_images.read(self.image_scope(row), identity)
        except LookupError:
            raise ValueError("配图不可用") from None
        if (
            asset["character_version"] != row["character_version"]
            or not asset["reference_source"]
            or asset["reference_source"] == "lora_only"
            or hashlib.sha256(asset["content"]).hexdigest() != asset["sha256"]
        ):
            raise ValueError("请用当前角色已授权的参考垫图重新生成")
        return asset["content"]

    def images(self, row, body):
        ids = {body.cover, *(s.image for s in body.sections)} - {""}
        if len(ids) > 12:
            raise ValueError("单篇配图超过工作台上限")
        return {identity: self.image(row["id"], identity) for identity in ids}

    def illustrate(self, key, revision, index):
        row = self.owned(key, revision)
        topic = self.source(row["source_id"], row["source_version"])
        body = self.body(key, revision)
        self.validate(topic, body)
        if (
            not self.can_illustrate()
            or not 0 <= index < len(body.sections)
            or row["state"] not in {"draft", "reviewed", "changes"}
        ):
            raise ValueError("请核对生成权限、文章状态与章节")
        part = body.sections[index]
        job = self.runtime.operation_images.decide(
            self.image_scope(row),
            request_key=f"article:{key}:{revision}:{index}",
            context={"title": body.title, "section": part.heading},
            draft=part.caption or part.text,
            character_version=row["character_version"],
        )
        if job.get("artifact_id"):
            self.image(key, job["artifact_id"])
        return {k: job.get(k) for k in ("status", "job_id", "error", "artifact_id")}

    async def submit(self, key, revision, *, automatic=False, active=None):
        row = self.owned(key, revision)
        if row["state"] != "reviewed" or row["attempt"]:
            raise ValueError("仅可提交已通过审核且从未提交的版本")
        body = self.body(key, revision)
        plugin, reason = self.blocked(body)
        if reason or not plugin:
            raise ValueError(reason or "投稿渠道不可用")
        token = uuid4().hex
        registry = self._registry()

        def guard():
            fresh = self.owned(key, revision)
            if (
                not registry.is_enabled(plugin.meta.id)
                or fresh["attempt"] not in (None, token)
                or fresh["state"] not in ("reviewed", "submitting")
            ):
                raise ValueError("提交状态已变化")
            if automatic and (
                not row["grant_id"] or self.grant() != row["grant_id"] or not active or not active()
            ):
                raise ValueError("自动授权或排班已变化")
            self.validate(self.source(row["source_id"], row["source_version"]), body)
            return self.images(row, body)

        images = guard()
        if not self.store.execute(
            "UPDATE articles SET state='submitting',publisher=?,attempt=?,updated_at=? "
            "WHERE id=? AND revision=? AND state='reviewed' AND attempt IS NULL",
            (plugin.meta.id, token, time.time(), key, revision),
        ).rowcount:
            raise ValueError("此版本已处理")
        try:
            result = await registry.arun_isolated(
                plugin.meta.id,
                plugin.submit,
                row["account_id"],
                token,
                body,
                images,
                guard,
                timeout_seconds=120,
            )
            if result.ok:
                await self._record(row | {"attempt": token, "publisher": plugin.meta.id}, result.result)
        finally:
            self.store.execute(
                "UPDATE articles SET state='unknown',reason='结果不明，仅可核对原提交',updated_at=? "
                "WHERE id=? AND attempt=? AND state='submitting'",
                (time.time(), key, token),
            )
        return self.detail(key)

    async def reconcile(self, key):
        row = self.owned(key)
        if not row["attempt"] or row["state"] in {"submitting", "rejected"}:
            raise ValueError("当前没有可核对的提交")
        registry = self._registry()
        plugin = next((p for p in registry.enabled_plugins() if p.meta.id == row["publisher"]), None)
        if plugin is None:
            raise ValueError("原渠道不可用")
        result = await registry.arun_isolated(
            plugin.meta.id,
            plugin.reconcile,
            row["account_id"],
            row["attempt"],
            row["platform_id"] or "",
            row["cursor"] or "",
        )
        if not result.ok:
            raise ValueError("原渠道核对失败，保留原回执")
        await self._record(row, result.result)
        return self.detail(key)

    async def _record(self, row, raw):
        receipt = ArticleReceipt.model_validate(raw)
        key = row["id"]
        if (
            receipt.account_id != row["account_id"]
            or (row["platform_id"] and receipt.article_id != row["platform_id"])
            or (receipt.state not in {"unknown", "rejected"} and not receipt.article_id)
            or (row["state"] == "visible" and receipt.state != "visible")
            or (row["state"] == "reviewing" and receipt.state in {"unknown", "submitted"})
        ):
            raise ValueError("回执不匹配，保留原状态")
        if any(
            e.article_id != receipt.article_id
            or e.author_id != row["account_id"]
            or (e.kind == "reply" and not e.parent_id)
            for e in receipt.events
        ):
            raise ValueError("反馈来源不匹配")
        with self.store._lock, self.store.db as db:
            updated = time.time()
            if not db.execute(
                "UPDATE articles SET state=?,platform_id=?,reason=?,metrics=?,cursor=?,updated_at=? "
                "WHERE id=? AND attempt=? AND (state='submitting' OR updated_at=?)",
                (
                    receipt.state,
                    receipt.article_id,
                    receipt.reason,
                    dump(receipt.metrics) if receipt.metrics else row["metrics"],
                    receipt.cursor or row["cursor"],
                    updated,
                    key,
                    row["attempt"],
                    row["updated_at"],
                ),
            ).rowcount:
                raise ValueError("已有更新的核对结果")
            if row["state"] != receipt.state:
                db.execute(
                    "INSERT OR IGNORE INTO article_events(article_id,event_id,root_id,occurred_at,payload) "
                    "VALUES(?,?,?,?,?)",
                    (
                        key,
                        "state:" + receipt.state,
                        "",
                        updated,
                        dump({"kind": "status", "state": receipt.state}),
                    ),
                )
            for event in receipt.events:
                db.execute(
                    "INSERT OR IGNORE INTO article_events(article_id,event_id,root_id,occurred_at,payload) "
                    "VALUES(?,?,?,?,?)",
                    (
                        key,
                        "interaction:" + event.event_id,
                        event.root_id,
                        event.occurred_at,
                        event.model_dump_json(),
                    ),
                )
        await self.flush_events(key)

    async def restore_events(self):
        for row in self.store.all(
            "SELECT DISTINCT a.id FROM articles a JOIN article_events e ON a.id=e.article_id "
            "WHERE e.notified=0 AND a.account_id=? AND a.character_id=? AND a.character_version=?",
            self.creation.scope().key(),
        ):
            await self.flush_events(row["id"])

    async def flush_events(self, key):
        heartbeat = getattr(self.runtime, "heartbeat", None)
        if not heartbeat:
            return
        for event in self.store.all(
            "SELECT * FROM article_events WHERE article_id=? AND notified=0 ORDER BY occurred_at", (key,)
        ):
            row = self.owned(key)
            payload = json.loads(event["payload"])
            await heartbeat.emit_activity_pulse(
                {
                    "account_id": row["account_id"],
                    "kind": "article_" + payload["kind"],
                    "title": "专栏状态更新" if payload["kind"] == "status" else "专栏有新互动",
                    "summary": payload.get("state", "打开原文查看"),
                    "article_id": key,
                    "root_id": event["root_id"],
                    "source_key": content_hash([key, event["event_id"]]),
                }
            )
            self.store.execute(
                "UPDATE article_events SET notified=1 WHERE article_id=? AND event_id=?",
                (key, event["event_id"]),
            )
