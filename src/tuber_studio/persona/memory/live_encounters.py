"""Cross-session ordinary live viewer familiarity, long-absence fading, and verified shared experiences."""

from __future__ import annotations

import json
import time
from typing import Any

from ...core.store import dump
from ..runtime.models import FSMRules, RelationshipAxes, RelationshipState, RelationshipTier, SemanticEvent
from ..runtime.reducer import _evaluate_tier_transition, admit_verified_interaction, apply_semantic_event

IMPRESSION_FADE_GRACE_SECONDS = 14 * 86400.0
IMPRESSION_FADE_HALF_LIFE_SECONDS = 30 * 86400.0
IMPRESSION_FAMILIARITY_PER_SESSION = 0.14
IMPRESSION_FAMILIARITY_CAP = 0.65
IMPRESSION_TRUST_WARM_PER_SESSION = 0.09
IMPRESSION_TRUST_LIGHT_PER_SESSION = 0.06
IMPRESSION_TRUST_CAP = 0.68
MAX_TRACKED_SESSIONS = 32
MAX_SHARED_EXPERIENCES = 8


def is_memory_enabled(
    store: Any,
    account_id: str,
    character_id: str,
    *,
    private_owner: str | None = None,
) -> bool:
    """Mirror DailyMemoryRepository.preference enabled semantics without cross-module coupling."""
    if store is None or not character_id:
        return True
    acct = str(account_id or "")
    legacy = store.get(f"memory_preference:{acct}:{character_id}", {"enabled": True})
    legacy_enabled = bool(legacy.get("enabled", True)) if isinstance(legacy, dict) else True
    if not legacy_enabled:
        return False
    if not private_owner:
        disabled = store.one(
            "SELECT 1 FROM kv WHERE key GLOB 'owner_memory_preference:*' "
            "AND substr(key,-length(?))=? AND json_extract(value,'$.enabled')=0 LIMIT 1",
            (f":{character_id}", f":{character_id}"),
        )
        return disabled is None
    principal = store.get(f"owner_memory_preference:{private_owner}:{character_id}", {"enabled": True})
    principal_enabled = bool(principal.get("enabled", True)) if isinstance(principal, dict) else True
    return principal_enabled and legacy_enabled


def compute_fade_factor(
    elapsed_seconds: float,
    *,
    grace_seconds: float = IMPRESSION_FADE_GRACE_SECONDS,
    half_life_seconds: float = IMPRESSION_FADE_HALF_LIFE_SECONDS,
) -> float:
    """Return exponential familiarity retention factor in (0, 1] after the grace window."""
    elapsed = max(0.0, float(elapsed_seconds))
    if elapsed <= grace_seconds or half_life_seconds <= 0:
        return 1.0
    return float(0.5 ** ((elapsed - grace_seconds) / half_life_seconds))


def familiarity_band(effective_familiarity: float, *, faded: bool = False, distinct_sessions: int = 0) -> str:
    """Map continuous familiarity into discrete, prompt-safe bands (no raw floats)."""
    if effective_familiarity >= 0.40:
        return "familiar"
    if effective_familiarity >= 0.14:
        return "emerging"
    if faded and distinct_sessions >= 2:
        return "faded"
    return "unfamiliar"


