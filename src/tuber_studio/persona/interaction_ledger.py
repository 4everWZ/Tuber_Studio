"""Private persistence boundary for social decisions. Never join to chat transcripts."""

import re
import time
from contextlib import contextmanager

from ..core.interaction import InteractionRecord
from ..core.models import InteractionSignals, content_hash


def _key(*parts):
    return content_hash([str(part or "") for part in parts])


def public_proposal(store, decision, body, *, account, character):
    """Read within a caller's transaction, never initializing schema or committing it."""
    # Delivery recovery can run before the first new decision on a reopened Store.
    if decision and (getattr(store, "_interaction_ready", False) or store.one(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='interaction_proposals'"
    )):
        row = store.one(
            "SELECT p.summary FROM interaction_proposals p JOIN interaction_decisions d ON d.id=p.id "
            "WHERE p.id=? AND p.body_key=? AND d.owner=?",
            (decision, content_hash(body.strip()), _key(account, character)),
        )
        if row:
            return InteractionSignals.model_validate_json(row["summary"])
    return InteractionSignals()


class DecisionLedger:
    @contextmanager
    def transaction(self, *, write=True):
        if self.store is None:
            yield None
            return
        with self.store._lock:
            db = self.store.db
            if db.in_transaction or not write:
                yield db
            else:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    yield db

    def __init__(self, store):
        self.store = store
        if store is not None and not getattr(store, "_interaction_ready", False):
            with self.transaction() as db:
                db.execute("""CREATE TABLE IF NOT EXISTS interaction_decisions(
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, channel TEXT NOT NULL,
                    pair TEXT NOT NULL, topic TEXT NOT NULL, incoming TEXT NOT NULL,
                    action TEXT NOT NULL, reason TEXT NOT NULL, pending INTEGER NOT NULL,
                    reopened INTEGER NOT NULL, at REAL NOT NULL,
                    due INTEGER NOT NULL, settles INTEGER NOT NULL)""")
                db.execute(
                    "CREATE INDEX IF NOT EXISTS interaction_topic ON interaction_decisions(pair,topic,at)"
                )
                db.execute("CREATE INDEX IF NOT EXISTS interaction_owner ON interaction_decisions(owner,at)")
                db.execute(
                    "CREATE INDEX IF NOT EXISTS interaction_open ON interaction_decisions(pair,topic) WHERE due=1"
                )
                db.execute("""CREATE TABLE IF NOT EXISTS interaction_proposals(
                    id TEXT PRIMARY KEY,body_key TEXT NOT NULL,summary TEXT NOT NULL)""")
                db.execute("""CREATE TABLE IF NOT EXISTS interaction_styles(
                    id TEXT PRIMARY KEY,owner TEXT NOT NULL,at REAL NOT NULL,
                    question INTEGER, analogy INTEGER, callback INTEGER, mention INTEGER)""")
                db.execute(
                    "CREATE INDEX IF NOT EXISTS interaction_style_owner ON interaction_styles(owner,at)"
                )
            store._interaction_ready = True

    def records(self, account, character, limit=40):
        if self.store is None:
            return []
        rows = self.store.all(
            """SELECT channel,action,reason,pending,reopened,at FROM interaction_decisions
            WHERE owner=? ORDER BY at DESC,rowid DESC LIMIT ?""",
            (_key(account, character), limit),
        )
        return [InteractionRecord.model_validate(row) for row in rows]

    def last(self, pair, topic=""):
        if self.store is None:
            return {}
        predicate = " AND topic=?" if topic else ""
        return (
            self.store.one(
                "SELECT topic,incoming,action,pending FROM interaction_decisions WHERE pair=?"
                + predicate
                + " ORDER BY at DESC,rowid DESC LIMIT 1",
                (pair, topic) if topic else (pair,),
            )
            or {}
        )

    def has_pending(self, pair, topic=""):
        if self.store is None:
            return False
        return (
            self.store.one(
                "SELECT 1 FROM interaction_decisions WHERE pair=? AND due=1"
                + (" AND topic=?" if topic else "")
                + " LIMIT 1",
                (pair, topic) if topic else (pair,),
            )
            is not None
        )

    def confirm(self, identity, public_body=""):
        """Close only the matching turn or a resolved topic, never later work."""
        if not identity or self.store is None:
            return
        with self.transaction() as db:
            db.execute(
                """UPDATE interaction_decisions AS owed SET due=0 WHERE due=1
            AND EXISTS (SELECT 1 FROM interaction_decisions AS delivered
            WHERE delivered.id=? AND delivered.pair=owed.pair AND delivered.topic=owed.topic
            AND ((delivered.settles=1 AND delivered.id=owed.id)
              OR (delivered.settles=2 AND owed.rowid<=delivered.rowid)))""",
                (identity,),
            )

            if public_body:
                # Only coarse, closed features of verified public speech can cross channels.
                # Do not retain a phrase, model-generated label, topic or participant here.
                db.execute(
                    """INSERT OR IGNORE INTO interaction_styles
                    SELECT id,owner,?,?,?,?,? FROM interaction_decisions WHERE id=?""",
                    (
                        time.time(),
                        int(public_body.rstrip().endswith(("?", "？"))),
                        int(bool(re.search(r"像是|好比|就像|简直是|仿佛", public_body))),
                        int(bool(re.search(r"下次|上次|还记得|又是", public_body))),
                        int("@" in public_body),
                        identity,
                    ),
                )

    def habits(self, account, character):
        if not account or not character or self.store is None:
            return {}
        row = self.store.one(
            """SELECT count(*) AS sample, sum(question) AS question_ending,
            sum(analogy) AS analogy, sum(callback) AS callback, sum(mention) AS mention
            FROM (SELECT * FROM interaction_styles WHERE owner=? ORDER BY at DESC LIMIT 24)""",
            (_key(account, character),),
        )
        return row if row["sample"] else {}

    def exists(self, identity):
        return self.store.one("SELECT 1 FROM interaction_decisions WHERE id=?", (identity,))

    def record(
        self, result, account, character, channel, pair, topic, incoming, due, settles, public_body, signal
    ):
        self.store.db.execute(
            """INSERT INTO interaction_decisions(id,owner,channel,pair,topic,incoming,action,reason,
            pending,reopened,at,due,settles) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                result.id,
                _key(account, character),
                channel,
                pair,
                topic,
                incoming,
                result.action,
                result.reason,
                int(result.pending),
                int(result.reopened),
                time.time(),
                int(due),
                settles,
            ),
        )
        if public_body:
            self.store.db.execute(
                "INSERT OR REPLACE INTO interaction_proposals VALUES(?,?,?)",
                (
                    result.id,
                    content_hash(public_body.strip()),
                    signal.model_dump_json(
                        include={"contribution", "evidence", "expression_pattern", "novelty", "question",
                                 "pending", "resolved", "emotion_changed"}
                    ),
                ),
            )
