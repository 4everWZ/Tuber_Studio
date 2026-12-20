"""Durable delivery state and an event outbox. No raw platform payloads or message text."""

import logging
import time

import httpx

from ...core.errors import PlatformReadError, UnknownPublication

_LOG = logging.getLogger(__name__)


def install_faults(store):
    store.db.executescript("""
        CREATE TABLE IF NOT EXISTS delivery_faults(
            id INTEGER PRIMARY KEY,account_id TEXT NOT NULL,character_id TEXT NOT NULL,
            channel TEXT NOT NULL,source_id TEXT NOT NULL,stage TEXT NOT NULL,
            state TEXT NOT NULL,http_status INTEGER,reason TEXT NOT NULL,
            occurrences INTEGER NOT NULL DEFAULT 1,revision INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL,updated_at REAL NOT NULL,wake_at REAL,
            acknowledged_revision INTEGER NOT NULL DEFAULT 0, closed_at REAL);
        CREATE UNIQUE INDEX IF NOT EXISTS open_delivery_fault
            ON delivery_faults(account_id,character_id,channel,source_id) WHERE closed_at IS NULL;
        CREATE INDEX IF NOT EXISTS delivery_fault_history
            ON delivery_faults(account_id,character_id,channel,source_id,id DESC);
        CREATE INDEX IF NOT EXISTS scoped_fault_letters ON delivery_faults(account_id,character_id,id DESC);
        CREATE INDEX IF NOT EXISTS pending_fault_letters
            ON delivery_faults(id) WHERE acknowledged_revision < revision;
    """)


def latest_fault(store, draft):
    return store.one(
        "SELECT id,state,stage,reason,http_status,occurrences,updated_at,wake_at FROM delivery_faults "
        "WHERE account_id=? AND character_id=? AND channel='messages' AND source_id=? ORDER BY id DESC LIMIT 1",
        (draft["account_id"], draft["character_id"], str(draft["id"])),
    )


