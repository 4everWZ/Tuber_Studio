"""SQLite schema migrations, inbox ingestion, draft views, and conversation state queries."""

import asyncio
import json
import re
import time

from ....core.inbound import InboundKind
from ....core.store import dump
from ....infra.platforms.bilibili.messages import (
    dm_history_kind,
    message_sequence,
    message_time,
    parse_dm_history_row,
)
from ....persona.memory.daily.models import MemoryChanged
from ...kernel.delivery_faults import install_faults, latest_fault
from .handoff import handoff_status, may_reconsider, reconsider
from ...kernel.feedback import continuation_view, generation_view, private_generation_views
from ..attachments import decision as image_decision
from ..attachments import image_choice, row_ref, uploads
from .coverage import incoming_states, install_coverage
from .media import direct_profile
from .models import IncomingMessage
from .outreach import contact_state
from .sources import install_sources, mark_sources, require_reply_sources
from .summary import inbound_counts

_RECEIPT_CHARACTERS = """
    SELECT CAST(json_extract(CASE WHEN json_valid(receipt) THEN receipt END, '$.msg_key') AS TEXT) AS message_id,
           MIN(character_id) AS character_id
    FROM dm_drafts
    WHERE platform=? AND account_id=? AND platform_user_id=? AND status='published'
    GROUP BY message_id
    HAVING message_id IS NOT NULL AND COUNT(DISTINCT character_id)=1
"""


