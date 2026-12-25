"""SQLite schema migrations, dynamic decision/post state, and quota checks."""

import hashlib
import json
import re
import time

from pydantic import Field

from ....core.config import operation_profile
from ....core.models import StrictModel, content_hash
from ....persona.memory import recall as recall_memory
from ...kernel.feedback import FeedbackPublication, continuation_view, generation_view
from ..attachments import decision, image_choice, row_ref, uploads
from ..attachments.usage import record_dynamic_image
from .comment_card import comment_card
from .editorial import classify_wait_kind, extract_editorial_intent
from .materials import dynamic_model_material, ensure_reflections, recorded_source_links
from .normalization import _content_hash as _content_hash
from .rhythm import assert_quota, rhythm

MAX_SAFE_INTEGER = (1 << 53) - 1  # Exact integer range shared with browser JSON.


class DynamicsPolicy(StrictModel):
    enabled: bool = False
    auto_publish: bool = True
    quiet_window_enabled: bool = False
    evaluate_interval_seconds: int = Field(default=1800, ge=1, le=MAX_SAFE_INTEGER)
    min_post_interval_seconds: int = Field(default=21600, ge=0, le=MAX_SAFE_INTEGER)
    max_posts_per_day: int = Field(default=2, ge=0, le=MAX_SAFE_INTEGER)
    memory_summary_max_tokens: int = Field(default=2048, ge=1, le=MAX_SAFE_INTEGER)


DEFAULT_POLICY = DynamicsPolicy().model_dump()

# Older rows retain their diagnostics in storage. The workbench presents their
# current draft or publication state.
_RETIRED_CAPTION_DIAGNOSTICS = {
    "动态事实核对未完成，保留待审",
    "正文中的动作、次数或结果缺少来源支持，保留待审",
}


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)

def _has_legacy_chat_lineage(row):
    def items(field):
        value = row.get(field) or []
        return json.loads(value) if isinstance(value, str) else value

    def private(source):
        if isinstance(source, str):
            return source.startswith("daily-chat:")
        return (source.get("type") == "daily_chat" or str(source.get("id", "")).startswith("daily-chat:")
                or any(private(item) for item in source.get("memory_dependencies", [])))

    return any(private(source) for field in ("source_ids", "sources", "context_sources") for source in items(field))

def _delivery_key(payload):
    text = payload["text"]
    card_pics = payload.get("comment_card_page_sha256") or (
        [payload["comment_card_sha256"]] if payload.get("comment_card_sha256") else []
    )
    extra_pic = [payload["asset_sha256"]] if payload.get("asset_sha256") else []
    pictures = [*card_pics, *extra_pic]
    mentions = [(_content_hash(text[:item["start"]]), item["uid"]) for item in payload.get("mentions", [])]
    return content_hash([_content_hash(text), re.findall(r"https?://[^\s]+", text),
                         [item for item in pictures if item], mentions])


