"""Durable, scope-preserving retries for acquired images and gallery labels."""

from __future__ import annotations

import hashlib
import json
import re
import time
from uuid import uuid4

from ....core.validation import linked
from ..memes import MAX_BYTES
from .dispatch import SourceEvidence, candidate_data, push_candidates, read_image, source_plugin
from .vlm_screener import _clean_title, _filename_title, retag_existing_gallery

MAX_QUEUE_ROWS = 128
PENDING_BLOB_RE = re.compile(r"^\.pending-[a-z0-9_-]{1,64}$", re.IGNORECASE)


class HarvestQueue:
    def _recover_legacy_fallbacks(self):
        """Reclassify old filename-only fallbacks. Missing grants stay unapproved."""
        rows = self.store.all(
            "SELECT * FROM meme_inbox WHERE status='pending' AND ai_tagged=0 AND confidence=0 AND evidence='{}'"
        )
        for row in rows:
            try:
                _, content = self._read_inbox_blob(row)
                self._queue_image(
                    channel="", content=content, source=json.loads(row["source"]), license=json.loads(row["license"]),
                    subscription_id=row["subscription_id"], usage_scope=row["usage_scope"], evidence=SourceEvidence(),
                    error="旧版待补标，等待重新识别", dhash=row["dhash"], filename_hint=row["title"],
                )
            except (OSError, LookupError, ValueError):
                continue
            self._consume_inbox_row(row["item_id"], row["blob_name"], {})

    def _write_pending_blob(self, queue_id: str, content: bytes) -> str:
        self._safe_inbox_dir()
        name = f".pending-{queue_id}"
        if not PENDING_BLOB_RE.fullmatch(name):
            raise ValueError("待处理缓存文件名无效")
        if len(content) > MAX_BYTES:
            raise ValueError("待处理图片超过大小上限")
        self._write_blob_atomic(self.inbox_dir / name, content)
        return name

    def _remove_pending_blob(self, name: str) -> None:
        if name and PENDING_BLOB_RE.fullmatch(name):
            path = self.inbox_dir / name
            if not linked(path):
                path.unlink(missing_ok=True)

    def enqueue_comment_attachments(
        self, items: list[dict], *, bvid: str | None = None, dynamic_id: str | None = None,
        image_bytes_by_url: dict[str, bytes] | None = None,
    ) -> int:
        if not self.get_config()["comment_harvest_enabled"] or not isinstance(items, list) or not items:
            return 0
        payload = {"items": items, "bvid": bvid, "dynamic_id": dynamic_id, "character": self._active_character_card() or None}
        queued, bytes_map = 0, image_bytes_by_url or {}
        for cand in push_candidates(self.source_registry, payload):
            img_url = cand.source_url
            raw = bytes_map.get(img_url) or bytes_map.get(cand.extra.get("raw_attachment_url", ""))
            if raw and (len(raw) > MAX_BYTES or self._is_known_duplicate_or_discarded(hashlib.sha256(raw).hexdigest())):
                continue
            existing = self.store.one(
                "SELECT queue_id, cached_blob FROM meme_harvest_queue WHERE image_url=? AND status='queued' AND channel=?",
                (img_url, cand.source_plugin_id),
            )
            if existing:
                if raw and not existing["cached_blob"]:
                    blob = self._write_pending_blob(existing["queue_id"], raw)
                    self.store.execute(
                        "UPDATE meme_harvest_queue SET cached_blob=?,sha256=? WHERE queue_id=?",
                        (blob, hashlib.sha256(raw).hexdigest(), existing["queue_id"]),
                    )
                continue
            data = candidate_data(cand)
            data["channel"] = cand.source_plugin_id
            evidence = SourceEvidence(
                plugin_id=cand.source_plugin_id, private=cand.private, license_name=cand.license_name, passive=True,
            )
            self._queue_image(content=raw, evidence=evidence, **data)
            queued += 1
        return queued

    def _queue_image(
        self, *, content, channel, source, license, evidence, image_url="", auto_approve=False, context_hint="",
        subscription_id="", queue_id=None, error="", dhash="", **options,
    ):
        if queue_id:
            self._defer(queue_id, error, status="pending_vision", content=content, dhash=dhash)
            return queue_id
        qid, now = "hq_" + uuid4().hex[:16], time.time()
        blob = self._write_pending_blob(qid, content) if content else ""
        status = "pending_vision" if error else "queued"
        options["evidence"] = evidence.model_dump()
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO meme_harvest_queue(queue_id, channel, image_url, cached_blob, source, license, "
                "subscription_id, auto_approve, context_hint, status, attempts, last_error, created_at, updated_at,"
                "options, sha256, dhash) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (qid, channel, image_url, blob, json.dumps(source), json.dumps(license), subscription_id,
                 int(auto_approve), context_hint[:400], status, int(bool(error)), error[:400], now, now,
                 json.dumps(options), hashlib.sha256(content).hexdigest() if content else "", dhash),
            )
            # The passive FIFO must never evict a pending upload or a gallery retag.
            if status == "queued":
                for row in self.store.all(
                    "SELECT queue_id, cached_blob FROM meme_harvest_queue WHERE status='queued' "
                    "OR (status='pending_vision' AND json_extract(options,'$.evidence.passive')=1) "
                    "ORDER BY created_at DESC,rowid DESC LIMIT -1 OFFSET ?", (MAX_QUEUE_ROWS,),
                ):
                    self._remove_pending_blob(row["cached_blob"])
                    self.store.db.execute("DELETE FROM meme_harvest_queue WHERE queue_id=?", (row["queue_id"],))
        return qid

    def retry_summaries(self):
        rows = self.store.all(
            "SELECT queue_id,status,attempts,last_error,updated_at,options FROM meme_harvest_queue ORDER BY updated_at"
        )
        titles = None
        result = []
        for row in rows:
            options = json.loads(row.pop("options"))
            private = (options.get("evidence") or {}).get("private")
            if private:
                if private["character_id"] != self._resolved_character_id():
                    continue
                row["title"] = "原会话素材"
                if row["last_error"]:
                    row["last_error"] = "等待原会话素材重新识别"
            elif row["status"] == "retag":
                if titles is None:
                    titles = {a["asset_id"]: a["title"] for a in self.catalog.list(self._resolved_character_id())}
                row["title"] = titles.get(row["queue_id"], "")
            else:
                row["title"] = _clean_title(options.get("source_title"), fallback="")
                if not row["title"] and options.get("filename_hint"):
                    row["title"] = _filename_title(options["filename_hint"])
            result.append(row)
        return result

    def queue_retag(self, asset_id: str, *, error="", mode="vlm_overwrite", character_id=None):
        now = time.time()
        options = json.dumps({"mode": mode, "character_id": self._resolved_character_id(character_id)})
        self.store.execute(
            "INSERT INTO meme_harvest_queue(queue_id,channel,image_url,source,license,status,attempts,last_error,"
            "created_at,updated_at,options) VALUES(?,'','','{}','{}','retag',?,?,?,?,?) "
            "ON CONFLICT(queue_id) DO UPDATE SET last_error=excluded.last_error,attempts=attempts+excluded.attempts,"
            "updated_at=excluded.updated_at, options=excluded.options",
            (asset_id, int(bool(error)), error[:400], now, now, options),
        )

    def finish_retag(self, asset_id):
        self.store.execute("DELETE FROM meme_harvest_queue WHERE queue_id=? AND status='retag'", (asset_id,))

    def _defer(self, queue_id, error, *, status=None, content=None, dhash=""):
        existing = self.store.one("SELECT cached_blob FROM meme_harvest_queue WHERE queue_id=?", (queue_id,))
        if not existing:
            return
        blob = self._write_pending_blob(queue_id, content) if content and not existing["cached_blob"] else None
        self.store.execute(
            "UPDATE meme_harvest_queue SET attempts=attempts+1,last_error=?,updated_at=?,status=COALESCE(?, status),"
            "cached_blob=COALESCE(?,cached_blob),sha256=COALESCE(?,sha256),dhash=COALESCE(?,dhash) WHERE queue_id=?",
            (str(error)[:400], time.time(), status, blob, hashlib.sha256(content).hexdigest() if content else None,
             dhash or None, queue_id),
        )

    async def _retry(self, row):
        options = json.loads(row["options"])
        qid = row["queue_id"]
        if row["status"] == "retag":
            result = await retag_existing_gallery(self, asset_ids=[qid], only_missing=False, retry=False, **options)
            if result["failed"]:
                raise ValueError(result["errors"][0]["error"])
            return "retagged" if result["updated"] else "filtered"
        authorized = bool(options) and bool(row["auto_approve"])
        if not options:
            # Before this migration only passive comment hooks enqueued unfetched URLs.
            legacy = SourceEvidence()
            if row["status"] == "queued":
                plugin = source_plugin(self.source_registry, "comment_attachments")
                legacy = SourceEvidence(plugin_id=plugin.meta.id, passive=True)
            options = {"usage_scope": "interaction_only", "evidence": legacy.model_dump()}
        evidence = SourceEvidence.model_validate(options["evidence"])
        if row["subscription_id"]:
            sub = self.store.one(
                "SELECT auth_revision FROM meme_subscriptions WHERE source_id=?", (row["subscription_id"],)
            )
            if sub and sub["auth_revision"] != evidence.auth_revision:
                # Re-enabling a subscription cannot renew an earlier automatic permission.
                evidence = evidence.model_copy(update={"auth_revision": sub["auth_revision"]})
                authorized = False
        options["evidence"] = evidence
        self._verify_source(evidence, row["subscription_id"])
        blob = row["cached_blob"]
        if blob:
            path = self.inbox_dir / blob
            self._safe_inbox_dir()
            if not PENDING_BLOB_RE.fullmatch(blob) or linked(path) or not path.is_file() or path.stat().st_size > MAX_BYTES:
                raise ValueError("重试原文件不可用")
            content = path.read_bytes()
            if row["sha256"] and hashlib.sha256(content).hexdigest() != row["sha256"]:
                raise ValueError("重试原文件校验失败")
        else:
            content = await read_image(self, evidence.plugin_id, row["image_url"])
        result = await self.process_candidate_bytes(
            content, channel=row["channel"], source=json.loads(row["source"]), license=json.loads(row["license"]),
            subscription_id=row["subscription_id"], auto_approve=authorized,
            context_hint=row["context_hint"], queue_id=qid, image_url=row["image_url"], **options,
        )
        return result["outcome"]

    async def drain_queue(self, *, limit: int = 20) -> dict:
        async with self._queue_lock:
            rows = self.store.all(
                "SELECT * FROM meme_harvest_queue WHERE status IN ('queued','pending_vision','retag') "
                "ORDER BY updated_at ASC, rowid ASC LIMIT ?", (limit,),
            )
            outcomes = []
            for row in rows:
                if not self._background_allowed():
                    break
                qid = row["queue_id"]
                try:
                    result = await self._retry(row)
                except Exception as err:
                    self._defer(qid, err)
                    continue
                if result == "pending_vision":
                    continue
                self._remove_pending_blob(row["cached_blob"])
                self.store.execute("DELETE FROM meme_harvest_queue WHERE queue_id=?", (qid,))
                outcomes.append(result)
            approved, inbox = outcomes.count("registered"), outcomes.count("inbox")
            retagged = outcomes.count("retagged")
            return {
                "processed": len(rows), "accepted": approved + inbox, "added_inbox": inbox, "auto_approved": approved,
                "retagged": retagged, "discarded": len(outcomes) - approved - inbox - retagged,
                "deferred": len(rows) - len(outcomes),
            }
