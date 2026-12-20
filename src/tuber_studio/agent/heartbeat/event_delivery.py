"""Durable per-consumer handoff. Delivery acknowledges work, never platform receipt."""

from __future__ import annotations

import inspect
import sqlite3
from uuid import uuid4
from weakref import finalize

from ...core.models import content_hash
from ...core.store import StoreConnection, dump


class ConsumerDeliveries:
    def __init__(self, state_store, clock, current_scope):
        self.clock = clock
        self.current_scope = current_scope
        self.store = getattr(state_store, "store", None)
        if self.store is None:
            self.store = StoreConnection(sqlite3.connect(":memory:"))
            finalize(self, self.store.close)
        self.store.db.executescript("""
            CREATE TABLE IF NOT EXISTS agent_event_deliveries(
                scope TEXT NOT NULL, identity TEXT NOT NULL, consumer TEXT NOT NULL,
                event TEXT, created_at REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                lease TEXT, due_at REAL NOT NULL DEFAULT 0, error TEXT, ack_at REAL,
                PRIMARY KEY(scope, identity, consumer)
            );
            CREATE INDEX IF NOT EXISTS agent_event_due ON agent_event_deliveries(scope, due_at, created_at)
                WHERE ack_at IS NULL;
        """)
        self.active = set()

    async def dispatch(self, scope, event, digest, consumers):
        if not consumers:
            return []
        identity = content_hash([event.source, event.kind, event.dedup_key, event.event_id, digest])
        scope_key = dump(scope)
        payload = event.model_dump_json()
        with self.store.db:
            self.store.db.executemany(
                "INSERT OR IGNORE INTO agent_event_deliveries(scope,identity,consumer,event,created_at) "
                "VALUES(?,?,?,?,?)",
                [(scope_key, identity, consumer, payload, self.clock()) for consumer in consumers],
            )
        errors = []
        for consumer, handler in consumers.items():
            if self.current_scope() != scope:
                break
            error = await self._deliver((scope_key, identity, consumer), handler, event.model_copy(deep=True))
            if error:
                errors.append(error)
        return errors

    async def retry(self, event_type, consumers_for, *, limit=128):
        scope = self.current_scope()
        rows = self.store.all(
            "SELECT scope,identity,consumer,event FROM agent_event_deliveries "
            "WHERE scope=? AND ack_at IS NULL AND due_at<=? ORDER BY due_at,created_at LIMIT ?",
            (dump(scope), self.clock(), limit),
        )
        errors = []
        for row in rows:
            if self.current_scope() != scope:
                break
            event = event_type.model_validate_json(row["event"])
            handler = consumers_for(event.kind).get(row["consumer"])
            key = (row["scope"], row["identity"], row["consumer"])
            if handler is None:
                # A disabled consumer retains its receipt and cannot starve active handlers.
                self.store.execute(
                    "UPDATE agent_event_deliveries SET due_at=? WHERE scope=? AND identity=? AND consumer=? "
                    "AND ack_at IS NULL AND due_at<=?", (self.clock() + 60, *key, self.clock()),
                )
                continue
            error = await self._deliver(key, handler, event)
            if error:
                errors.append(error)
        return errors

    async def _deliver(self, key, handler, event):
        if key in self.active:
            return None
        token = str(uuid4())
        claimed = self.store.execute(
            "UPDATE agent_event_deliveries SET lease=?,due_at=?,attempts=attempts+1 "
            "WHERE scope=? AND identity=? AND consumer=? AND ack_at IS NULL AND due_at<=?",
            (token, self.clock() + 300, *key, self.clock()),
        )
        if not claimed.rowcount:
            return None
        self.active.add(key)
        error = "interrupted"
        try:
            outcome = handler(event)
            if inspect.isawaitable(outcome):
                await outcome
            error = None
        except Exception as exc:
            error = type(exc).__name__
        finally:
            self.active.discard(key)
            # Keep only the deduplication receipt after a successful handoff.
            self.store.execute(
                "UPDATE agent_event_deliveries SET ack_at=?,error=?,event=CASE WHEN ? IS NULL THEN NULL ELSE event END,"
                "lease=NULL,due_at=? WHERE scope=? AND identity=? AND consumer=? AND lease=?",
                (None if error else self.clock(), error, error, self.clock(), *key, token),
            )
        return error