class DynamicsRepositoryMixin:
    def _init_storage(self, store):
        for sql in (
            "CREATE TABLE IF NOT EXISTS dynamic_memory_public(memory_id INTEGER PRIMARY KEY,"
            " fingerprint TEXT NOT NULL,marked_at REAL NOT NULL)",
            "CREATE TABLE IF NOT EXISTS dynamic_decisions(id INTEGER PRIMARY KEY,"
            " character_id TEXT,character_version INTEGER,model TEXT,manual INTEGER,action TEXT,"
            " reason TEXT,content TEXT,source_ids TEXT,sources TEXT,next_evaluation_at REAL,"
            " created_at REAL,post_id INTEGER,status TEXT,error TEXT)",
            "CREATE TABLE IF NOT EXISTS dynamic_posts(id INTEGER PRIMARY KEY,decision_id INTEGER,"
            " character_id TEXT,character_version INTEGER,model TEXT,content TEXT,reason TEXT,"
            " source_ids TEXT,sources TEXT,status TEXT,receipt TEXT,error TEXT,created_at REAL,"
            " updated_at REAL,published_at REAL,attempted_at REAL,content_hash TEXT,manual INTEGER)",
            "CREATE INDEX IF NOT EXISTS dynamic_posts_attempt ON dynamic_posts(attempted_at)",
            "CREATE TABLE IF NOT EXISTS dynamic_edits(request_id TEXT PRIMARY KEY, post_id INTEGER NOT NULL,"
            " account_id TEXT NOT NULL, character_id TEXT NOT NULL, platform_id TEXT NOT NULL,"
            " original TEXT NOT NULL, caption TEXT NOT NULL, outgoing TEXT NOT NULL, status TEXT NOT NULL,"
            " error TEXT)",
            "CREATE UNIQUE INDEX IF NOT EXISTS dynamic_edits_inflight ON dynamic_edits(post_id)"
            " WHERE status IN ('submitting','pending_verification')",
            "CREATE INDEX IF NOT EXISTS dynamic_edits_applied ON dynamic_edits(post_id) WHERE status='applied'",
        ):
            store.execute(sql)
        if "image_ref" not in {r[1] for r in store.db.execute("PRAGMA table_info(dynamic_posts)")}:
            store.execute("ALTER TABLE dynamic_posts ADD COLUMN image_ref TEXT")
        if "evaluation_account_id" not in {r[1] for r in store.db.execute("PRAGMA table_info(dynamic_decisions)")}:
            store.execute("ALTER TABLE dynamic_decisions ADD COLUMN evaluation_account_id TEXT")
        if "meme_id" not in {row[1] for row in store.db.execute("PRAGMA table_info(dynamic_posts)")}:
            store.execute("ALTER TABLE dynamic_posts ADD COLUMN meme_id TEXT")
        if "account_id" not in {row[1] for row in store.db.execute("PRAGMA table_info(dynamic_posts)")}:
            store.execute("ALTER TABLE dynamic_posts ADD COLUMN account_id TEXT NOT NULL DEFAULT ''")
        if "generation_identity" not in {
            row[1] for row in store.db.execute("PRAGMA table_info(dynamic_posts)")
        }:
            store.execute("ALTER TABLE dynamic_posts ADD COLUMN generation_identity TEXT")
        if "comment_card_snapshot" not in {row[1] for row in store.db.execute("PRAGMA table_info(dynamic_posts)")}:
            store.execute("ALTER TABLE dynamic_posts ADD COLUMN comment_card_snapshot TEXT")
        if "context_sources" not in {row[1] for row in store.db.execute("PRAGMA table_info(dynamic_posts)")}:
            store.execute("ALTER TABLE dynamic_posts ADD COLUMN context_sources TEXT")
        if "send_payload" not in {row[1] for row in store.db.execute("PRAGMA table_info(dynamic_posts)")}:
            store.execute("ALTER TABLE dynamic_posts ADD COLUMN send_payload TEXT")
        columns = {row[1] for row in store.db.execute("PRAGMA table_info(dynamic_posts)")}
        for name, definition in (("presentation", "TEXT"), ("delivery_key", "TEXT"), ("duplicate_of", "INTEGER"),
                                 ("reconsider_at", "REAL"), ("reconsidered_by", "INTEGER"),
                                 ("owner_reviewed", "INTEGER NOT NULL DEFAULT 0")):
            if name not in columns:
                store.execute(f"ALTER TABLE dynamic_posts ADD COLUMN {name} {definition}")
        store.execute("CREATE INDEX IF NOT EXISTS dynamic_posts_delivery ON dynamic_posts(account_id,delivery_key)")
        if "mentions" not in {row[1] for row in store.db.execute("PRAGMA table_info(dynamic_edits)")}:
            store.execute("ALTER TABLE dynamic_edits ADD COLUMN mentions TEXT")
        if "link_source_ids" not in {row[1] for row in store.db.execute("PRAGMA table_info(dynamic_edits)")}:
            store.execute("ALTER TABLE dynamic_edits ADD COLUMN link_source_ids TEXT")
        edit_cols = {row[1] for row in store.db.execute("PRAGMA table_info(dynamic_edits)")}
        for name, definition in (("include_comment_card", "INTEGER"), ("pictures", "TEXT"),
                                 ("replacement_image", "TEXT"), ("replacement_upload", "TEXT")):
            if name not in edit_cols:
                store.execute(f"ALTER TABLE dynamic_edits ADD COLUMN {name} {definition}")
        store.execute("CREATE INDEX IF NOT EXISTS dynamic_due ON dynamic_posts"
                      "(account_id,character_id,character_version,reconsider_at) WHERE status='deferred'")
        store.execute("CREATE INDEX IF NOT EXISTS dynamic_role_attempt ON dynamic_posts(character_id,attempted_at)")
        store.execute("CREATE INDEX IF NOT EXISTS dynamic_role_delivery ON dynamic_posts(character_id,published_at)")
        self._restore_waiting(store)
        ensure_reflections(store)
        if "generation_continuation_id" not in {
            row[1] for row in store.db.execute("PRAGMA table_info(dynamic_decisions)")
        }:
            store.execute("ALTER TABLE dynamic_decisions ADD COLUMN generation_continuation_id TEXT")
        if "points" not in {row[1] for row in store.db.execute("PRAGMA table_info(dynamic_decisions)")}:
            store.execute("ALTER TABLE dynamic_decisions ADD COLUMN points TEXT")
        interrupted = store.all("SELECT id,send_payload FROM dynamic_posts WHERE status='publishing'")
        for post in interrupted:
            saved = json.loads(post["send_payload"] or "null")
            if saved:
                FeedbackPublication(self.runtime, self.store, self.operations).record_unknown(
                    "dynamics", post["id"], saved["token"], saved["binding"], saved["payload"], "动态发送结果待核对",
                )
        store.execute(
            "UPDATE dynamic_posts SET status='publish_uncertain',"
            "error='写入中重启，请人工核对平台',updated_at=? WHERE status='publishing'",
            (time.time(),),
        )
        if interrupted:
            data = DEFAULT_POLICY | store.get("dynamic_policy", {})
            data["enabled"] = False
            store.set("dynamic_policy", data)
            self._schedule(86400, "存在不确定动态写入，请先人工核对平台再重新开启运营")
        store.execute(
            "UPDATE dynamic_edits SET status='pending_verification',error='请核对原动态的编辑结果'"
            " WHERE status='submitting'"
        )
        for row in store.db.execute(
            "SELECT id,source_ids,sources,context_sources FROM dynamic_posts WHERE attempted_at IS NULL "
            "AND status IN ('pending_review','approved','rejected') AND receipt IS NULL"
        ):
            try:
                private = _has_legacy_chat_lineage(dict(row))
            except (ValueError, TypeError, AttributeError):
                self._status(row["id"], "invalidated", "旧稿来源记录不完整，无法核验公开授权")
                continue
            if private:
                self._status(row["id"], "invalidated", "旧稿使用了未经披露授权的私聊素材，请从公开来源重新起草")


    @staticmethod
    def _restore_waiting(store):
        """Older queues retried a delayed automatic body. Keep only its reconsideration time."""
        if not store.one("SELECT 1 FROM sqlite_master WHERE name='operation_send_details'"):
            return
        with store.db as db:
            db.execute("""
                UPDATE dynamic_posts AS p SET status='deferred',reconsider_at=q.wake_at,
                    error=COALESCE(q.error,'原自主动态等待重新评估')
                FROM operation_send_queue q JOIN operation_send_details d USING(channel,source_id)
                WHERE q.channel='dynamics' AND q.source_id=CAST(p.id AS TEXT)
                AND p.character_id=q.character_id AND p.character_version=q.character_version AND p.account_id=q.account_id
                AND d.approval IS NULL AND d.blocked='wait' AND p.status='pending_review'
                AND p.manual=0 AND p.owner_reviewed=0 AND p.created_at=p.updated_at
                AND p.attempted_at IS NULL AND p.receipt IS NULL AND p.send_payload IS NULL
                AND p.duplicate_of IS NULL AND p.error IS NULL
            """)
            db.execute("DELETE FROM operation_send_queue WHERE channel='dynamics' AND source_id IN "
                       "(SELECT CAST(id AS TEXT) FROM dynamic_posts WHERE status='deferred')")

    def base_policy(self):
        return DEFAULT_POLICY | self.store.get("dynamic_policy", {})

    def policy(self):
        base = self.base_policy()
        ov_root = self.operations.overrides.effective_dict() if hasattr(self.operations, "overrides") else {}
        dyn_ov = ov_root.get("dynamics") if isinstance(ov_root, dict) else None
        if isinstance(dyn_ov, dict) and dyn_ov:
            safe_ov = {k: v for k, v in dyn_ov.items() if k in DEFAULT_POLICY and k != "auto_publish"}
            effective_base = base | safe_ov
        else:
            effective_base = base
        policy = self.operations.effective("dynamics", effective_base) | {
            "base": base,
            "credentials_configured": bool(self.account.credentials_configured),
            **self.store.get(
                "dynamic_schedule",
                {
                    "next_evaluation_at": None,
                    "backoff_until": None,
                    "last_error": None,
                },
            ),
        }
        if policy.get("enabled") and not self._live_busy():
            # A wakeup only enters evaluation. It never dispatches the previous body.
            due = self.store.one(
                "SELECT MIN(reconsider_at) AS due FROM dynamic_posts WHERE status='deferred' AND account_id=? "
                "AND character_id=? AND character_version=?", (self._source_account(), self._character()["id"],
                                                               self._character()["version"]),
            )["due"]
            if due is not None:
                policy["next_evaluation_at"] = min(due, policy["next_evaluation_at"] or due)
        if policy.get("last_error") in _RETIRED_CAPTION_DIAGNOSTICS:
            policy["last_error"] = None
        return policy

    async def set_policy(self, patch):
        if not isinstance(patch, dict) or not set(patch) <= set(DEFAULT_POLICY):
            raise ValueError("未知动态运营策略字段")
        data = self.base_policy() | patch
        for name in ("enabled", "auto_publish", "quiet_window_enabled"):
            if type(data[name]) is not bool:
                raise ValueError("运营开关须为布尔值")
        for name, minimum in (
            ("evaluate_interval_seconds", 1),
            ("min_post_interval_seconds", 0),
            ("max_posts_per_day", 0),
            ("memory_summary_max_tokens", 1),
        ):
            if type(data[name]) is not int or not minimum <= data[name] <= MAX_SAFE_INTEGER:
                raise ValueError(f"{name} 须为不小于 {minimum} 的有效整数")
        if data["enabled"] and not self.policy()["credentials_configured"]:
            raise ValueError("开启动态运营需要先配置账号登录凭证")
        self.store.set("dynamic_policy", data)
        self.changed.set()
        return self.policy()

    @staticmethod
    def _decode(row):
        if row is None:
            raise ValueError("动态记录不存在")
        for name in ("source_ids", "sources", "receipt"):
            if name in row:
                row[name] = json.loads(row[name]) if row[name] else ([] if name != "receipt" else None)
        if row.get("presentation") is not None:
            row["presentation"] = json.loads(row["presentation"])
        if row.get("points") is not None:
            row["points"] = json.loads(row["points"])
        if "manual" in row:
            row["manual"] = bool(row["manual"])
        if row.get("error") in _RETIRED_CAPTION_DIAGNOSTICS:
            row["error"] = None
        return row

    def list_posts(self, status=None, limit=50):
        self._limit(limit)
        sql, args = "SELECT * FROM dynamic_posts", []
        if status is not None:
            sql += " WHERE status=?"
            args.append(status)
        return [
            self._post_view(r)
            for r in self.store.all(sql + " ORDER BY id DESC LIMIT ?", (*args, limit))
        ]

    def list_decisions(self, limit=50):
        self._limit(limit)
        rows = self.store.all(
            "SELECT d.*,p.meme_id,p.reconsider_at,p.reconsidered_by,p.error AS post_error,COALESCE(p.status,d.status) AS current_status FROM dynamic_decisions d "
            "LEFT JOIN dynamic_posts p ON p.id=d.post_id ORDER BY d.id DESC LIMIT ?",
            (limit,),
        )
        return [self._decision_view(row) for row in rows]

    def _decision(self, decision_id):
        row = self.store.one(
            "SELECT d.*,p.meme_id,p.reconsider_at,p.reconsidered_by,p.error AS post_error,COALESCE(p.status,d.status) AS current_status FROM dynamic_decisions d "
            "LEFT JOIN dynamic_posts p ON p.id=d.post_id WHERE d.id=?",
            (decision_id,),
        )
        return self._decision_view(row)

    def _decision_view(self, row):
        row["status"] = row.pop("current_status")
        if row.get("post_id"):
            row.update(continuation_view(self.runtime, "dynamics", row, row["post_id"]))
        if not row.get("continuation"):
            row["continuation"] = generation_view(
                self.runtime, row.get("generation_continuation_id"), "dynamics", row["id"]
            )
        decoded = self._decode(row)
        decoded["wait_kind"] = classify_wait_kind(decoded, decoded.get("continuation"))
        decoded["editorial_intent"] = extract_editorial_intent(
            self.store, decoded.get("generation_continuation_id"),
        )
        return decoded

    def latest_materials(self):
        char = self._character()
        row = self.store.one(
            "SELECT id,created_at,character_id,character_version,sources FROM dynamic_decisions "
            "WHERE evaluation_account_id=? AND character_id=? AND character_version=? ORDER BY id DESC LIMIT 1",
            (self._source_account(), char["id"], char["version"]),
        )
        if not row:
            return {"decision_id": None, "sources": []}
        sources = json.loads(row["sources"] or "[]")
        visible = sources if self._valid_sources(row | {"sources": sources}) else [
            source for source in sources if self._valid_sources(row | {"sources": [source]})
        ]
        quotes = recall_memory.originals(visible)
        return {"decision_id": row["id"], "created_at": row["created_at"],
                "sources": [dynamic_model_material(source, comment_texts=quotes) for source in visible]}

    def _post(self, post_id):
        return self._post_view(self.store.one("SELECT * FROM dynamic_posts WHERE id=?", (post_id,)))

    def _view_links(self, post, send_payload):
        """Read what was submitted. New drafts and edit previews use today's link selection."""
        if post["status"] not in {"published", "publishing", "publish_uncertain"}:
            return self._comment_links(post)
        receipt = post.get("receipt") or {}
        if post["status"] == "published" and receipt.get("dynamic_id"):
            edit = self.store.one(
                "SELECT outgoing FROM dynamic_edits WHERE post_id IN (?,?) AND account_id=? AND character_id=? "
                "AND platform_id=? AND caption=? AND status='applied' ORDER BY rowid DESC LIMIT 1",
                (post["id"], post.get("duplicate_of"), post["account_id"], post["character_id"],
                 str(receipt["dynamic_id"]), post["content"]),
            )
            if edit:
                return recorded_source_links(edit["outgoing"], post["content"])
        outgoing = receipt.get("text")
        if not isinstance(outgoing, str) and send_payload:
            try:
                outgoing = json.loads(send_payload)["payload"]["text"]
            except (KeyError, TypeError, ValueError):
                outgoing = None
        if isinstance(outgoing, str):
            return recorded_source_links(outgoing, post["content"])
        # Older rows only kept the selected sources. Do not collapse their distinct floors.
        return self._selected_links(post)

    def _post_view(self, row):
        post = self._decode(row)
        send_payload = post.pop("send_payload", None)
        post["image_ref"] = row_ref(post)
        mode = (post.get("presentation") or {}).get("image_choice")
        snapshot = post.pop("comment_card_snapshot", None)
        candidate = json.loads(snapshot) if snapshot is not None else comment_card(post["sources"], legacy=True)
        if (mode == "shared" and not post["image_ref"] and post["status"] == "pending_review"
                and post["account_id"] == self._source_account()
                and self._valid_sources(post)):
            post["image_ref"] = self._queue_image(post, candidate)
            if post["image_ref"]:
                self.store.execute("UPDATE dynamic_posts SET image_ref=? WHERE id=? AND image_ref IS NULL",
                                   (_json(post["image_ref"]), post["id"]))
        attachment = decision(self.runtime, "dynamics", post, post["image_ref"])
        post["illustration_choice"] = image_choice(self.runtime, "dynamics", post, post["image_ref"], attachment)
        card_ref = (attachment or {}).get("comment_card_sha256")
        if card_ref:
            if candidate and content_hash(candidate) == card_ref:
                if attachment.get("asset_id") and attachment.get("sha256"):
                    attachment = {"asset_id": attachment["asset_id"], "sha256": attachment["sha256"]}
                else:
                    attachment = None
            else:
                attachment = {"job_id": (post["image_ref"] or {}).get("job_id", "unavailable"),
                              "status": "awaiting_choice", "error": "原评论图已变化，请重新选图。"}
                post["illustration_choice"] = "awaiting_choice"
        post["illustration"] = attachment
        if post["image_ref"] or post.get("meme_id") or snapshot:
            post["image_uploads"] = uploads(self.store, "dynamics", post["id"])
        if post["status"] == "published":
            applied = self.store.one(
                "SELECT request_id,replacement_image,replacement_upload FROM dynamic_edits "
                "WHERE post_id=? AND account_id=? AND character_id=? AND status='applied' "
                "AND replacement_image IS NOT NULL ORDER BY rowid DESC LIMIT 1",
                (post["id"], post["account_id"], post["character_id"]),
            )
            if applied:
                post["image_edit"] = {"request_id": applied["request_id"],
                                      "image": json.loads(applied["replacement_image"]),
                                      "upload": json.loads(applied["replacement_upload"])}
        card_valid = bool(card_ref) and not (attachment or {}).get("job_id")
        show_card = mode == "comment_card" or (mode == "shared" and card_valid)
        post["comment_card"] = candidate if show_card or (mode is None and not attachment) else None
        if candidate and not post["comment_card"]:
            post["source_comment_card"] = candidate
        if mode == "text_only":
            post["illustration_choice"] = "text_only"
        elif mode == "shared" and not post["image_ref"]:
            post["illustration_choice"] = "awaiting_choice"
        post["review_key"] = content_hash([post.get(k) for k in (
            "id", "account_id", "character_id", "character_version", "updated_at", "content",
            "sources", "meme_id", "illustration", "illustration_choice", "comment_card", "presentation")])
        post["mentions"] = (post.get("presentation") or {}).get("mentions", [])
        post["pending_mentions"] = (post.get("presentation") or {}).get("pending_mentions", [])
        if post.get("duplicate_of"):
            original = self.store.one(
                "SELECT status,receipt,send_payload FROM dynamic_posts WHERE id=? AND account_id IS ?",
                (post["duplicate_of"], post["account_id"]),
            )
            if original:
                send_payload = original["send_payload"]
            if original and original["status"] == "published":
                post.update(status="published", receipt=json.loads(original["receipt"]), error=None)
            else:
                post.update(status="publish_uncertain", error="相同内容的原提交待核对")
        post["outgoing_links"] = [url for url in self._view_links(post, send_payload) if url.startswith("https://")]
        return continuation_view(self.runtime, "dynamics", post)

    def _status(self, post_id, status, error=None, receipt=None):
        self.store.execute(
            "UPDATE dynamic_posts SET status=?,error=?,receipt=?,updated_at=?,published_at=? WHERE id=?",
            (
                status,
                error,
                _json(receipt) if receipt else None,
                time.time(),
                time.time() if status == "published" else None,
                post_id,
            ),
        )
        if self.memes and status == "published" and receipt:
            # Both immediate receipts and later reconciliation settle through this path.
            row = self.store.one(
                """SELECT id,account_id,character_id,character_version,image_ref,presentation,meme_id,send_payload
                   FROM dynamic_posts WHERE id=?""", (post_id,)
            )
            if row:
                record_dynamic_image(self, row)
        if self.memes and status in {"invalidated", "rejected"}:
            self.memes.release(f"dynamic-draft:{post_id}")

    def defer_autonomous(self, post_id, error):
        if not self.store.execute(
            "UPDATE dynamic_posts SET status='deferred',reconsider_at=?,error=?,updated_at=? WHERE id=? "
            "AND status='pending_review' AND attempted_at IS NULL AND receipt IS NULL AND manual=0 "
            "AND owner_reviewed=0 AND send_payload IS NULL AND duplicate_of IS NULL",
            (error.next_at, str(error), time.time(), post_id),
        ).rowcount:
            return False
        self.changed.set()
        return True

    def _deferred(self, char, account):
        rows = self.store.all(
            "SELECT * FROM dynamic_posts WHERE status='deferred' AND account_id=? AND character_id=? "
            "AND character_version=? AND reconsider_at<=? AND manual=0 AND owner_reviewed=0 "
            "AND attempted_at IS NULL AND receipt IS NULL ORDER BY reconsider_at,id LIMIT 16",
            (account, char["id"], char["version"], time.time()),
        )
        return [self._decode(row) for row in rows]

    def _quota(self, *, autonomous=False):
        assert_quota(self, self.policy(), autonomous=autonomous)

    def rhythm_preview(self):
        policy = self.policy()
        actor = self._character()["id"]
        state = rhythm(self.store, actor, policy, account=self._source_account())
        return policy | {"rhythm": state | {"character_id": actor, "account_limits": self.operations.account_limits()}}

    def _duplicate_delivery(self, post_id, account, delivery, text_hash):
        for other in self.store.all(
            "SELECT id,delivery_key,send_payload,content FROM dynamic_posts WHERE account_id=? AND id<>? "
            "AND status IN ('publishing','publish_uncertain','published') AND attempted_at IS NOT NULL "
            "AND (delivery_key=? OR (delivery_key IS NULL AND (send_payload IS NOT NULL OR content_hash=?))) "
            "ORDER BY attempted_at,id", (account, post_id, delivery, text_hash),
        ):
            payload = json.loads(other["send_payload"] or "{}").get("payload") or {"text": other["content"]}
            if (other["delivery_key"] or _delivery_key(payload)) == delivery:
                return other["id"]
        return None

    def dynamic_edit(self, request_id, account, character_id):
        row = self.store.one(
            "SELECT * FROM dynamic_edits WHERE request_id=? AND account_id=? AND character_id=?",
            (request_id, account, character_id),
        )
        if row is None:
            raise ValueError("未找到当前账号和角色的动态修订")
        row["mentions"] = json.loads(row["mentions"]) if row["mentions"] is not None else None
        row["link_source_ids"] = (
            json.loads(row["link_source_ids"]) if row.get("link_source_ids") is not None else None
        )
        row["include_comment_card"] = bool(row.get("include_comment_card"))
        row["pictures"] = json.loads(row["pictures"]) if row.get("pictures") is not None else None
        for field in ("replacement_image", "replacement_upload"):
            row[field] = json.loads(row[field]) if row.get(field) is not None else None
        if row["status"] == "draft" and not row["replacement_image"]:
            post = self._post(row["post_id"])
            caption = self._edit_caption(post, row["caption"], link_source_ids=row["link_source_ids"])
            row = row | {
                "caption": caption,
                "outgoing": self._outgoing_text(post, caption, link_source_ids=row["link_source_ids"]),
            }
        return row

    def _summary_model(self):
        fields = ("base_url", "model", "enable_thinking", "structured_output", "context_source", "prompt_token_endpoint")
        active = getattr(self.runtime.operation_llm, "config", {})
        active = active if isinstance(active, dict) else {}
        profile = operation_profile(self.settings.data["omni"])
        identity = {
            "settings": {k: profile.get(k) for k in fields},
            "provider": {k: active.get(k) for k in fields},
            "implementation": type(self.runtime.operation_llm).__module__ + "." + type(self.runtime.operation_llm).__qualname__,
        }
        return hashlib.sha256(_json(identity).encode()).hexdigest()

    def _summary_sources(self):
        sources, size = [], 0
        for source in self._sources():
            length = len(_json(source))
            if len(sources) < 8 and size + length <= 6000:
                sources.append(source)
                size += length
        return sorted(sources, key=lambda source: source["id"])

    def summary_status(self):
        return self.memory_summary.status(
            self._character(),
            [source for source in self._summary_sources() if source["type"] == "public_memory"],
            self.policy()["memory_summary_max_tokens"],
            self._summary_model(),
        )