class DeliveryFaults:
    def __init__(self, store):
        self.store = store
        install_faults(store)
        self.notify = None

    def open_count(self, account_id, character_id):
        return self.store.one(
            "SELECT COUNT(*) n FROM delivery_faults WHERE account_id=? AND character_id=? AND closed_at IS NULL",
            (account_id, character_id),
        )["n"]

    def pending(self):
        return self.store.all("SELECT id FROM delivery_faults WHERE acknowledged_revision < revision ORDER BY id")

    def recent(self, account, character, *, before, limit):
        return self.store.all(
            "SELECT * FROM delivery_faults WHERE account_id=? AND character_id=? AND id<? ORDER BY id DESC LIMIT ?",
            (account, character, before or 2**63 - 1, limit),
        )

    def letter(self, identity):
        return self.store.one("SELECT * FROM delivery_faults WHERE id=?", (identity,))

    def acknowledge(self, identity, revision):
        self.store.execute(
            "UPDATE delivery_faults SET acknowledged_revision=? WHERE id=? AND revision=?",
            (revision, identity, revision),
        )

    def _emit(self, identity):
        if self.notify:
            try:
                self.notify(identity)
            except Exception:
                # The durable outbox is still pending and is resumed on startup.
                _LOG.exception("Could not signal delivery incident %s", identity)

    def handoff(self, db, draft, *, interrupted=False):
        """Persist the incident with its draft. The caller signals after commit."""
        now = time.time()
        reason = ("私信准备意外中断，已保留来源与恢复进度" if interrupted
                  else "自动私信未交给发送队列，原稿已保留，需重新判断")
        row = db.execute(
            "INSERT INTO delivery_faults(account_id,character_id,channel,source_id,stage,state,reason,created_at,updated_at) "
            "VALUES(?,?,'messages',?,'handoff',?,?,?,?) ON CONFLICT(account_id,character_id,channel,source_id) "
            "WHERE closed_at IS NULL DO NOTHING RETURNING id",
            (draft["account_id"], draft["character_id"], str(draft["id"]),
             "waiting" if interrupted else "blocked", reason, now, now),
        ).fetchone()
        return row[0] if row else None

    def notify_committed(self, identity):
        if identity is not None:
            self._emit(identity)

    def interrupt(self, item, error, *, blocked_reason=None):
        """Handle queued private sends before the generic sender can discard them."""
        if item["channel"] != "messages":
            return False
        draft = self.store.one("SELECT * FROM dm_drafts WHERE id=?", (item["source_id"],))
        if not draft or draft["status"] in {
            "queued", "generating", "rejected", "invalidated", "skipped", "cancelled", "closed",
        }:
            return False
        if draft["status"] == "published":
            self.finish(item)
            return False
        now = time.time()
        status = getattr(error, "http_status", None)
        scope = (item["account_id"], item["character_id"], item["channel"], item["source_id"])
        if (draft["account_id"], draft["character_id"]) != scope[:2]:
            return False
        prior = latest_fault(self.store, draft)
        count = prior["occurrences"] if prior and prior["state"] == "waiting" else 0
        wake = None
        stage = "prepare"
        state = "blocked"
        reason = blocked_reason or "提交前中断，请核对原稿及授权"
        if isinstance(error, UnknownPublication) or draft["status"] in {"publishing", "publish_uncertain"}:
            stage, state, reason = "submit", "uncertain", "可能已提交，只核对原回执"
            wake = now + 60
        elif draft["status"] == "failed":
            stage, state, reason = "submit", "rejected", "提交未通过，保留原记录供查看"
        elif isinstance(error, (PlatformReadError, TimeoutError, ConnectionError, httpx.TransportError)):
            stage = "read"
            if getattr(error, "kind", None) == "permission" or status in (401, 403):
                reason = "提交前读取受阻，请检查账号和读取权限"
            elif getattr(error, "kind", "network") in ("network", "timeout", "temporary"):
                if count < 3:
                    wake = max(now + 60 * (2 ** count), getattr(error, "next_at", 0) or 0)
                    state, reason = "waiting", "提交前读取暂不可用，原任务等待恢复"
                else:
                    reason = "多次读取未恢复，自动发送已暂停"
            else:
                reason = "提交前无法核实会话，请检查来源"
        if status:
            reason += f"（HTTP {status}）"
        blocked = {"waiting": "wait", "uncertain": "reconciliation"}.get(state, "review")
        with self.store.db as db:
            # The original queue row must still be owned. An edit/withdrawal while
            # reading may already have replaced it with another authorization.
            if not db.execute(
                "UPDATE operation_send_queue SET wake_at=?,error=? WHERE channel=? AND source_id=? "
                "AND account_id=? AND character_id=? AND ready_at=? AND epoch=?",
                (wake or now, reason, item["channel"], item["source_id"], *scope[:2], item["ready_at"], item["epoch"]),
            ).rowcount:
                return True
            db.execute(
                "INSERT INTO operation_send_details VALUES(?,?,NULL,?) ON CONFLICT(channel,source_id) "
                "DO UPDATE SET blocked=excluded.blocked", (*scope[2:], blocked),
            )
            identity = db.execute(
                "INSERT INTO delivery_faults(account_id,character_id,channel,source_id,stage,state,http_status,"
                "reason,created_at,updated_at,wake_at) VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(account_id,character_id,channel,source_id) WHERE closed_at IS NULL DO UPDATE SET "
                "stage=excluded.stage,state=excluded.state,http_status=excluded.http_status,reason=excluded.reason,"
                "updated_at=excluded.updated_at,wake_at=excluded.wake_at,occurrences=occurrences+1,revision=revision+1 "
                "RETURNING id", (*scope, stage, state, status, reason, now, now, wake),
            ).fetchone()[0]
        self._emit(identity)
        return True

    def intake(self, account, character, *, failed):
        """The normal inbox sync reports transitions. No job polls health or letters."""
        if not account or not character:
            return
        now = time.time()
        with self.store.db as db:
            if failed:
                row = db.execute(
                    "INSERT INTO delivery_faults(account_id,character_id,channel,source_id,stage,state,"
                    "reason,created_at,updated_at) VALUES(?,?,'messages','inbox','sync','waiting',?,?,?) "
                    "ON CONFLICT(account_id,character_id,channel,source_id) WHERE closed_at IS NULL "
                    "DO UPDATE SET updated_at=excluded.updated_at,occurrences=occurrences+1,"
                    "revision=revision+CASE WHEN occurrences=2 THEN 1 ELSE 0 END "
                    "RETURNING id,occurrences",
                    (account, character, "私信收件同步未完成", now, now),
                ).fetchone()
                if row[1] not in (1, 3):
                    return
            else:
                row = db.execute(
                    "UPDATE delivery_faults SET closed_at=?,updated_at=?,revision=revision+1,"
                    "reason='收件已恢复',state='resolved' WHERE account_id=? AND character_id=? "
                    "AND channel='messages' AND source_id='inbox' AND closed_at IS NULL RETURNING id",
                    (now, now, account, character),
                ).fetchone()
        if row:
            self._emit(row[0])

    def finish(self, item):
        if item["channel"] != "messages":
            return
        draft = self.store.one("SELECT status FROM dm_drafts WHERE id=?", (item["source_id"],))
        if draft and draft["status"] == "published":
            self.resolve(item["account_id"], item["character_id"], item["source_id"])

    def withdraw(self, source, *, reason="原任务已撤下，未自动补发"):
        now = time.time()
        with self.store.db as db:
            row = db.execute(
                "UPDATE delivery_faults SET state='closed',reason=?,updated_at=?,"
                "closed_at=?,wake_at=NULL,revision=revision+1 WHERE channel='messages' AND source_id=? "
                "AND closed_at IS NULL AND state IN ('waiting','blocked','rejected') RETURNING id",
                (reason, now, now, str(source)),
            ).fetchone()
        if row:
            self._emit(row[0])

    def resolve(self, account, character, source):
        now = time.time()
        with self.store.db as db:
            row = db.execute(
                "UPDATE delivery_faults SET state='resolved',reason='已确认送达',updated_at=?,closed_at=?,"
                "wake_at=NULL,revision=revision+1 WHERE account_id=? AND character_id=? AND channel='messages' "
                "AND source_id=? AND closed_at IS NULL RETURNING id", (now, now, account, character, str(source)),
            ).fetchone()
        if row:
            self._emit(row[0])
