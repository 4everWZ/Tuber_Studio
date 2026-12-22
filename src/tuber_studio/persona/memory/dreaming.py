"""Background Memory Dreaming service consolidating verified episodic history into Layer 1."""

from __future__ import annotations

import inspect
import json
import time
from collections.abc import Iterable
from copy import deepcopy
from typing import Annotated, Any, Literal
from uuid import uuid4

from pydantic import Field, StringConstraints

from ...core.agent_types import MemoryScope, parse_memory_scope
from ...core.identity import without_model_identity
from ...core.models import StrictModel
from ...core.store import dump
from ..runtime.bootstrap import (
    DEFAULT_MEMORY_DREAMING_ENABLED as DEFAULT_MEMORY_DREAMING_ENABLED,
)
from ..runtime.bootstrap import (
    PERSONA_MEMORY_DREAMING_ENABLED_KEY as PERSONA_MEMORY_DREAMING_ENABLED_KEY,
)
from ..runtime.bootstrap import (
    read_memory_dreaming_enabled,
)
from . import facts
from .daily.models import contains_memory_credential
from .fts_index import EpisodicFtsIndex, iter_verified_episodic_records
from .sources import memory_transaction
from .unified import DEFAULT_MEMORY_LIMIT, UnifiedMemoryStore

PROTECTED_OWNER_SOURCES = frozenset({"manual", "owner_correction"})

_OWNER_DREAM_KINDS: tuple[str, ...] = (
    "owner_chat_turn",
    "live_spoken_episode",
    "game_milestone",
    "watched_video",
    "public_comment_receipt",
    "published_dynamic",
)
_PUBLIC_DREAM_KINDS: tuple[str, ...] = (
    "live_spoken_episode",
    "game_milestone",
    "watched_video",
    "public_comment_receipt",
    "published_dynamic",
)


class DreamingOperation(StrictModel):
    action: Literal["add", "merge", "supersede", "skip"]
    target_memory_id: str | None = Field(
        default=None,
        max_length=160,
        description="merge 或 supersede 时要更新/替代的已有 Layer 1 记忆 ID；add/skip 时为 null。",
    )
    content: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)] = Field(
        default="",
        description="提炼后的简洁长期记忆正文（不含密钥/凭据；skip 时可为空字符串）。",
    )
    tags: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]] = Field(
        default_factory=list,
        max_length=10,
        description="可选简短标签。",
    )
    category: Literal["preference", "goal", "milestone", "joke", "relationship", "impression", "other"] = Field(
        default="other",
        description="记忆类别：偏好、跨天目标/游戏计划、已核实里程碑/热梗、关系更新、个人感受或认知变化、其他。",
    )
    source_key: str = Field(
        default="",
        max_length=200,
        description="严格绑定本次输入事件列表中的某条 source_key。",
    )
    reason: str = Field(
        default="",
        max_length=240,
        description="简要说明提炼、合并、替代或跳过依据。",
    )


class DreamingProposal(StrictModel):
    operations: list[DreamingOperation] = Field(
        default_factory=list,
        max_length=12,
        description="针对本批已核实情景事件提议的 Layer 1 记忆整理操作列表。",
    )