class LiveEncounterStore:
    """SQLite-backed cross-session ordinary live impression store with decay and forget support."""

    def __init__(self, store: Any) -> None:
        self.store = store
        store.execute(
            "CREATE TABLE IF NOT EXISTS live_viewer_impressions("
            "account_id TEXT NOT NULL,"
            "character_id TEXT NOT NULL,"
            "platform TEXT NOT NULL,"
            "platform_user_id TEXT NOT NULL,"
            "data TEXT NOT NULL,"
            "updated_at REAL NOT NULL,"
            "PRIMARY KEY(account_id, character_id, platform, platform_user_id))"
        )

    def _load(self, account_id: str, character_id: str, platform: str, uid: str) -> dict[str, Any]:
        if not account_id or not character_id or not platform or not uid:
            return {}
        row = self.store.one(
            "SELECT data FROM live_viewer_impressions "
            "WHERE account_id=? AND character_id=? AND platform=? AND platform_user_id=?",
            (str(account_id), str(character_id), str(platform), str(uid)),
        )
        if not row or not row.get("data"):
            return {}
        try:
            loaded = json.loads(row["data"])
            return loaded if isinstance(loaded, dict) else {}
        except ValueError:
            return {}

    def _save(self, account_id: str, character_id: str, platform: str, uid: str, data: dict[str, Any], now: float) -> None:
        self.store.db.execute(
            "INSERT OR REPLACE INTO live_viewer_impressions VALUES(?,?,?,?,?,?)",
            (str(account_id), str(character_id), str(platform), str(uid), dump(data), float(now)),
        )

    def forget(self, account_id: str, character_id: str, platform: str, uid: str) -> None:
        """Delete all cross-session live impressions and shared experiences for one viewer."""
        if not character_id or not platform or not uid:
            return
        with self.store.db:
            if account_id:
                self.store.db.execute(
                    "DELETE FROM live_viewer_impressions "
                    "WHERE account_id=? AND character_id=? AND platform=? AND platform_user_id=?",
                    (str(account_id), str(character_id), str(platform), str(uid)),
                )
            else:
                self.store.db.execute(
                    "DELETE FROM live_viewer_impressions "
                    "WHERE character_id=? AND platform=? AND platform_user_id=?",
                    (str(character_id), str(platform), str(uid)),
                )

    def record_encounter(
        self,
        *,
        account_id: str,
        character_id: str,
        platform: str,
        uid: str,
        session_id: str,
        now: float,
        sentiment_kind: str = "light",
        memory_enabled: bool = True,
    ) -> dict[str, Any]:
        """Accumulate cross-session familiarity at most once per distinct live session."""
        if not memory_enabled or not account_id or not character_id or not platform or not uid or not session_id:
            return {}
        if sentiment_kind == "negative":
            return self.read_impression(account_id, character_id, platform, uid, now=now, memory_enabled=True)

        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            existing = self._load(account_id, character_id, platform, uid)
            seen_sessions = [str(s) for s in (existing.get("session_ids") or ()) if str(s)]
            distinct_sessions = int(existing.get("distinct_sessions") or len(seen_sessions))
            raw_fam = float(existing.get("familiarity") or 0.0)
            raw_trust = float(existing.get("trust") or 0.0)
            last_seen = float(existing.get("last_seen_at") or now)
            experiences = list(existing.get("shared_experiences") or ())

            if session_id not in seen_sessions:
                if distinct_sessions > 0:
                    factor = compute_fade_factor(now - last_seen)
                    raw_fam = round(raw_fam * factor, 4)
                    raw_trust = round(raw_trust * factor, 4)
                    trust_step = (
                        IMPRESSION_TRUST_WARM_PER_SESSION
                        if sentiment_kind == "warm"
                        else IMPRESSION_TRUST_LIGHT_PER_SESSION
                    )
                    raw_fam = round(min(IMPRESSION_FAMILIARITY_CAP, raw_fam + IMPRESSION_FAMILIARITY_PER_SESSION), 4)
                    raw_trust = round(min(IMPRESSION_TRUST_CAP, raw_trust + trust_step), 4)
                seen_sessions.append(str(session_id))
                if len(seen_sessions) > MAX_TRACKED_SESSIONS:
                    seen_sessions = seen_sessions[-MAX_TRACKED_SESSIONS:]
                distinct_sessions += 1

            updated = {
                "session_ids": seen_sessions,
                "distinct_sessions": distinct_sessions,
                "familiarity": raw_fam,
                "trust": raw_trust,
                "last_session_id": str(session_id),
                "last_seen_at": float(now),
                "shared_experiences": experiences[-MAX_SHARED_EXPERIENCES:],
            }
            self._save(account_id, character_id, platform, uid, updated, now)

        return self.read_impression(account_id, character_id, platform, uid, now=now, memory_enabled=True)

    def record_shared_experience(
        self,
        *,
        account_id: str,
        character_id: str,
        platform: str,
        uid: str,
        session_id: str,
        source_id: str,
        kind: str,
        summary: str,
        now: float,
        memory_enabled: bool = True,
    ) -> dict[str, Any]:
        """Persist a meaningful, verifiable public shared experience that survives familiarity fading."""
        clean_summary = " ".join(str(summary or "").split()).strip()[:160]
        clean_source = str(source_id or "").strip()[:120]
        if (
            not memory_enabled
            or not account_id
            or not character_id
            or not platform
            or not uid
            or not clean_summary
            or not clean_source
        ):
            return {}
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            existing = self._load(account_id, character_id, platform, uid)
            seen_sessions = [str(s) for s in (existing.get("session_ids") or ()) if str(s)]
            distinct_sessions = int(existing.get("distinct_sessions") or len(seen_sessions))
            if session_id and session_id not in seen_sessions:
                seen_sessions.append(str(session_id))
                seen_sessions = seen_sessions[-MAX_TRACKED_SESSIONS:]
                distinct_sessions += 1
            experiences = [
                item for item in (existing.get("shared_experiences") or ())
                if isinstance(item, dict)
            ]
            if not any(item.get("source_id") == clean_source for item in experiences):
                experiences.append(
                    {
                        "source_id": clean_source,
                        "session_id": str(session_id or ""),
                        "kind": str(kind or "shared_moment")[:48],
                        "summary": clean_summary,
                        "at": float(now),
                    }
                )
            updated = {
                "session_ids": seen_sessions,
                "distinct_sessions": distinct_sessions,
                "familiarity": float(existing.get("familiarity") or 0.0),
                "trust": float(existing.get("trust") or 0.0),
                "last_session_id": str(session_id or existing.get("last_session_id") or ""),
                "last_seen_at": float(now),
                "shared_experiences": experiences[-MAX_SHARED_EXPERIENCES:],
            }
            self._save(account_id, character_id, platform, uid, updated, now)
        return self.read_impression(account_id, character_id, platform, uid, now=now, memory_enabled=True)

    def read_impression(
        self,
        account_id: str,
        character_id: str,
        platform: str,
        uid: str,
        *,
        now: float | None = None,
        memory_enabled: bool = True,
    ) -> dict[str, Any]:
        """Read current cross-session ordinary impression with read-time long-absence fading."""
        if not memory_enabled or not account_id or not character_id or not platform or not uid:
            return {}
        data = self._load(account_id, character_id, platform, uid)
        if not data:
            return {}
        current = float(time.time() if now is None else now)
        last_seen = float(data.get("last_seen_at") or current)
        elapsed = max(0.0, current - last_seen)
        factor = compute_fade_factor(elapsed)
        raw_fam = float(data.get("familiarity") or 0.0)
        raw_trust = float(data.get("trust") or 0.0)
        eff_fam = round(raw_fam * factor, 4)
        eff_trust = round(raw_trust * factor, 4)
        distinct_sessions = int(data.get("distinct_sessions") or 0)
        faded = elapsed > IMPRESSION_FADE_GRACE_SECONDS and factor < 0.75 and raw_fam > 0.0
        experiences = [
            {
                "source_id": str(item.get("source_id") or ""),
                "session_id": str(item.get("session_id") or ""),
                "kind": str(item.get("kind") or ""),
                "summary": str(item.get("summary") or ""),
                "at": float(item.get("at") or 0.0),
            }
            for item in (data.get("shared_experiences") or ())
            if isinstance(item, dict) and item.get("summary")
        ]
        return {
            "distinct_sessions": distinct_sessions,
            "effective_familiarity": eff_fam,
            "effective_trust": eff_trust,
            "raw_familiarity": raw_fam,
            "faded": faded,
            "band": familiarity_band(eff_fam, faded=faded, distinct_sessions=distinct_sessions),
            "last_seen_at": last_seen,
            "elapsed_seconds": round(elapsed, 1),
            "shared_experiences": experiences,
        }

    def to_relationship_state(
        self,
        impression: dict[str, Any],
        rules: FSMRules,
        *,
        actor_key: str,
        now: float,
    ) -> RelationshipState | None:
        """Convert a cross-session ordinary impression into a bounded RelationshipState."""
        if not impression:
            return None
        distinct_sessions = int(impression.get("distinct_sessions") or 0)
        eff_fam = float(impression.get("effective_familiarity") or 0.0)
        eff_trust = float(impression.get("effective_trust") or 0.0)
        if distinct_sessions <= 1 and eff_fam <= 0.0 and eff_trust <= 0.0:
            return None
        axes = RelationshipAxes(
            trust=eff_trust,
            familiarity=eff_fam,
            friction=0.0,
        )
        tier: RelationshipTier = _evaluate_tier_transition("STRANGER", axes, distinct_sessions, rules)
        return RelationshipState(
            schema_version=2,
            actor_key=actor_key,
            tier=tier,
            axes=axes,
            verified_sessions=distinct_sessions,
            updated_at=float(impression.get("last_seen_at") or now),
        )


