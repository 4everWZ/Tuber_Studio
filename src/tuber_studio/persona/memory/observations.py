"""L2 observation ledger, persistent observation policy, and anti-filler saliency gate."""

from __future__ import annotations

import ipaddress
import json
import re
import sqlite3
import time
from collections.abc import Iterable, Sequence
from typing import Any, Literal
from uuid import uuid4

from pydantic import Field

from ...core.models import StrictModel
from ...core.observations import (
    DESKTOP_OBSERVATION_ID_PREFIX,
    DESKTOP_PERCEPTION,
    ObservationItem,
    ObservationKind,
    is_desktop_observation,
    valid_desktop_scope,
)
from .daily.models import contains_memory_credential

OBSERVATION_POLICY_KEY = "persona_observation_policy"

_TAILNET_IPV4 = ipaddress.ip_network("100.64.0.0/10")
_IPV4_RE = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
_BEARER_OR_SK_RE = re.compile(r"(?i)(?:\bBearer\s+[A-Za-z0-9._\-+/=]{6,}|\bsk-[A-Za-z0-9_-]{8,})")
_TAILNET_HOST_OR_V6_RE = re.compile(r"(?i)(?:\b[a-z0-9][a-z0-9._-]+\.ts\.net\b|\bfd7a:115c:a1e0:[0-9a-f:]+)")

_DIGEST_KIND_PRIORITY: dict[str, int] = {
    "system_evolution": 5,
    "own_post_followup": 4,
    "watched_video_highlight": 3,
    "official_release": 2,
    "operator_drop": 1,
    "fictional_story": 0,
}


class ObservationPolicy(StrictModel):
    """Persistent persona observation collection and proactive surfacing settings."""

    enabled: bool = True
    ai_feeds_enabled: bool = True
    ai_feeds_poll_hours: int = Field(default=6, ge=1, le=168)
    system_evolution_enabled: bool = True
    own_post_followup_enabled: bool = True
    daily_digest_illustration_enabled: bool = True
    proactive_min_relevance: float = Field(default=0.72, ge=0.0, le=1.0)


def observation_policy(store: Any) -> ObservationPolicy:
    """Return persistent ObservationPolicy from store KV, falling back to defaults."""
    if store is None or not callable(getattr(store, "get", None)):
        return ObservationPolicy()
    raw = store.get(OBSERVATION_POLICY_KEY)
    if not isinstance(raw, dict):
        return ObservationPolicy()
    try:
        return ObservationPolicy.model_validate(raw)
    except Exception:
        return ObservationPolicy()


def save_observation_policy(store: Any, patch: dict[str, Any] | ObservationPolicy) -> ObservationPolicy:
    """Merge, validate, and persist ObservationPolicy into store KV."""
    if store is None or not callable(getattr(store, "set", None)):
        raise ValueError("当前存储不支持保存观察策略")
    current = observation_policy(store).model_dump()
    if isinstance(patch, ObservationPolicy):
        updates = patch.model_dump()
    elif isinstance(patch, dict):
        updates = dict(patch)
    else:
        raise ValueError("观察策略更新参数必须为字典或 ObservationPolicy")
    validated = ObservationPolicy.model_validate(current | updates)
    store.set(OBSERVATION_POLICY_KEY, validated.model_dump())
    return validated


def _contains_non_public_ip(text: str) -> bool:
    for match in _IPV4_RE.finditer(text or ""):
        try:
            addr = ipaddress.ip_address(match.group(0))
        except ValueError:
            continue
        if (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_reserved
            or addr.is_unspecified
            or not addr.is_global
            or addr in _TAILNET_IPV4
        ):
            return True
    return False


def assert_safe_observation_text(text: str, *, field_name: str = "content") -> None:
    """Reject credentials, Bearer/sk- tokens, private/tailnet IPs, or tailnet hostnames."""
    value = str(text or "")
    if not value:
        return
    if contains_memory_credential(value) or _BEARER_OR_SK_RE.search(value):
        raise ValueError(f"观察记录 {field_name} 不能包含凭据或密钥")
    if _contains_non_public_ip(value) or _TAILNET_HOST_OR_V6_RE.search(value):
        raise ValueError(f"观察记录 {field_name} 不能包含私网或 Tailnet 地址")