def _inline_json_schema_defs(schema: dict[str, Any]) -> dict[str, Any]:
    """Recursively inline `$defs` references so strict JSON schema gateways accept nested models."""
    defs = schema.get("$defs")
    if not isinstance(defs, dict):
        return deepcopy(schema)

    def resolve(node: Any) -> Any:
        if isinstance(node, list):
            return [resolve(item) for item in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node and isinstance(node["$ref"], str) and node["$ref"].startswith("#/$defs/"):
            name = node["$ref"].removeprefix("#/$defs/")
            target = deepcopy(defs.get(name, {}))
            extra = {k: resolve(v) for k, v in node.items() if k != "$ref"}
            return resolve(target | extra)
        return {k: resolve(v) for k, v in node.items() if k != "$defs"}

    return resolve(schema)


def _normalize_text(text: str) -> str:
    return " ".join((text or "").split()).casefold()


def _parse_json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        val = json.loads(raw)
        return val if isinstance(val, list) else []
    except (TypeError, ValueError):
        return []


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else {}
    except (TypeError, ValueError):
        return {}


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


class MemoryDreamingService:
    """Periodic background consolidation from verified Layer 2 episodes into Layer 1 memories."""

    def __init__(
        self,
        store,
        *,
        unified: UnifiedMemoryStore | None = None,
        fts_index: EpisodicFtsIndex | None = None,
        batch_limit: int = 30,
    ) -> None:
        self.store = store
        self.unified = unified or UnifiedMemoryStore(store, limit=DEFAULT_MEMORY_LIMIT)
        self.fts_index = fts_index or EpisodicFtsIndex(store)
        self.batch_limit = max(1, min(int(batch_limit), 100))
        self._ensure_tables()

    def _ensure_tables(self) -> None:
        with self.store.db:
            self.store.db.executescript(
                """
                CREATE TABLE IF NOT EXISTS memory_dreaming_cursors(
                    scope TEXT NOT NULL CHECK(scope IN ('owner', 'public')),
                    character_id TEXT NOT NULL DEFAULT '',
                    source_kind TEXT NOT NULL,
                    last_ts REAL NOT NULL DEFAULT 0.0,
                    last_source_key TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL,
                    PRIMARY KEY(scope, character_id, source_kind)
                );
                CREATE TABLE IF NOT EXISTS memory_dreaming_runs(
                    id TEXT PRIMARY KEY,
                    scope TEXT NOT NULL CHECK(scope IN ('owner', 'public')),
                    character_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    events_scanned INTEGER NOT NULL DEFAULT 0,
                    actions_applied INTEGER NOT NULL DEFAULT 0,
                    actions_skipped INTEGER NOT NULL DEFAULT 0,
                    actions_rejected INTEGER NOT NULL DEFAULT 0,
                    source_keys TEXT NOT NULL DEFAULT '[]',
                    details_json TEXT NOT NULL DEFAULT '{}',
                    error TEXT,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_dreaming_runs_lookup
                    ON memory_dreaming_runs(scope, character_id, created_at DESC);
                """
            )

    def is_enabled(self) -> bool:
        return read_memory_dreaming_enabled(self.store)

    def get_cursors(self, *, scope: str | MemoryScope | None = None, character_id: str | None = None) -> dict[str, tuple[float, str]]:
        clauses: list[str] = []
        params: list[Any] = []
        if scope is not None:
            clauses.append("scope=?")
            params.append(str(parse_memory_scope(scope)))
        if character_id is not None:
            clauses.append("character_id=?")
            params.append(str(character_id).strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.store.all(
            f"SELECT source_kind, last_ts, last_source_key FROM memory_dreaming_cursors {where}",
            tuple(params),
        )
        return {
            str(row["source_kind"]): (float(row["last_ts"] or 0.0), str(row.get("last_source_key") or ""))
            for row in rows
        }

    def _advance_cursors(
        self,
        *,
        scope_str: str,
        character_id: str,
        batch: list[dict[str, Any]],
    ) -> None:
        max_by_kind: dict[str, tuple[float, str]] = {}
        for rec in batch:
            kind = str(rec["source_kind"])
            ts = float(rec.get("occurred_at") or 0.0)
            skey = str(rec["source_key"])
            prev = max_by_kind.get(kind)
            if prev is None or (ts, skey) > prev:
                max_by_kind[kind] = (ts, skey)
        now = time.time()
        with memory_transaction(self.store.db):
            for kind, (ts, skey) in max_by_kind.items():
                self.store.db.execute(
                    "INSERT INTO memory_dreaming_cursors(scope, character_id, source_kind, last_ts, last_source_key, updated_at) "
                    "VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(scope, character_id, source_kind) DO UPDATE SET "
                    "last_ts=excluded.last_ts, last_source_key=excluded.last_source_key, updated_at=excluded.updated_at "
                    "WHERE (excluded.last_ts,excluded.last_source_key)>(last_ts,last_source_key)",
                    (scope_str, character_id, kind, ts, skey, now),
                )

    def _record_run(
        self,
        *,
        run_id: str,
        scope_str: str,
        character_id: str,
        status: str,
        events_scanned: int,
        actions_applied: int,
        actions_skipped: int,
        actions_rejected: int,
        source_keys: list[str],
        details: dict[str, Any],
        error: str | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO memory_dreaming_runs("
                "id, scope, character_id, status, events_scanned, actions_applied, "
                "actions_skipped, actions_rejected, source_keys, details_json, error, created_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    scope_str,
                    character_id,
                    status,
                    events_scanned,
                    actions_applied,
                    actions_skipped,
                    actions_rejected,
                    dump(source_keys),
                    dump(details),
                    error,
                    now,
                ),
            )
            # Keep a bounded operational journal, separate from the evidence attached to memories.
            self.store.db.execute(
                "DELETE FROM memory_dreaming_runs WHERE id IN (SELECT id FROM memory_dreaming_runs "
                "WHERE scope=? AND character_id=? ORDER BY created_at DESC,rowid DESC LIMIT -1 OFFSET ?)",
                (scope_str, character_id, self.unified.limit),
            )
        return {
            "id": run_id,
            "scope": scope_str,
            "character_id": character_id,
            "status": status,
            "events_scanned": events_scanned,
            "actions_applied": actions_applied,
            "actions_skipped": actions_skipped,
            "actions_rejected": actions_rejected,
            "source_keys": source_keys,
            "details": details,
            "error": error,
            "created_at": now,
        }

    def status(
        self,
        *,
        scope: str | MemoryScope | None = None,
        character_id: str = "",
        limit: int = 10,
    ) -> dict[str, Any]:
        scope_str = str(parse_memory_scope(scope)) if scope is not None else None
        char = str(character_id or "").strip()

        cursor_clauses: list[str] = []
        cursor_params: list[Any] = []
        run_clauses: list[str] = []
        run_params: list[Any] = []
        if scope_str is not None:
            cursor_clauses.append("scope=?")
            cursor_params.append(scope_str)
            run_clauses.append("scope=?")
            run_params.append(scope_str)
        if char:
            cursor_clauses.append("character_id=?")
            cursor_params.append(char)
            run_clauses.append("character_id=?")
            run_params.append(char)

        cursor_where = f"WHERE {' AND '.join(cursor_clauses)}" if cursor_clauses else ""
        run_where = f"WHERE {' AND '.join(run_clauses)}" if run_clauses else ""
        cursors = self.store.all(
            f"SELECT scope, character_id, source_kind, last_ts, last_source_key, updated_at "
            f"FROM memory_dreaming_cursors {cursor_where} ORDER BY scope, character_id, source_kind",
            tuple(cursor_params),
        )
        run_rows = self.store.all(
            f"SELECT * FROM memory_dreaming_runs {run_where} ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (*run_params, max(1, min(int(limit), 50))),
        )
        recent_runs = [
            {
                "id": r["id"],
                "scope": r["scope"],
                "character_id": r["character_id"],
                "status": r["status"],
                "events_scanned": int(r["events_scanned"]),
                "actions_applied": int(r["actions_applied"]),
                "actions_skipped": int(r["actions_skipped"]),
                "actions_rejected": int(r["actions_rejected"]),
                "source_keys": _parse_json_list(r.get("source_keys")),
                "details": _parse_json_dict(r.get("details_json")),
                "error": r.get("error"),
                "created_at": float(r["created_at"]),
            }
            for r in run_rows
        ]
        stats = self.unified.stats(scope=scope_str, character_id=char or None)
        return {
            "enabled": self.is_enabled(),
            "scope": scope_str,
            "character_id": char,
            "cursors": cursors,
            "recent_runs": recent_runs,
            "last_run": recent_runs[0] if recent_runs else None,
            "memory_count": stats["count"],
            "memory_limit": stats["limit"],
            "waiting_capacity": self.store.one(
                "SELECT COUNT(*) AS n FROM dreaming_admission WHERE (? IS NULL OR scope=?) AND character_id=?",
                (scope_str, scope_str, char),
            )["n"],
        }

    @staticmethod
    def _format_episode_for_llm(rec: dict[str, Any]) -> dict[str, Any]:
        kind = rec["source_kind"]
        meta = rec.get("metadata") if isinstance(rec.get("metadata"), dict) else {}
        if kind == "owner_chat_turn":
            # Never feed raw assistant replies as verified facts; keep only the verified owner utterance.
            text = str(meta.get("user_text") or "").strip()
        elif kind == "live_spoken_episode":
            speaker = str(meta.get("speaker") or "").strip()
            user_text = str(meta.get("user_text") or "").strip()
            spoken = str(meta.get("spoken_text") or "").strip()
            text = f"直播观众({speaker})：{user_text} -> 已播报：{spoken}" if user_text else f"直播已播报：{spoken}"
        else:
            text = str(rec["content"])
        return {
            "source_key": rec["source_key"],
            "source_kind": kind,
            "scope": rec["scope"],
            "occurred_at": rec["occurred_at"],
            "resource": rec.get("resource") or "",
            "text": text[:600],
        }

    def _build_dreaming_messages(
        self,
        *,
        scope_str: str,
        character_id: str,
        episodes: list[dict[str, Any]],
        existing_memories: list[dict[str, Any]],
    ) -> list[dict[str, str]]:
        scope_label = "号主私有作用域 (owner)" if scope_str == "owner" else "公开对外作用域 (public)"
        existing_brief = [
            {
                "id": m["id"],
                "source": m["source"],
                "content": m["content"],
                "tags": m["tags"],
                "protected": m["source"] in PROTECTED_OWNER_SOURCES or bool(m.get("pinned")),
            }
            for m in existing_memories[:60]
        ]
        instructions = (
            f"你是后台记忆整理器，正在整理 {scope_label}（character_id={character_id or 'default'}）的长期记忆。\n"
            "只从下方已核实的情景事件中提炼值得跨天保留的信息：偏好、目标、重要经历、关系、自己的感受或认知转折。可以整批跳过。\n"
            "严格规则：\n"
            "1. 观看即使没有发言也可以留下印象。区分材料、别人说的话和自己的看法。保留值得记住的变化，不把推测当事实。\n"
            "2. 严禁写入密码、token、API key、SESSDATA 等凭据。\n"
            "3. 每条操作必须填写输入事件中的真实 source_key；merge 或 supersede 必须指定现有记忆 id。\n"
            "4. protected=true 的条目为号主显式保存或纠正，不可被 merge 或 supersede 覆盖。\n"
            "5. 当前为 public 作用域时，严禁包含任何私人身份、号主私聊细节或不可公开信息。\n"
            f"6. Layer 1 记忆总上限为 {self.unified.limit} 条，尽量合并精简。"
        )
        payload = {
            "scope": scope_str,
            "character_id": character_id,
            "memory_limit": self.unified.limit,
            "active_memory_count": len(existing_memories),
            "existing_memories": existing_brief,
            "verified_episodes": [self._format_episode_for_llm(rec) for rec in episodes],
        }
        return [
            {"role": "system", "content": instructions},
            {"role": "user", "content": dump(payload)},
        ]

    @staticmethod
    def _build_proposal_schema(valid_source_keys: list[str]) -> dict[str, Any]:
        schema = _inline_json_schema_defs(DreamingProposal.model_json_schema())
        op_props = schema["properties"]["operations"]["items"]["properties"]
        op_props["source_key"]["enum"] = [*dict.fromkeys(valid_source_keys), ""]
        return schema

    def _leaks_owner_memory(self, content: str, *, character_id: str) -> bool:
        norm = _normalize_text(content)
        if not norm:
            return True
        owner_items = self.unified.list_memories(
            scope="owner",
            character_id=character_id or None,
            include_inactive=True,
            limit=300,
        )
        for item in owner_items:
            owner_norm = _normalize_text(item["content"])
            if not owner_norm:
                continue
            if norm == owner_norm:
                return True
            if len(owner_norm) >= 8 and (owner_norm in norm or norm in owner_norm):
                return True
        return False

    def _validate_and_apply_proposal(
        self,
        proposal: DreamingProposal,
        *,
        scope_str: str,
        character_id: str,
        batch: list[dict[str, Any]],
    ) -> tuple[int, int, int, list[dict[str, Any]]]:
        by_key = {}
        for rec in batch:
            by_key.setdefault(str(rec["source_key"]), []).append(rec)
        batch_by_key = {key: group[0] for key, group in by_key.items() if len(group) == 1}
        applied = 0
        skipped = 0
        rejected = 0
        audit_ops: list[dict[str, Any]] = []

        for op in proposal.operations:
            entry_log: dict[str, Any] = {
                "action": op.action,
                "source_key": op.source_key,
                "target_memory_id": op.target_memory_id,
                "category": op.category,
            }
            if op.action == "skip":
                skipped += 1
                entry_log["outcome"] = "skipped"
                audit_ops.append(entry_log)
                continue

            if not op.source_key or op.source_key not in batch_by_key:
                rejected += 1
                entry_log["outcome"] = "rejected_unverified_source"
                audit_ops.append(entry_log)
                continue

            src_rec = batch_by_key[op.source_key]
            episode = self._format_episode_for_llm(src_rec) | {"account_id": src_rec.get("account_id") or ""}
            if scope_str == "public" and (
                src_rec["scope"] != "public" or src_rec["source_kind"] == "owner_chat_turn"
            ):
                rejected += 1
                entry_log["outcome"] = "rejected_owner_to_public"
                audit_ops.append(entry_log)
                continue

            content = (op.content or "").strip()
            if not content or len(content) > 1000:
                rejected += 1
                entry_log["outcome"] = "rejected_invalid_content"
                audit_ops.append(entry_log)
                continue

            if contains_memory_credential(content):
                rejected += 1
                entry_log["outcome"] = "rejected_credential"
                audit_ops.append(entry_log)
                continue

            if scope_str == "public" and self._leaks_owner_memory(content, character_id=character_id):
                rejected += 1
                entry_log["outcome"] = "rejected_owner_leakage"
                audit_ops.append(entry_log)
                continue

            tags = list(dict.fromkeys([t for t in op.tags if t] or ([op.category] if op.category != "other" else [])))

            if op.action == "add":
                if existing := self.unified.find_duplicate(content, scope=scope_str, character_id=character_id):
                    if existing["source"] == "dreaming" and not existing.get("pinned"):
                        facts.attach(self.store.db, existing["id"], episode, op.category, "confirm")
                    skipped += 1
                    entry_log["outcome"] = "deduplicated"
                    audit_ops.append(entry_log)
                    continue
                active_count = self.unified.count_memories(
                    scope=scope_str, character_id=character_id, active_only=True
                )
                if active_count > self.unified.limit or (active_count == self.unified.limit
                        and not facts.retire_for_room(self.store, scope_str, character_id, self.unified.limit)):
                    rejected += 1
                    entry_log["outcome"] = "rejected_limit_reached"
                    audit_ops.append(entry_log)
                    continue
                saved = self.unified.add_memory(
                    content,
                    scope=scope_str,
                    character_id=character_id,
                    source="dreaming",
                    source_key=op.source_key,
                    tags=tags,
                    enforce_limit=True,
                )
                applied += 1
                facts.attach(self.store.db, saved["id"], episode, op.category, "add")
                entry_log["outcome"] = "added"
                entry_log["memory_id"] = saved["id"]
                audit_ops.append(entry_log)
                continue

            # merge or supersede require an active target in the exact same scope & character.
            if not op.target_memory_id:
                rejected += 1
                entry_log["outcome"] = "rejected_missing_target"
                audit_ops.append(entry_log)
                continue

            target = self.unified.get(op.target_memory_id)
            if (
                target is None
                or not target.get("active")
                or target["scope"] != scope_str
                or target["character_id"] != character_id
                or op.target_memory_id in self.unified.unavailable_ids(scope_str)
                or op.target_memory_id in facts.foreign_ids(self.store, episode["account_id"])
            ):
                rejected += 1
                entry_log["outcome"] = "rejected_target_scope_mismatch"
                audit_ops.append(entry_log)
                continue

            if target["source"] in PROTECTED_OWNER_SOURCES or target.get("pinned"):
                rejected += 1
                entry_log["outcome"] = "rejected_owner_precedence"
                audit_ops.append(entry_log)
                continue

            if op.action == "merge":
                merged_tags = [*target["tags"], *[t for t in tags if t not in target["tags"]]]
                updated = self.unified.update_memory(
                    target["id"],
                    content=content,
                    tags=merged_tags[:10],
                    automatic=True,
                )
                facts.attach(self.store.db, target["id"], episode, op.category, "merge")
                applied += 1
                entry_log["outcome"] = "merged"
                entry_log["memory_id"] = updated["id"] if updated else target["id"]
                audit_ops.append(entry_log)
                continue

            # supersede: validate replacement first, then deactivate old non-manual memory and add new one.
            try:
                self.unified._validate_content(content)
            except ValueError:
                rejected += 1
                entry_log["outcome"] = "rejected_invalid_content"
                audit_ops.append(entry_log)
                continue
            if self.unified.find_duplicate(content, scope=scope_str, character_id=character_id):
                skipped += 1
                entry_log["outcome"] = "deduplicated"
                audit_ops.append(entry_log)
                continue
            self.unified.update_memory(target["id"], active=False, automatic=True)
            facts.history(self.store.db, target["id"], "superseded")
            saved = self.unified.add_memory(
                content,
                scope=scope_str,
                character_id=character_id,
                source="dreaming",
                source_key=op.source_key,
                tags=tags,
                enforce_limit=True,
            )
            applied += 1
            facts.attach(self.store.db, saved["id"], episode, op.category, "supersede", target["id"])
            entry_log["outcome"] = "superseded"
            entry_log["superseded_id"] = target["id"]
            entry_log["memory_id"] = saved["id"]
            audit_ops.append(entry_log)

        return applied, skipped, rejected, audit_ops

    async def run_once(
        self,
        *,
        scope: str | MemoryScope = "owner",
        character_id: str = "",
        account_id: str = "",
        llm: Any = None,
        source_kinds: Iterable[str] | None = None,
        max_tokens: int = 1024,
    ) -> dict[str, Any]:
        """Scan verified episodic events after cursor, run dreaming LLM, validate & commit safely."""
        scope_str = str(parse_memory_scope(scope))
        char = str(character_id or "").strip()
        acct = str(account_id or "").strip()
        run_id = f"dream:{uuid4().hex[:12]}"

        if not self.is_enabled():
            return {
                "ok": True,
                "run_id": run_id,
                "scope": scope_str,
                "character_id": char,
                "status": "disabled",
                "events_scanned": 0,
                "actions_applied": 0,
                "actions_skipped": 0,
                "actions_rejected": 0,
                "source_keys": [],
            }

        allowed = _OWNER_DREAM_KINDS if scope_str == "owner" else _PUBLIC_DREAM_KINDS
        if source_kinds is not None:
            requested = [str(k) for k in source_kinds if str(k) in allowed]
        else:
            requested = list(allowed)
        if not requested:
            return {
                "ok": True,
                "run_id": run_id,
                "scope": scope_str,
                "character_id": char,
                "status": "noop",
                "events_scanned": 0,
                "actions_applied": 0,
                "actions_skipped": 0,
                "actions_rejected": 0,
                "source_keys": [],
            }

        cursors = self.get_cursors(scope=scope_str, character_id=char)
        # At most one failed batch of references per source. Don't re-run the model while full.
        pending = {(r["kind"], r["source_key"]) for r in self.store.all(
            "SELECT kind,source_key FROM dreaming_admission WHERE scope=? AND character_id=?", (scope_str, char)
        ) if r["kind"] in requested}
        full = pending and self.unified.count_memories(scope=scope_str, character_id=char) >= self.unified.limit
        blocked = {kind for kind, _ in pending} if full else set()
        requested = [k for k in requested if k not in blocked]
        replay = {kind for kind, _ in pending} - blocked
        scan = {k: v for k, v in cursors.items() if k not in replay}
        records = iter_verified_episodic_records(
            self.store,
            source_kinds=requested,
            after_cursors=scan,
            scope=scope_str,
            character_id=char,
            account_id=acct,
        )
        # A playback confirms the words, not the story behind them.
        records = [r for r in records if not r["metadata"].get("fictional_context")
                   and (r["source_kind"] not in replay or (r["source_kind"], r["source_key"]) in pending)]
        if replay:
            present = {(r["source_kind"], r["source_key"]) for r in records}
            with memory_transaction(self.store.db):
                for kind, key in pending - present:
                    if kind in replay:
                        self.store.db.execute("DELETE FROM dreaming_admission WHERE scope=? AND character_id=? "
                                              "AND kind=? AND source_key=?", (scope_str, char, kind, key))
        if scope_str == "public":
            records = [
                r for r in records if r["scope"] == "public" and r["source_kind"] != "owner_chat_turn"
            ]

        records.sort(key=lambda rec: (float(rec.get("occurred_at") or 0.0), rec["source_kind"], rec["source_key"]))
        batch = records[: self.batch_limit]
        if not batch:
            return {
                "ok": True,
                "run_id": run_id,
                "scope": scope_str,
                "character_id": char,
                "status": "noop",
                "events_scanned": 0,
                "actions_applied": 0,
                "actions_skipped": 0,
                "actions_rejected": 0,
                "source_keys": [],
            }

        if llm is None:
            raise ValueError("MemoryDreamingService.run_once 需要提供有效的 llm 实例")

        existing = self.unified.for_prompt(scope_str, character_id=char, limit=self.unified.limit, account_id=acct)
        messages = self._build_dreaming_messages(
            scope_str=scope_str,
            character_id=char,
            episodes=batch,
            existing_memories=existing,
        )
        source_keys = [str(rec["source_key"]) for rec in batch]
        schema = self._build_proposal_schema(source_keys)

        try:
            with without_model_identity():
                raw = await _maybe_await(llm.generate_json(messages, schema, max_tokens=max_tokens))
            proposal = DreamingProposal.model_validate(raw)
        except Exception as exc:
            self._record_run(
                run_id=run_id,
                scope_str=scope_str,
                character_id=char,
                status="failed",
                events_scanned=len(batch),
                actions_applied=0,
                actions_skipped=0,
                actions_rejected=0,
                source_keys=source_keys,
                details={"operations": []},
                error=str(exc)[:300],
            )
            return {
                "ok": False,
                "run_id": run_id,
                "scope": scope_str,
                "character_id": char,
                "status": "failed",
                "events_scanned": len(batch),
                "actions_applied": 0,
                "actions_skipped": 0,
                "actions_rejected": 0,
                "source_keys": source_keys,
                "error": str(exc)[:300],
            }

        with self.store._lock, memory_transaction(self.store.db):
            current = iter_verified_episodic_records(
                self.store, source_kinds=requested, after_cursors=scan, scope=scope_str,
                character_id=char, account_id=acct,
            )
            actual = {(r["source_kind"], r["source_key"]): r for r in current}
            if (not self.is_enabled() or cursors != self.get_cursors(scope=scope_str, character_id=char)
                    or existing != self.unified.for_prompt(scope_str, character_id=char, limit=self.unified.limit, account_id=acct)
                    or any(actual.get((r["source_kind"], r["source_key"])) != r for r in batch)):
                return {"ok": False, "status": "conflict", "actions_applied": 0,
                        "error": "整理期间原件、授权或记忆已改变，保留原进度"}
            applied, skipped, rejected, audit_ops = self._validate_and_apply_proposal(
                proposal, scope_str=scope_str, character_id=char, batch=batch,
            )
            waiting = {op["source_key"] for op in audit_ops if op["outcome"] == "rejected_limit_reached"}
            for rec in batch:
                key = (scope_str, char, rec["source_kind"], rec["source_key"])
                if rec["source_key"] in waiting:
                    self.store.db.execute("INSERT OR IGNORE INTO dreaming_admission VALUES(?,?,?,?)", key)
                elif key[2:] in pending:
                    self.store.db.execute("DELETE FROM dreaming_admission WHERE scope=? AND character_id=? "
                                          "AND kind=? AND source_key=?", key)
            self._advance_cursors(scope_str=scope_str, character_id=char, batch=batch)
        run_record = self._record_run(
            run_id=run_id,
            scope_str=scope_str,
            character_id=char,
            status="completed",
            events_scanned=len(batch),
            actions_applied=applied,
            actions_skipped=skipped,
            actions_rejected=rejected,
            source_keys=source_keys,
            details={"operations": audit_ops},
        )
        return {
            "ok": True,
            "run_id": run_record["id"],
            "scope": scope_str,
            "character_id": char,
            "status": "completed",
            "events_scanned": len(batch),
            "actions_applied": applied,
            "actions_skipped": skipped,
            "actions_rejected": rejected,
            "source_keys": source_keys,
            "operations": audit_ops,
        }


__all__ = [
    "DEFAULT_MEMORY_DREAMING_ENABLED",
    "DreamingOperation",
    "DreamingProposal",
    "MemoryDreamingService",
    "PERSONA_MEMORY_DREAMING_ENABLED_KEY",
    "PROTECTED_OWNER_SOURCES",
]