def observe_live_durable(
    relationships: Any,
    account_id: str,
    character_id: str,
    user_id: int,
    source_id: str,
    text_hash: str,
    record: dict[str, Any],
    now: float,
    ev: SemanticEvent | None,
    signal_delta: int,
    *,
    actor_key: str = "default",
) -> dict[str, Any]:
    """Commit admitted live interaction receipts into durable account_relations."""
    where, values = relationships._scope(account_id, character_id, user_id)
    store = relationships.store
    rules = relationships._rules
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        data = relationships._data(account_id, character_id, user_id)
        if data.get("personalization_enabled") is False:
            return {}
        rows = store.all(
            f"SELECT created_at,source_id,content_hash,delta FROM account_relation_events WHERE {where}"
            " AND created_at>?",
            (*values, now - 86400),
        )
        live_recent = [item for item in record["recent"] if now - item[0] < 86400]
        store.db.execute(
            f"DELETE FROM account_relation_events WHERE {where} AND source_id LIKE 'live:%' AND created_at<=?",
            (*values, now - 86400),
        )
        base_state = relationships._state_from_data(data, actor_key=actor_key)
        seen_sources = {r["source_id"] for r in rows}
        seen_hashes = {r["content_hash"] for r in rows}
        state = base_state
        for at, old_source, old_hash, old_delta, old_ev in live_recent:
            if old_source not in seen_sources and old_hash not in seen_hashes and old_ev is not None:
                state = admit_verified_interaction(state, rules, at)
                state = apply_semantic_event(state, old_ev, rules, at)
                seen_sources.add(old_source)
                seen_hashes.add(old_hash)
        applied = False
        if ev is not None and source_id not in seen_sources and text_hash not in seen_hashes:
            new_state = apply_semantic_event(state, ev, rules, now)
            if new_state != state:
                state = admit_verified_interaction(new_state, rules, now)
                applied = True
        store.db.executemany(
            "INSERT OR IGNORE INTO account_relation_events VALUES(?,?,?,?,?,?,?)",
            ((*values, old_source, old_hash, old_delta, at) for at, old_source, old_hash, old_delta, _ in live_recent),
        )
        if applied:
            store.db.execute(
                "INSERT OR IGNORE INTO account_relation_events VALUES(?,?,?,?,?,?,?)",
                (*values, source_id, text_hash, signal_delta, now),
            )
        if state != base_state or "schema_version" not in data:
            updated = relationships._dump_state(data, state)
            updated["updated_at"] = now
            store.db.execute(
                "INSERT OR REPLACE INTO account_relations VALUES(?,?,?,?)",
                (*values, dump(updated)),
            )
            data = updated
    return relationships._view_from_state(state, data)