class DirectMessagesRepositoryMixin:
    def _init_storage(self, store):
        install_faults(store)
        store.db.executescript("""
            CREATE TABLE IF NOT EXISTS dm_inbox(id INTEGER PRIMARY KEY,platform TEXT NOT NULL,message_id TEXT NOT NULL,platform_user_id TEXT NOT NULL,display_name TEXT,content TEXT NOT NULL,sent_at REAL,character_id TEXT,received_at REAL,UNIQUE(platform,message_id));
            CREATE TABLE IF NOT EXISTS dm_drafts(id INTEGER PRIMARY KEY,platform TEXT NOT NULL,platform_user_id TEXT NOT NULL,display_name TEXT,source_kind TEXT,source_id INTEGER,character_id TEXT,character_version INTEGER,status TEXT,text TEXT,reason TEXT,answer_check TEXT,model TEXT,error TEXT,receipt TEXT,created_at REAL,updated_at REAL,UNIQUE(source_kind,source_id,character_id));
            CREATE TABLE IF NOT EXISTS dm_attempts(id INTEGER PRIMARY KEY,draft_id INTEGER,platform_user_id TEXT,started_at REAL,status TEXT,receipt TEXT,error TEXT);
            CREATE TABLE IF NOT EXISTS dm_delivery_steps(attempt_id INTEGER,kind TEXT,receipt TEXT NOT NULL,write_token TEXT,
                PRIMARY KEY(attempt_id,kind));
            CREATE TABLE IF NOT EXISTS dm_operator_replies(id INTEGER PRIMARY KEY,platform TEXT NOT NULL,account_id TEXT NOT NULL,platform_user_id TEXT NOT NULL,message_id TEXT NOT NULL,content TEXT NOT NULL,sent_at REAL NOT NULL,character_id TEXT NOT NULL,UNIQUE(platform,account_id,message_id));
            CREATE INDEX IF NOT EXISTS dm_inbox_user ON dm_inbox(platform,platform_user_id,character_id,id);
            CREATE INDEX IF NOT EXISTS dm_operator_replies_lookup ON dm_operator_replies(platform,account_id,platform_user_id,character_id,sent_at);
        """)
        store.execute(
            "UPDATE dm_drafts SET status='queued',error='已保留生成进度，等待恢复' WHERE status IN ('queued','generating')"
        )
        store.execute(
            "UPDATE dm_drafts SET status='publish_uncertain',error='服务在发送时重启，私信结果待核对' WHERE status='publishing'"
        )
        store.execute("UPDATE dm_attempts SET status='uncertain',error='发送中重启' WHERE status='sending'")
        if "image_submission" not in {r[1] for r in store.db.execute("PRAGMA table_info(dm_attempts)")}:
            store.execute("ALTER TABLE dm_attempts ADD COLUMN image_submission TEXT")
        if "account_id" not in {row[1] for row in store.db.execute("PRAGMA table_info(dm_inbox)")}:
            store.execute("ALTER TABLE dm_inbox ADD COLUMN account_id TEXT DEFAULT ''")
        if "metadata" not in {row[1] for row in store.db.execute("PRAGMA table_info(dm_inbox)")}:
            store.execute("ALTER TABLE dm_inbox ADD COLUMN metadata TEXT NOT NULL DEFAULT '{}'")
        if "account_id" not in {row[1] for row in store.db.execute("PRAGMA table_info(dm_drafts)")}:
            store.execute("ALTER TABLE dm_drafts ADD COLUMN account_id TEXT NOT NULL DEFAULT ''")
        if "video_evidence" not in {row[1] for row in store.db.execute("PRAGMA table_info(dm_drafts)")}:
            store.execute("ALTER TABLE dm_drafts ADD COLUMN video_evidence TEXT")
        definition = store.one("SELECT sql FROM sqlite_master WHERE type='table' AND name='dm_inbox'")["sql"]
        if "UNIQUE(platform,message_id)" in "".join(definition.split()):
            # Preserve source IDs and leave unbound private originals unbound.
            with store.db:
                store.db.execute("BEGIN IMMEDIATE")
                store.db.execute(
                    "CREATE TABLE dm_inbox_scoped(id INTEGER PRIMARY KEY,platform TEXT NOT NULL,message_id TEXT NOT NULL,platform_user_id TEXT NOT NULL,display_name TEXT,content TEXT NOT NULL,sent_at REAL,character_id TEXT,received_at REAL,account_id TEXT NOT NULL DEFAULT '',metadata TEXT NOT NULL DEFAULT '{}',UNIQUE(platform,account_id,message_id))"
                )
                store.db.execute(
                    "INSERT INTO dm_inbox_scoped SELECT id,platform,message_id,platform_user_id,display_name,content,sent_at,character_id,received_at,COALESCE(account_id,''),COALESCE(metadata,'{}') FROM dm_inbox"
                )
                store.db.execute("DROP TABLE dm_inbox")
                store.db.execute("ALTER TABLE dm_inbox_scoped RENAME TO dm_inbox")
                store.db.execute(
                    "CREATE INDEX dm_inbox_user ON dm_inbox(platform,account_id,platform_user_id,character_id,id)"
                )
        definition = store.one("SELECT sql FROM sqlite_master WHERE type='table' AND name='dm_drafts'")["sql"]
        if "UNIQUE(source_kind,source_id,character_id)" in "".join(definition.split()):
            with store.db:
                store.db.execute("BEGIN IMMEDIATE")
                store.db.execute(
                    "CREATE TABLE dm_drafts_scoped(id INTEGER PRIMARY KEY,platform TEXT NOT NULL,platform_user_id TEXT NOT NULL,display_name TEXT,source_kind TEXT,source_id INTEGER,character_id TEXT,character_version INTEGER,status TEXT,text TEXT,reason TEXT,answer_check TEXT,model TEXT,error TEXT,receipt TEXT,created_at REAL,updated_at REAL,account_id TEXT NOT NULL DEFAULT '',video_evidence TEXT,UNIQUE(account_id,source_kind,source_id,character_id))"
                )
                store.db.execute(
                    "INSERT INTO dm_drafts_scoped SELECT id,platform,platform_user_id,display_name,source_kind,source_id,character_id,character_version,status,text,reason,answer_check,model,error,receipt,created_at,updated_at,COALESCE(account_id,''),video_evidence FROM dm_drafts"
                )
                store.db.execute("DROP TABLE dm_drafts")
                store.db.execute("ALTER TABLE dm_drafts_scoped RENAME TO dm_drafts")
        columns = {row[1] for row in store.db.execute("PRAGMA table_info(dm_drafts)")}
        for name, definition in (
            ("message_kind", "TEXT NOT NULL DEFAULT 'text'"),
            ("meme_id", "TEXT"),
            ("image_ref", "TEXT"),
            ("generation_continuation_id", "TEXT"),
            ("resume_pending", "INTEGER NOT NULL DEFAULT 0"),
            ("next_attempt_at", "REAL NOT NULL DEFAULT 0"),
            ("contact_type", "TEXT NOT NULL DEFAULT ''"),
            ("purpose", "TEXT NOT NULL DEFAULT ''"),
            ("trigger_source", "TEXT"),
            ("outreach_check", "TEXT"),
            ("contact_key", "TEXT NOT NULL DEFAULT ''"),
            ("proposed_text", "TEXT NOT NULL DEFAULT ''"),
            ("proposal_identity", "TEXT"),
        ):
            if name not in columns:
                store.execute(f"ALTER TABLE dm_drafts ADD COLUMN {name} {definition}")
        # A historical reconciliation marker never authorizes unsolicited contact.
        # Fence old automatic jobs before the poller resumes them (including cooldowns).
        store.execute("""
            UPDATE dm_drafts AS d
            SET status='cancelled',resume_pending=0,error='早于首次自动收件时间，历史来信不自动追发'
            FROM dm_inbox i JOIN kv k ON k.key='message_inbox_cutoff:'||i.account_id||':'||i.character_id
            WHERE d.status='queued' AND d.source_kind='message' AND d.source_id=i.id AND d.receipt IS NULL
              AND (d.account_id,d.character_id,d.platform,d.platform_user_id)
                = (i.account_id,i.character_id,i.platform,i.platform_user_id)
              AND json_extract(CASE WHEN json_valid(d.trigger_source) THEN d.trigger_source END,'$.continuous')=1
              AND i.sent_at < CAST(k.value AS REAL)
              AND NOT EXISTS (SELECT 1 FROM dm_attempts a WHERE a.draft_id=d.id)
        """)
        store.execute("UPDATE dm_drafts SET resume_pending=1 WHERE status='queued'")
        store.execute("CREATE UNIQUE INDEX IF NOT EXISTS dm_outreach_invitation ON dm_drafts(account_id,character_id,platform,platform_user_id,contact_key) WHERE contact_key<>''")
        for table in ("dm_inbox", "dm_operator_replies"):
            if "sequence" not in {row[1] for row in store.db.execute(f"PRAGMA table_info({table})")}:
                store.execute(f"ALTER TABLE {table} ADD COLUMN sequence INTEGER NOT NULL DEFAULT 0")
        store.execute("CREATE INDEX IF NOT EXISTS dm_inbox_sequence ON dm_inbox(platform,account_id,character_id,platform_user_id,sent_at,sequence,id)")
        store.execute("CREATE TABLE IF NOT EXISTS dm_recovered_incoming(incoming_id INTEGER PRIMARY KEY)")
        if "origin" not in {row[1] for row in store.db.execute("PRAGMA table_info(dm_operator_replies)")}:
            store.execute("ALTER TABLE dm_operator_replies ADD COLUMN origin TEXT NOT NULL DEFAULT 'operator'")
        store.execute("""CREATE TABLE IF NOT EXISTS dm_incoming_settlements(
            incoming_id INTEGER PRIMARY KEY, outgoing_id TEXT NOT NULL)""")
        store.execute("""CREATE TABLE IF NOT EXISTS dm_sync_cursors(
            account_id TEXT, character_id TEXT, platform_user_id TEXT, newest INTEGER NOT NULL,
            before_sequence INTEGER NOT NULL, pending_newest INTEGER NOT NULL,
            PRIMARY KEY(account_id,character_id,platform_user_id))""")

        install_coverage(store)
        install_sources(store)
        store.db.executescript("""
            CREATE TABLE IF NOT EXISTS dm_reassessment_audit(
                draft_id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL, character_version INTEGER NOT NULL,
                original_updated_at REAL NOT NULL, original_text TEXT NOT NULL, original_trigger TEXT NOT NULL,
                original_check TEXT NOT NULL, original_image_ref TEXT,
                authorized_at REAL NOT NULL, new_version INTEGER NOT NULL, epoch INTEGER NOT NULL);
            CREATE TRIGGER IF NOT EXISTS dm_delete_reassessment AFTER DELETE ON dm_drafts
            BEGIN DELETE FROM dm_reassessment_audit WHERE draft_id=OLD.id; END;
            CREATE TABLE IF NOT EXISTS dm_pending_transfer(draft_id INTEGER PRIMARY KEY, version REAL NOT NULL);
            CREATE TRIGGER IF NOT EXISTS dm_drop_old_transfer AFTER UPDATE OF updated_at,status ON dm_drafts
            WHEN NEW.status<>'pending_review' OR NEW.updated_at IS NOT OLD.updated_at
            BEGIN DELETE FROM dm_pending_transfer WHERE draft_id=NEW.id AND version IS NOT NEW.updated_at; END;
            CREATE TRIGGER IF NOT EXISTS dm_remove_transfer AFTER DELETE ON dm_drafts
            BEGIN DELETE FROM dm_pending_transfer WHERE draft_id=OLD.id; END;
        """)

    def ingest(self, value, *, sequence=0):
        message = IncomingMessage.model_validate(value).model_dump()
        if message["timestamp"] > time.time() + 30:
            raise ValueError("私信时间在未来")
        meta = dict(message.get("metadata") or {})
        kind = message["source_kind"]
        if message["platform_user_id"] == message["account_id"]:
            kind = InboundKind.SELF
        if message.get("media_unreadable"):
            meta["media_unreadable"] = True
        existing = self.store.one(
            "SELECT * FROM dm_inbox WHERE platform=? AND account_id=? AND message_id=?",
            (message["platform"], message["account_id"], message["message_id"]),
        )
        if existing:
            if (
                existing["platform_user_id"] != message["platform_user_id"]
                or existing["content"] != message["text"]
                or (
                    existing.get("account_id")
                    and message["account_id"]
                    and existing["account_id"] != message["account_id"]
                )
            ):
                raise ValueError("同一私信消息ID的来源或原文不能改写")
            if existing["source_kind"] not in (InboundKind.USER, InboundKind.UNKNOWN):
                kind = existing["source_kind"]
            if kind == InboundKind.USER and (
                existing["character_id"] != self.runtime.character["id"]
                or existing["sent_at"] != message["timestamp"]
            ):
                kind = existing["source_kind"]
            if existing["source_kind"] != kind or (sequence and not existing["sequence"]):
                self.store.execute("UPDATE dm_inbox SET sequence=?,source_kind=? WHERE id=?",
                                   (existing["sequence"] or sequence, kind, existing["id"]))
            return existing["id"], False
        if kind == InboundKind.USER:
            self.store.ensure_user(message["platform"], message["platform_user_id"], message["display_name"])
        identity = self.store.execute(
            "INSERT INTO dm_inbox(platform,message_id,platform_user_id,display_name,content,sent_at,character_id,received_at,account_id,sequence,metadata,source_kind) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                message["platform"],
                message["message_id"],
                message["platform_user_id"],
                message["display_name"],
                message["text"],
                message["timestamp"],
                self.runtime.character["id"],
                time.time(),
                message["account_id"],
                sequence,
                dump(meta),
                kind,
            ),
        ).lastrowid
        return identity, True

    def _ingest_history(self, rows, uid, own_uid, display_name, *, session_kind=None):
        count = 0
        receipt_characters = None
        uid, own_uid = str(uid), str(own_uid)
        if uid == own_uid:
            return 0
        if session_kind:
            self.store.execute(
                "UPDATE dm_inbox SET source_kind=? WHERE platform='bilibili' AND account_id=? AND platform_user_id=? "
                "AND source_kind IN ('user','unknown')",
                (session_kind, own_uid, uid),
            )
        for row in sorted(rows, key=lambda row: (message_sequence(row.get("msg_seqno")), message_time(row))):
            sender = str(row.get("sender_uid", ""))
            receiver = str(row.get("receiver_id", ""))
            if (sender, receiver) not in ((uid, own_uid), (own_uid, uid)):
                continue
            kind = session_kind or dm_history_kind(row, uid, own_uid)
            msg_key = str(row.get("msg_key", ""))
            ts = message_time(row)
            if not ts and kind in (InboundKind.USER, InboundKind.SELF):
                kind = InboundKind.UNKNOWN
            if sender == uid and kind != InboundKind.USER:
                # A legacy placeholder can differ from today's rendering. Keep
                # the original and demote it without re-importing its content.
                if self.store.execute(
                    "UPDATE dm_inbox SET source_kind=? WHERE platform='bilibili' AND account_id=? "
                    "AND platform_user_id=? AND message_id=? AND source_kind IN ('user','unknown')",
                    (kind, own_uid, uid, msg_key),
                ).rowcount:
                    continue
            if sender == own_uid and kind != InboundKind.SELF:
                self.store.execute(
                    "UPDATE dm_operator_replies SET origin='excluded' WHERE platform='bilibili' AND account_id=? "
                    "AND platform_user_id=? AND message_id=? AND origin='operator'", (own_uid, uid, msg_key),
                )
                continue
            parsed = parse_dm_history_row(row, for_display=True)
            if parsed is None or kind == InboundKind.GROUP:
                continue
            sequence = message_sequence(row.get("msg_seqno"))
            if not re.fullmatch(r"[1-9][0-9]{0,19}", msg_key):
                if kind not in (InboundKind.USER, InboundKind.SELF):
                    continue
                raise ValueError("平台私信缺少有效消息ID")
            msg_text = parsed["text"]

            if sender == uid:
                _, fresh = self.ingest({
                    "source_kind": kind,
                    "message_id": msg_key,
                    "platform_user_id": uid,
                    "display_name": display_name,
                    "text": msg_text,
                    "timestamp": ts,
                    "account_id": own_uid,
                    "media_unreadable": parsed["media_unreadable"],
                    "metadata": parsed["metadata"],
                }, sequence=sequence)
                count += int(fresh and kind == InboundKind.USER)
            elif kind == InboundKind.SELF:
                if receipt_characters is None:
                    receipt_characters = {
                        receipt["message_id"]: receipt["character_id"]
                        for receipt in self.store.all(_RECEIPT_CHARACTERS, ("bilibili", str(own_uid), str(uid)))
                    }
                receipt_character = receipt_characters.get(msg_key)
                self.store.execute(
                    """INSERT INTO dm_operator_replies AS saved
                       (platform,account_id,platform_user_id,message_id,content,sent_at,character_id,sequence,origin)
                       VALUES('bilibili', ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(platform,account_id,message_id) DO UPDATE SET
                           sequence=CASE WHEN saved.sequence=0 THEN excluded.sequence ELSE saved.sequence END,
                           origin=CASE WHEN excluded.origin='oc' THEN 'oc'
                                       WHEN saved.origin='excluded' THEN 'operator' ELSE saved.origin END,
                           character_id=CASE WHEN excluded.origin='oc' THEN excluded.character_id ELSE saved.character_id END
                       WHERE saved.platform_user_id=excluded.platform_user_id
                         AND ((excluded.origin='oc' AND (saved.origin<>'oc' OR saved.character_id<>excluded.character_id))
                              OR (saved.origin<>'excluded' AND saved.sequence=0 AND excluded.sequence>0)
                              OR (saved.origin='excluded' AND saved.character_id=excluded.character_id
                                  AND saved.content=excluded.content AND saved.sent_at=excluded.sent_at
                                  AND (saved.sequence=0 OR saved.sequence=excluded.sequence)))""",
                    (str(own_uid), str(uid), msg_key, msg_text, ts, receipt_character or self.runtime.character["id"],
                     sequence, "oc" if receipt_character else "operator"),
                )

        return count

    def _outgoing_history(self, draft):
        account = tuple(draft[key] for key in ("platform", "account_id", "platform_user_id"))
        return self.store.all(
            f"""WITH receipts AS ({_RECEIPT_CHARACTERS})
                SELECT sent.id,sent.message_id,sent.content,sent.sent_at,sent.sequence,
                       CASE WHEN receipts.character_id IS NULL THEN 'operator' ELSE 'oc' END AS origin
                FROM dm_operator_replies sent LEFT JOIN receipts ON receipts.message_id=sent.message_id
                WHERE sent.platform=? AND sent.account_id=? AND sent.platform_user_id=?
                  AND COALESCE(receipts.character_id,sent.character_id)=?
                  AND (receipts.character_id IS NOT NULL OR sent.origin='operator')
                ORDER BY sent.sequence DESC,sent.sent_at DESC,sent.id DESC LIMIT 15""",
            (*account, *account, draft["character_id"]),
        )

    def _require_unchanged_draft(self, draft):
        fresh = self.store.one("SELECT * FROM dm_drafts WHERE id=?", (draft["id"],))
        fields = ("status", "text", "source_kind", "source_id", "account_id", "platform_user_id", "character_id", "character_version", "message_kind", "meme_id", "image_ref")
        if not fresh or any(fresh.get(key) != draft.get(key) for key in fields):
            raise ValueError("准备期间私信草稿已变化，保留最新编辑或审核状态")

    def _inbox_cutoff(self, account_id):
        key = f"message_inbox_cutoff:{account_id}:{self.runtime.character['id']}"
        cutoff = self.store.get(key)
        baseline = max(int(self.enabled_at), int(self.operations.policy()["enabled_at"] or 0))
        if cutoff is None:
            cutoff = max(baseline, self.started_at)
            self.store.set(key, cutoff)
        return cutoff

    def list(self):
        character = self.runtime.character
        account_id = self.display_account_id()
        if not account_id:
            return {
                "policy": self.policy(),
                "account_id": "",
                "character_id": character["id"],
                "inbound_counts": [],
                "users": [],
                "drafts": [],
                "private_continuations": [],
            }
        users = self.store.all(
            """SELECT platform,platform_user_id,display_name,sent_at AS recent,source_kind FROM (
                SELECT platform,platform_user_id,display_name,sent_at,source_kind,
                       ROW_NUMBER() OVER (PARTITION BY platform,platform_user_id ORDER BY sent_at DESC,sequence DESC,id DESC) AS rank
                FROM dm_inbox WHERE character_id=? AND account_id=?
            ) WHERE rank=1 ORDER BY recent DESC LIMIT 100""",
            (character["id"], account_id),
        )
        drafts = self.store.all(
            "SELECT * FROM dm_drafts WHERE character_id=? AND account_id=? ORDER BY id DESC LIMIT 100",
            (character["id"], account_id),
        )
        known = {(user["platform"], user["platform_user_id"]) for user in users}
        for draft in drafts:
            draft.update(self._draft_view(draft))
            key = (draft["platform"], draft["platform_user_id"])
            if key not in known:
                users.append(
                    {"platform": key[0], "platform_user_id": key[1], "display_name": draft["display_name"],
                     "source_kind": None}
                )
                known.add(key)
        mark_sources(self.store, users, [], drafts, account_id, character["id"])
        profile = direct_profile(self, {"account_id": account_id})
        return {
            "policy": self.policy(),
            "account_id": account_id,
            "image_permissions": {
                "image_only": bool(profile and any(
                    profile.allows_image(mime, with_text=False) for mime in profile.allowed_mimes
                )),
                "image_with_text": bool(profile and any(
                    profile.allows_image(mime, with_text=True) for mime in profile.allowed_mimes
                )),
            },
            "character_id": character["id"],
            "inbound_counts": inbound_counts(self.store, account_id, character["id"]),
            "users": [
                {
                    **user,
                    "relationship": self.runtime.relationships.view(
                        character["id"],
                        user["platform"],
                        user["platform_user_id"],
                        user["display_name"],
                        account_id=account_id,
                    ) if user["source_kind"] in (None, InboundKind.USER) else {},
                }
                for user in users
            ],
            "drafts": drafts,
            "private_continuations": private_generation_views(self.runtime, account_id, character),
        }

    def _check_sharing(self, row, audit=None):
        if audit is None:
            audit = json.loads(row.get("answer_check") or "{}")
        shared = audit.get("private_sharing")
        if shared is None:
            return False
        if row["source_kind"] != "message" or (
            shared.get("platform"), shared.get("uid"), shared.get("account_id")
        ) != (row["platform"], row["platform_user_id"], row["account_id"]) or (
            shared.get("character_id"), shared.get("character_version")
        ) != (row["character_id"], row["character_version"]):
            raise MemoryChanged("私信的记忆授权与收件人不匹配，请重新生成")
        self.runtime.private_sharing.validate(shared, self.runtime.character)
        return True

    def _expired_sharing(self, row):
        # Never replace a receipt or a pending reconciliation with a retry.
        if row and row["status"] in {"pending_review", "approved", "copied"}:
            try:
                self._check_sharing(row)
            except MemoryChanged as exc:
                return str(exc)
        return None

    def _failure_stage(self, row):
        if row["status"] != "failed":
            return None
        # record_dm_send_error stores the same diagnostic on the attempt and
        # the draft. Earlier uploads can have failed before a later generation.
        attempt = self.store.one(
            "SELECT status,error FROM dm_attempts WHERE draft_id=? ORDER BY id DESC LIMIT 1",
            (row["id"],),
        )
        if attempt and attempt["status"] == "failed" and attempt["error"] == row["error"]:
            return "send"
        return "generation"

    def reconsider(self, identity, updated_at):
        return reconsider(self, identity, updated_at)

    def _draft_view(self, row):
        row = row | {"delivery_fault": latest_fault(self.store, row), "handoff": handoff_status(self.store, row)}
        row["may_reconsider"] = may_reconsider(self, row)
        if stage := self._failure_stage(row):
            row = row | {"failure_stage": stage}
        if expired := self._expired_sharing(row):
            row = row | {"status": "failed", "failure_stage": "generation", "text": "", "error": expired}
        ref = row_ref(row)
        attachment = image_decision(self.runtime, "messages", row, ref)
        row = row | {"illustration": attachment,
                     "illustration_choice": image_choice(self.runtime, "messages", row, ref, attachment),
                     "image_ref": ref, "image_uploads": uploads(self.store, "messages", row["id"]),
                     "delivery_steps": [step | {"receipt": json.loads(step["receipt"])} for step in self.store.all(
                         "SELECT s.attempt_id,s.kind,s.receipt FROM dm_delivery_steps s JOIN dm_attempts a ON a.id=s.attempt_id "
                         "WHERE a.draft_id=? ORDER BY a.id,s.rowid", (row["id"],))]}
        row = row | {"type": row.get("contact_type") or ("reply" if row["source_kind"] == "message" else "outreach"),
                     "contact_state": contact_state(row)}
        for field in ("trigger_source", "outreach_check"):
            row[field] = json.loads(row[field]) if isinstance(row.get(field), str) else row.get(field)
        if row["source_kind"] == "message":
            try:
                audit = json.loads(row.get("answer_check") or "{}")
                row["reply_source_ids"] = audit.get("reply_incoming_ids") or [row["source_id"]]
            except (ValueError, AttributeError):
                row["reply_source_ids"] = []
        result = continuation_view(self.runtime, "messages", row)
        if result["continuation"] is None and row.get("failure_stage") != "send":
            result["continuation"] = generation_view(
                self.runtime, row.get("generation_continuation_id"), "messages", row["id"], private=True
            )
        return result

    def conversation(self, platform=None, uid=None, *, inbox_id=None):
        character = self.runtime.character
        account_id = self.display_account_id()
        target = None
        if inbox_id is not None:
            target = account_id and self.store.one(
                "SELECT * FROM dm_inbox WHERE id=? AND account_id=? AND character_id=?",
                (inbox_id, account_id, character["id"]),
            )
            if not target:
                raise ValueError("当前账号和角色下找不到这条来信")
            platform, uid = target["platform"], target["platform_user_id"]
        if not account_id:
            return {"account_id": "", "character_id": character["id"], "messages": [], "drafts": [], "relationship": {}}
        incoming = self.store.all(
            "SELECT * FROM dm_inbox WHERE platform=? AND platform_user_id=? AND character_id=? AND account_id=? "
            "ORDER BY sequence DESC,sent_at DESC,id DESC LIMIT 100",
            (platform, uid, character["id"], account_id),
        )
        if target and not any(row["id"] == inbox_id for row in incoming):
            incoming.append(target)
        drafts = [
            self._draft_view(row)
            for row in self.store.all(
                "SELECT * FROM dm_drafts WHERE platform=? AND platform_user_id=? AND character_id=? AND account_id=? ORDER BY id DESC LIMIT 100",
                (platform, uid, character["id"], account_id),
            )
        ]
        mark_sources(self.store, [], incoming, drafts, account_id, character["id"])
        return {
            "account_id": account_id,
            "character_id": character["id"],
            "messages": incoming_states(self.store, self._ordered_messages(incoming)),
            "drafts": drafts,
            "relationship": self.runtime.relationships.view(
                character["id"], platform, uid, account_id=account_id
            ) if not incoming or any(item["reply_eligible"] for item in incoming) else {},
        }

    @staticmethod
    def scope(draft):
        if draft.get("account_id"):
            return "dm:" + json.dumps(
                [draft["platform"], draft["account_id"], draft["platform_user_id"]], separators=(",", ":")
            )
        return f"dm:{draft['platform']}:{draft['platform_user_id']}"

    async def pause(self):
        """Retain unread messages and generation tasks, revoking queued send grants."""
        was_started = self.worker is not None
        self.operations_resumed = False
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        while not self.queue.empty():
            _, _, identity, _ = self.queue.get_nowait()
            self._scheduled.discard(identity)
            self.queue.task_done()
        self.authorizations.clear()
        self.store.execute(
            "UPDATE dm_drafts SET status='queued',resume_pending=1,next_attempt_at=0,error='进度已保存，等待恢复' "
            "WHERE status IN ('queued','generating')"
        )
        if was_started and not self.closed:
            self.worker = asyncio.create_task(self._work())

    def retry(self, identity, *, continuation_id=None):
        self._enabled()
        row = self.store.one("SELECT * FROM dm_drafts WHERE id=?", (identity,))
        check = json.loads(row.get("outreach_check") or "{}") if row else {}
        agreement = row and row["status"] == "waiting" and check.get("state") == "awaiting_completion" and check.get("invitation_verified") is True and not row.get("receipt") and not row.get("contact_key")
        expired = self._expired_sharing(row)
        if not row or row["status"] not in {"failed", "cancelled"} and not agreement and not expired:
            raise ValueError("只可重试未发送的生成失败任务；不重发结果不确定的私信")
        if self._failure_stage(row) == "send":
            raise ValueError("平台已拒绝这次私信，原稿与发送记录已保留，不能重试生成")
        require_reply_sources(self.store, row)
        if self.store.one(
            "SELECT 1 FROM character_archives WHERE character_id=? AND version=?",
            (row["character_id"], row["character_version"]),
        ):
            raise ValueError("角色版本已归档，保留原稿与来源，请使用当前角色重新准备回复")
        if self.queue.full():
            raise ValueError("私信生成队列已满")
        if continuation_id is not None:
            if row.get("generation_continuation_id") != continuation_id:
                raise ValueError("生成恢复任务与私信不匹配")
            continuation = self.runtime.continuations.get(continuation_id)
            self._check_sharing(row, continuation["binding"])
            if (
                continuation["binding"]["character"]
                != {key: self.runtime.character[key] for key in ("id", "version")}
                or continuation["binding"]["source"].get("text")
                != self._source(row["source_kind"], row["source_id"], self.runtime.character)["content"]
            ):
                raise ValueError("原始私信或角色已变化，请重新准备")
            self.runtime.continuations.resume(continuation["id"], binding=continuation["binding"])
        if expired and (browsing := getattr(self.runtime, "browsing", None)):
            browsing.sends.withdraw("messages", identity)
        if row.get("video_evidence"):
            evidence = json.loads(row["video_evidence"])
            evidence.pop("origin_round_id", None)
            self.store.execute(
                "UPDATE dm_drafts SET video_evidence=? WHERE id=?",
                (json.dumps(evidence, ensure_ascii=False), identity),
            )
        self.store.execute(
            "UPDATE dm_drafts SET status='queued',error=NULL,updated_at=? WHERE id=?", (time.time(), identity)
        )
        automatic = bool(agreement and self._processing_authorized() and self.policy()["auto_send"])
        self.authorizations[identity] = self.operations.policy()["epoch"] if automatic else None
        self._schedule(identity, automatic)
        return {"draft_id": identity}
