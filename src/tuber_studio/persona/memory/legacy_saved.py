"""Explicit import of legacy memories, without expanding their source audience."""

from __future__ import annotations

import json
import time

from .daily.models import contains_memory_credential
from .live_receipts import private_live_grounded_sql
from .sources import has_table


def migrate_legacy_memories(store, *, unified: UnifiedMemoryStore | None = None) -> int:
    """Explicit one-time idempotent migration from legacy tables into `memories` (legacy tables remain read-only)."""
    from .unified import UnifiedMemoryStore

    state = store.get("unified_memories_migrated_v1")
    if isinstance(state, dict) and state.get("version") == 1:
        return 0
    target = unified or UnifiedMemoryStore(store)
    migrated = 0
    if has_table(store.db, "daily_highlights"):
        cols = {row[1] for row in store.db.execute("PRAGMA table_info(daily_highlights)")}
        evidence_col = "source_evidence" if "source_evidence" in cols else "NULL AS source_evidence"
        source_ref_col = "source_ref" if "source_ref" in cols else "'' AS source_ref"
        rows = store.all(
            f"SELECT id, character_id, category, headline, {source_ref_col}, quote, anecdote, tags, {evidence_col} "
            "FROM daily_highlights WHERE status='active' ORDER BY id"
        )
        for row in rows:
            raw_text = (row.get("anecdote") or row.get("quote") or row.get("headline") or "").strip()
            if not raw_text or contains_memory_credential(raw_text):
                continue
            ref = row.get("source_ref") or ""
            ev = {}
            if row.get("source_evidence"):
                try:
                    parsed = json.loads(row["source_evidence"])
                    if isinstance(parsed, dict):
                        ev = parsed
                except (TypeError, ValueError):
                    pass
            is_public = (
                row.get("category") == "public_incident"
                or ref.startswith(("operator-public:", "system:downtime:"))
                or ev.get("memory_kind") == "experience"
                or ev.get("kind") in {"viewer", "live"}
            )
            scope = "public" if is_public else "owner"
            try:
                tags = json.loads(row.get("tags") or "[]")
            except (TypeError, ValueError):
                tags = []
            try:
                key = f"mig:dh:{row['id']}"
                target.add_memory(
                    raw_text,
                    scope=scope,
                    character_id=row.get("character_id") or "",
                    source="legacy_daily_highlights",
                    tags=tags if isinstance(tags, list) else [],
                    memory_id=key,
                    source_key=key,
                )
                migrated += 1
            except ValueError:
                continue
    if has_table(store.db, "grounded_memory"):
        private_source_filter = ""
        if has_table(store.db, "events"):
            private_source_filter = f" AND NOT ({private_live_grounded_sql('scope', 'event_id')}) "
        rows = store.all(
            "SELECT id, scope, character_id, text, kind, fictional "
            "FROM grounded_memory WHERE fictional=0 AND scope NOT GLOB 'dm:*'" + private_source_filter + " ORDER BY id"
        )
        for row in rows:
            raw_text = (row.get("text") or "").strip()
            if not raw_text or contains_memory_credential(raw_text):
                continue
            if row.get("kind") not in {"operator_note", "viewer_message"}:
                continue
            scope = "owner" if str(row.get("scope") or "").startswith("operator:") else "public"
            try:
                key = f"mig:gm:{row['id']}"
                target.add_memory(
                    raw_text,
                    scope=scope,
                    character_id=row.get("character_id") or "",
                    source="legacy_grounded_memory",
                    memory_id=key,
                    source_key=key,
                )
                migrated += 1
            except ValueError:
                continue
    store.set("unified_memories_migrated_v1", {"version": 1, "migrated_at": time.time(), "count": migrated})
    return migrated