def _scan_evidence_value(value: Any, path: str = "evidence") -> None:
    if isinstance(value, str):
        assert_safe_observation_text(value, field_name=path)
    elif isinstance(value, dict):
        for key, child in value.items():
            assert_safe_observation_text(str(key), field_name=f"{path}.{key}")
            _scan_evidence_value(child, path=f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for idx, child in enumerate(value):
            _scan_evidence_value(child, path=f"{path}[{idx}]")


def _validate_item_contract(item: ObservationItem | dict[str, Any]) -> ObservationItem:
    parsed = item if isinstance(item, ObservationItem) else ObservationItem.model_validate(item)
    if is_desktop_observation(parsed):
        parsed.validate_desktop_perception()
    elif parsed.dedup_key.startswith(DESKTOP_OBSERVATION_ID_PREFIX):
        raise ValueError("普通观察不能使用桌面观察的去重键")
    if parsed.kind == "fictional_story" and not parsed.fictional:
        raise ValueError("kind='fictional_story' must set fictional=True")
    if parsed.kind != "fictional_story" and parsed.fictional:
        raise ValueError("fictional=True is forbidden when kind != 'fictional_story'")
    assert_safe_observation_text(parsed.title, field_name="title")
    assert_safe_observation_text(parsed.plain_fact, field_name="plain_fact")
    assert_safe_observation_text(parsed.dedup_key, field_name="dedup_key")
    for tag in parsed.tags:
        assert_safe_observation_text(tag, field_name="tags")
    _scan_evidence_value(parsed.evidence)
    return parsed


def _item_attr(item: ObservationItem | dict[str, Any], name: str, default: Any = None) -> Any:
    if isinstance(item, ObservationItem):
        return getattr(item, name, default)
    return item.get(name, default)


class ObservationLedger:
    """SQLite-backed observation ledger with scope separation, dedup, cursors, and snapshots."""

    def __init__(self, store: Any) -> None:
        if store is None or getattr(store, "db", None) is None:
            raise ValueError("ObservationLedger requires a Store with an active SQLite db")
        self.store = store
        with store.db:
            store.db.executescript(
                """
                CREATE TABLE IF NOT EXISTS observation_items(
                    id TEXT PRIMARY KEY,
                    source_plugin_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    fictional INTEGER NOT NULL DEFAULT 0,
                    title TEXT NOT NULL,
                    plain_fact TEXT NOT NULL,
                    evidence_json TEXT NOT NULL DEFAULT '{}',
                    self_relevance REAL NOT NULL DEFAULT 0.0,
                    novelty REAL NOT NULL DEFAULT 0.0,
                    surface_policy TEXT NOT NULL DEFAULT 'silent_store',
                    dedup_key TEXT NOT NULL,
                    occurred_at REAL NOT NULL,
                    observed_at REAL NOT NULL,
                    character_id TEXT NOT NULL DEFAULT '',
                    account_id TEXT NOT NULL DEFAULT '',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    archived INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(character_id, account_id, dedup_key)
                );
                CREATE INDEX IF NOT EXISTS idx_observation_items_public
                    ON observation_items(scope, archived, fictional, observed_at DESC);
                CREATE INDEX IF NOT EXISTS idx_observation_items_owner
                    ON observation_items(character_id, account_id, archived, observed_at DESC);
                CREATE TABLE IF NOT EXISTS observation_cursors(
                    plugin_id TEXT NOT NULL,
                    scope_key TEXT NOT NULL,
                    cursor_json TEXT NOT NULL DEFAULT '{}',
                    updated_at REAL NOT NULL,
                    PRIMARY KEY(plugin_id, scope_key)
                );
                CREATE TABLE IF NOT EXISTS system_evolution_snapshots(
                    scope_key TEXT PRIMARY KEY,
                    snapshot_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )

    @staticmethod
    def _decode_row(row: dict[str, Any]) -> dict[str, Any]:
        try:
            evidence = json.loads(row.get("evidence_json") or "{}")
            if not isinstance(evidence, dict):
                evidence = {}
        except (TypeError, ValueError):
            evidence = {}
        try:
            tags = json.loads(row.get("tags_json") or "[]")
            if not isinstance(tags, list):
                tags = []
        except (TypeError, ValueError):
            tags = []
        return {
            "id": str(row["id"]),
            "source_plugin_id": str(row["source_plugin_id"]),
            "kind": str(row["kind"]),
            "scope": str(row["scope"]),
            "fictional": bool(row["fictional"]),
            "title": str(row["title"]),
            "plain_fact": str(row["plain_fact"]),
            "evidence": evidence,
            "self_relevance": float(row["self_relevance"]),
            "novelty": float(row["novelty"]),
            "surface_policy": str(row["surface_policy"]),
            "dedup_key": str(row["dedup_key"]),
            "occurred_at": float(row["occurred_at"]),
            "observed_at": float(row["observed_at"]),
            "character_id": str(row["character_id"] or ""),
            "account_id": str(row["account_id"] or ""),
            "tags": [str(tag) for tag in tags if str(tag).strip()],
            "archived": bool(row["archived"]),
        }

    def record(self, item: ObservationItem | dict[str, Any]) -> dict[str, Any]:
        """Validate, sanitize, and idempotently insert an ObservationItem into SQLite."""
        parsed = _validate_item_contract(item)
        item_id = parsed.id.strip() or f"obs:{uuid4().hex[:16]}"
        existing = self.store.one(
            "SELECT * FROM observation_items WHERE character_id=? AND account_id=? AND dedup_key=?",
            (parsed.character_id, parsed.account_id, parsed.dedup_key),
        )
        if existing is not None:
            return {"inserted": False, "item": self._decode_row(existing)}

        evidence_json = json.dumps(parsed.evidence, ensure_ascii=False, sort_keys=True)
        tags_json = json.dumps(list(parsed.tags), ensure_ascii=False)
        try:
            self.store.execute(
                "INSERT INTO observation_items("
                "id, source_plugin_id, kind, scope, fictional, title, plain_fact, "
                "evidence_json, self_relevance, novelty, surface_policy, dedup_key, "
                "occurred_at, observed_at, character_id, account_id, tags_json, archived"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)",
                (
                    item_id,
                    parsed.source_plugin_id,
                    parsed.kind,
                    parsed.scope,
                    int(parsed.fictional),
                    parsed.title,
                    parsed.plain_fact,
                    evidence_json,
                    float(parsed.self_relevance),
                    float(parsed.novelty),
                    parsed.surface_policy,
                    parsed.dedup_key,
                    float(parsed.occurred_at),
                    float(parsed.observed_at),
                    parsed.character_id,
                    parsed.account_id,
                    tags_json,
                ),
            )
        except sqlite3.IntegrityError:
            dup = self.store.one(
                "SELECT * FROM observation_items WHERE character_id=? AND account_id=? AND dedup_key=?",
                (parsed.character_id, parsed.account_id, parsed.dedup_key),
            )
            if dup is not None:
                return {"inserted": False, "item": self._decode_row(dup)}
            raise

        saved = self.store.one("SELECT * FROM observation_items WHERE id=?", (item_id,))
        assert saved is not None
        return {"inserted": True, "item": self._decode_row(saved)}

    def record_desktop(self, item: ObservationItem) -> bool | None:
        """Return insert/retry status, or None for a UUID already bound to a different event."""
        item.validate_desktop_perception()
        try:
            result = self.record(item)
        except sqlite3.IntegrityError:
            if self.store.one("SELECT 1 FROM observation_items WHERE id=?", (item.id,)) is not None:
                return None
            raise
        saved = result["item"]
        if (
            saved["id"] != item.id or not is_desktop_observation(saved)
            or saved["evidence"] != item.evidence
        ):
            return None
        return result["inserted"]

    @staticmethod
    def has_table(store: Any) -> bool:
        return (
            store is not None and getattr(store, "db", None) is not None
            and store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='observation_items'") is not None
        )

    @classmethod
    def lookup(cls, store: Any, observation_id: str) -> dict[str, Any] | None:
        """Resolve a stored observation by raw ID or its public-source reference."""
        raw_id = str(observation_id or "").strip()
        if not raw_id or not cls.has_table(store):
            return None
        for candidate in dict.fromkeys((raw_id, raw_id.removeprefix("obs:"))):
            row = store.one("SELECT * FROM observation_items WHERE id=?", (candidate,))
            if row is not None:
                return cls._decode_row(row)
        return None

    @classmethod
    def references_desktop(cls, store: Any, source_ids: Iterable[str]) -> bool:
        """Check actual origin independently of the reference's claimed scope or source type."""
        ids = {str(source_id or "").strip() for source_id in source_ids}
        ids.update(source_id.removeprefix("obs:") for source_id in tuple(ids))
        if any(source_id.startswith(DESKTOP_OBSERVATION_ID_PREFIX) for source_id in ids):
            return True
        return bool(ids and cls.has_table(store) and store.one(
            "SELECT 1 FROM observation_items WHERE id IN (SELECT value FROM json_each(?)) "
            "AND (kind=? OR source_plugin_id=?) LIMIT 1",
            (json.dumps(sorted(ids)), DESKTOP_PERCEPTION, DESKTOP_PERCEPTION),
        ))

    def record_many(self, items: Iterable[ObservationItem | dict[str, Any]]) -> list[dict[str, Any]]:
        """Record multiple items sequentially, preserving order and returning per-item outcomes."""
        return [self.record(item) for item in items]

    def _query(
        self,
        *,
        character_id: str = "",
        account_id: str = "",
        include_fictional: bool = False,
        since: float | None = None,
        kinds: Sequence[ObservationKind | str] | None = None,
        scope: Literal["public", "owner"] | None = None,
        include_desktop: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = ["archived = 0"]
        params: list[Any] = []
        if scope is not None:
            if scope not in {"public", "owner"}:
                raise ValueError(f"Unsupported observation scope: {scope!r}")
            clauses.append("scope = ?")
            params.append(scope)
        if not include_fictional:
            clauses.append("fictional = 0")
        char_id = str(character_id or "").strip()
        if char_id:
            clauses.append("(character_id = ? OR character_id = '')")
            params.append(char_id)
        acct_id = str(account_id or "").strip()
        if acct_id:
            clauses.append("(account_id = ? OR account_id = '')")
            params.append(acct_id)
        non_desktop = "(kind <> ? AND source_plugin_id <> ? AND id NOT GLOB ?)"
        params.extend((DESKTOP_PERCEPTION, DESKTOP_PERCEPTION, DESKTOP_OBSERVATION_ID_PREFIX + "*"))
        if include_desktop and scope != "public" and valid_desktop_scope(character_id, account_id):
            clauses.append(
                f"({non_desktop} OR (kind=? AND source_plugin_id=? AND scope='owner' "
                "AND fictional=0 AND surface_policy='silent_store' AND character_id=? AND account_id=?))"
            )
            params.extend((DESKTOP_PERCEPTION, DESKTOP_PERCEPTION, char_id, acct_id))
        else:
            clauses.append(non_desktop)
        if since is not None:
            clauses.append("observed_at >= ?")
            params.append(float(since))
        if kinds is not None:
            clean_kinds = [str(k).strip() for k in kinds if str(k).strip()]
            if not clean_kinds:
                return []
            placeholders = ",".join("?" for _ in clean_kinds)
            clauses.append(f"kind IN ({placeholders})")
            params.extend(clean_kinds)
        bounded_limit = max(1, min(int(limit), 500))
        rows = self.store.all(
            f"SELECT * FROM observation_items WHERE {' AND '.join(clauses)} "
            "ORDER BY observed_at DESC, occurred_at DESC, rowid DESC LIMIT ?",
            (*params, bounded_limit),
        )
        return [self._decode_row(row) for row in rows]

    def query_public(
        self,
        *,
        character_id: str = "",
        account_id: str = "",
        include_fictional: bool = False,
        since: float | None = None,
        kinds: Sequence[ObservationKind | str] | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Query strictly public, non-archived observations (non-fictional by default)."""
        return self._query(
            character_id=character_id,
            account_id=account_id,
            include_fictional=include_fictional,
            since=since,
            kinds=kinds,
            scope="public",
            limit=limit,
        )

    def query_owner(
        self,
        *,
        character_id: str = "",
        account_id: str = "",
        include_fictional: bool = False,
        since: float | None = None,
        kinds: Sequence[ObservationKind | str] | None = None,
        scope: Literal["public", "owner"] | None = None,
        include_desktop: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Query non-archived observations for owner digest/inspection, preserving each row's exact scope."""
        return self._query(
            character_id=character_id,
            account_id=account_id,
            include_fictional=include_fictional,
            since=since,
            kinds=kinds,
            scope=scope,
            include_desktop=include_desktop,
            limit=limit,
        )

    def archive(self, item_id: str) -> bool:
        """Archive an observation item by ID; returns True if an active item was archived."""
        with self.store.db:
            cur = self.store.db.execute(
                "UPDATE observation_items SET archived = 1 WHERE id = ? AND archived = 0",
                (str(item_id),),
            )
        return bool(cur.rowcount)

    def get_cursor(self, plugin_id: str, scope_key: str) -> dict[str, Any]:
        """Read plugin cursor dictionary for a scope key."""
        row = self.store.one(
            "SELECT cursor_json FROM observation_cursors WHERE plugin_id = ? AND scope_key = ?",
            (str(plugin_id), str(scope_key)),
        )
        if row is None:
            return {}
        try:
            parsed = json.loads(row.get("cursor_json") or "{}")
            return parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            return {}

    def set_cursor(
        self,
        plugin_id: str,
        scope_key: str,
        cursor_dict: dict[str, Any],
        *,
        updated_at: float | None = None,
    ) -> dict[str, Any]:
        """Persist plugin cursor dictionary for a scope key."""
        payload = dict(cursor_dict or {})
        ts = time.time() if updated_at is None else float(updated_at)
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO observation_cursors(plugin_id, scope_key, cursor_json, updated_at) "
                "VALUES(?,?,?,?) "
                "ON CONFLICT(plugin_id, scope_key) DO UPDATE SET "
                "cursor_json = excluded.cursor_json, updated_at = excluded.updated_at",
                (str(plugin_id), str(scope_key), json.dumps(payload, ensure_ascii=False), ts),
            )
        return payload

    def get_evolution_snapshot(self, scope_key: str) -> dict[str, Any] | None:
        """Read the persisted system evolution baseline/latest snapshot for a scope key."""
        row = self.store.one(
            "SELECT snapshot_json FROM system_evolution_snapshots WHERE scope_key = ?",
            (str(scope_key),),
        )
        if row is None:
            return None
        try:
            parsed = json.loads(row.get("snapshot_json") or "null")
            return parsed if isinstance(parsed, dict) else None
        except (TypeError, ValueError):
            return None

    def save_evolution_snapshot(
        self,
        scope_key: str,
        snapshot: dict[str, Any],
        *,
        updated_at: float | None = None,
    ) -> dict[str, Any]:
        """Persist a sanitized system evolution snapshot for future diffing."""
        payload = dict(snapshot or {})
        ts = time.time() if updated_at is None else float(updated_at)
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO system_evolution_snapshots(scope_key, snapshot_json, updated_at) "
                "VALUES(?,?,?) "
                "ON CONFLICT(scope_key) DO UPDATE SET "
                "snapshot_json = excluded.snapshot_json, updated_at = excluded.updated_at",
                (str(scope_key), json.dumps(payload, ensure_ascii=False, sort_keys=True), ts),
            )
        return payload


class SaliencyGate:
    """Anti-filler gate deciding proactive pulse eligibility and daily digest highlights."""

    @staticmethod
    def is_proactive_eligible(
        item: ObservationItem | dict[str, Any],
        *,
        policy: ObservationPolicy,
        recently_surfaced_keys: set[str] | None = None,
    ) -> bool:
        """Return True only for proactive_eligible items meeting policy & relevance thresholds."""
        if not policy.enabled:
            return False
        if is_desktop_observation(item) or bool(_item_attr(item, "archived", False)):
            return False
        surface_policy = str(_item_attr(item, "surface_policy", "silent_store"))
        if surface_policy != "proactive_eligible":
            return False
        kind = str(_item_attr(item, "kind", ""))
        if kind == "official_release" and not policy.ai_feeds_enabled:
            return False
        if kind == "system_evolution" and not policy.system_evolution_enabled:
            return False
        if kind == "own_post_followup" and not policy.own_post_followup_enabled:
            return False
        relevance = float(_item_attr(item, "self_relevance", 0.0) or 0.0)
        if relevance < float(policy.proactive_min_relevance):
            return False
        dedup_key = str(_item_attr(item, "dedup_key", "") or "")
        if recently_surfaced_keys and dedup_key in recently_surfaced_keys:
            return False
        return True

    @classmethod
    def filter_proactive(
        cls,
        items: Sequence[ObservationItem | dict[str, Any]],
        *,
        policy: ObservationPolicy,
        recently_surfaced_keys: set[str] | None = None,
    ) -> list[ObservationItem | dict[str, Any]]:
        """Filter and rank proactive-eligible items without duplicate dedup_keys."""
        seen: set[str] = set(recently_surfaced_keys or ())
        selected: list[ObservationItem | dict[str, Any]] = []
        ordered = sorted(
            items,
            key=lambda item: (
                float(_item_attr(item, "self_relevance", 0.0) or 0.0),
                float(_item_attr(item, "novelty", 0.0) or 0.0),
                float(_item_attr(item, "occurred_at", 0.0) or 0.0),
            ),
            reverse=True,
        )
        for item in ordered:
            if not cls.is_proactive_eligible(item, policy=policy, recently_surfaced_keys=seen):
                continue
            dedup_key = str(_item_attr(item, "dedup_key", "") or "")
            if dedup_key:
                seen.add(dedup_key)
            selected.append(item)
        return selected

    @staticmethod
    def select_digest_highlights(
        items: Sequence[ObservationItem | dict[str, Any]],
        *,
        limit: int = 5,
    ) -> list[ObservationItem | dict[str, Any]]:
        """Select top digest highlights prioritized by narrative and interaction value."""
        max_items = max(0, int(limit))
        if max_items == 0:
            return []

        def _rank_key(item: ObservationItem | dict[str, Any]) -> tuple[int, float, float, float]:
            kind = str(_item_attr(item, "kind", ""))
            relevance = float(_item_attr(item, "self_relevance", 0.0) or 0.0)
            novelty = float(_item_attr(item, "novelty", 0.0) or 0.0)
            occurred_at = float(_item_attr(item, "occurred_at", 0.0) or 0.0)
            tier = _DIGEST_KIND_PRIORITY.get(kind, 0)
            if kind == "official_release" and relevance < 0.7:
                # Low-relevance official releases should stay behind operator drops.
                tier = 0
            return (tier, relevance, novelty, occurred_at)

        seen_keys: set[str] = set()
        results: list[ObservationItem | dict[str, Any]] = []
        candidates = [
            item for item in items
            if not is_desktop_observation(item) and not bool(_item_attr(item, "archived", False))
        ]
        for item in sorted(candidates, key=_rank_key, reverse=True):
            dedup_key = str(_item_attr(item, "dedup_key", "") or "")
            if dedup_key and dedup_key in seen_keys:
                continue
            if dedup_key:
                seen_keys.add(dedup_key)
            results.append(item)
            if len(results) >= max_items:
                break
        return results


__all__ = [
    "OBSERVATION_POLICY_KEY",
    "ObservationLedger",
    "ObservationPolicy",
    "SaliencyGate",
    "assert_safe_observation_text",
    "observation_policy",
    "save_observation_policy",
]
