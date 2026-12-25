"""SQLite FTS5 + entity/time episodic index over verified authoritative events."""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Iterable
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from ...core.agent_types import MemoryScope, parse_memory_scope
from ...core.storage_accounting import optional_space
from ...core.store import dump
from .daily.models import contains_memory_credential
from .episodic_sources import (
    VALID_SOURCE_KINDS,
    _parse_json_dict,
    _table_columns,
    _table_exists,
    iter_verified_episodic_records,
)
from .live_receipts import non_speech_live_job_sql, private_live_job_sql
from .sources import memory_transaction

_VALID_SOURCE_KIND_SET = frozenset(VALID_SOURCE_KINDS)
_ACCOUNT_STRICT_KINDS = frozenset({"watched_video", "public_comment_receipt", "published_dynamic"})

_CJK_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_ASCII_WORD_RE = re.compile(r"[a-z0-9_]+")
_MIXED_RUN_RE = re.compile(r"[a-z0-9\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_BVID_RE = re.compile(r"BV[0-9A-Za-z]{10}")


def detect_fts5_capabilities(db: sqlite3.Connection) -> dict[str, bool]:
    """Safely probe SQLite FTS5 and tokenizer support on the active connection."""
    caps = {"fts5": False, "unicode61": False, "trigram": False}
    probe = "_fts5_cap_probe"
    try:
        db.execute(f"CREATE VIRTUAL TABLE temp.{probe}_u USING fts5(x, tokenize='unicode61')")
        db.execute(f"DROP TABLE temp.{probe}_u")
        caps["fts5"] = True
        caps["unicode61"] = True
    except sqlite3.OperationalError:
        return caps
    try:
        db.execute(f"CREATE VIRTUAL TABLE temp.{probe}_t USING fts5(x, tokenize='trigram')")
        db.execute(f"DROP TABLE temp.{probe}_t")
        caps["trigram"] = True
    except sqlite3.OperationalError:
        caps["trigram"] = False
    return caps


def _extract_cjk_and_mixed_tokens(text: str, *, include_single_cjk: bool) -> list[str]:
    cleaned = (text or "").strip().casefold()
    if not cleaned:
        return []
    tokens: list[str] = []
    seen: set[str] = set()

    def push(tok: str) -> None:
        if tok and tok not in seen:
            seen.add(tok)
            tokens.append(tok)

    # 1. Pure ASCII identifiers and sub-tokens (e.g. bv1xx411c7md, stardew, req_chat_1).
    for word in _ASCII_WORD_RE.findall(cleaned):
        if len(word) >= 2:
            push(word)
            if "_" in word:
                for part in word.split("_"):
                    if len(part) >= 2:
                        push(part)

    # 2. Pure CJK runs: character bigrams + trigrams (plus single char if requested/isolated).
    for run in _CJK_RUN_RE.findall(cleaned):
        if len(run) == 1:
            if include_single_cjk:
                push(run)
            continue
        for idx in range(len(run) - 1):
            push(run[idx : idx + 2])
        for idx in range(len(run) - 2):
            push(run[idx : idx + 3])
        if len(run) <= 4:
            push(run)

    # 3. Mixed ASCII+CJK runs (e.g. "b站", "第5天", "v2版") around script transitions.
    for run in _MIXED_RUN_RE.findall(cleaned):
        has_cjk = bool(_CJK_CHAR_RE.search(run))
        has_ascii = bool(re.search(r"[a-z0-9]", run))
        if not (has_cjk and has_ascii):
            continue
        for idx in range(len(run) - 1):
            gram2 = run[idx : idx + 2]
            if _CJK_CHAR_RE.search(gram2) and re.search(r"[a-z0-9]", gram2):
                push(gram2)
        for idx in range(len(run) - 2):
            gram3 = run[idx : idx + 3]
            if _CJK_CHAR_RE.search(gram3) and re.search(r"[a-z0-9]", gram3):
                push(gram3)

    return tokens


def tokenize_cjk_for_fts(text: str) -> str:
    """Tokenize Chinese, English, and mixed text into space-delimited FTS5 tokens."""
    return " ".join(_extract_cjk_and_mixed_tokens(text, include_single_cjk=True))


def tokenize_cjk_chars(text: str) -> str:
    """Extract space-separated single CJK characters for single-character fallback lookup."""
    chars: list[str] = []
    seen: set[str] = set()
    for ch in _CJK_CHAR_RE.findall((text or "").casefold()):
        if ch not in seen:
            seen.add(ch)
            chars.append(ch)
    return " ".join(chars)


def _fts_quote(token: str) -> str:
    return '"' + token.replace('"', '""') + '"'


def build_fts_match_query(query: str) -> tuple[str, str]:
    """Build a safe FTS5 MATCH query and target column mode ('tokens', 'chars', or '')."""
    cleaned = (query or "").strip().casefold()
    if not cleaned:
        return "", ""
    tokens = _extract_cjk_and_mixed_tokens(cleaned, include_single_cjk=False)[:28]
    if tokens:
        expr = " OR ".join(f"{{tokens}} : {_fts_quote(tok)}" for tok in tokens)
        return expr, "tokens"
    chars = [ch for ch in _CJK_CHAR_RE.findall(cleaned)][:8]
    if chars:
        expr = " OR ".join(f"{{chars}} : {_fts_quote(ch)}" for ch in chars)
        return expr, "chars"
    raw_single = re.findall(r"[a-z0-9]+", cleaned)
    if raw_single:
        expr = " OR ".join(f"{{raw_text}} : {_fts_quote(tok)}" for tok in raw_single[:8])
        return expr, "raw_text"
    return "", ""


def _canonical_entry_id(source_kind: str, source_key: str) -> str:
    return f"{source_kind}:{source_key}"


def ensure_game_milestones_table(store) -> None:
    """Create the `game_milestones` table if absent."""
    with store.db:
        store.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS game_milestones(
                id TEXT PRIMARY KEY,
                account_id TEXT NOT NULL DEFAULT '',
                character_id TEXT NOT NULL DEFAULT '',
                game_id TEXT NOT NULL DEFAULT '',
                session_id TEXT NOT NULL DEFAULT '',
                scope TEXT NOT NULL DEFAULT 'public' CHECK(scope IN ('owner', 'public')),
                milestone_kind TEXT NOT NULL DEFAULT 'milestone',
                title TEXT NOT NULL DEFAULT '',
                summary TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'confirmed',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                occurred_at REAL NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_game_milestones_lookup
                ON game_milestones(character_id, status, occurred_at DESC);
            """
        )


def record_game_milestone(
    store,
    *,
    source_key: str,
    summary: str,
    game_id: str = "",
    session_id: str = "",
    character_id: str = "",
    account_id: str = "",
    scope: str | MemoryScope = "public",
    milestone_kind: str = "milestone",
    title: str = "",
    status: str = "confirmed",
    metadata: dict[str, Any] | None = None,
    occurred_at: float | None = None,
    index: bool = True,
) -> dict[str, Any]:
    """Persist a game milestone and optionally index it in FTS5 when status is verified."""
    ensure_game_milestones_table(store)
    scope_str = str(parse_memory_scope(scope))
    key = str(source_key or "").strip()
    text = str(summary or "").strip()
    if not key:
        raise ValueError("source_key 不能为空")
    if not text:
        raise ValueError("summary 不能为空")
    now = time.time()
    ts = float(occurred_at if occurred_at is not None else now)
    char = str(character_id or "").strip()
    acct = str(account_id or "").strip()
    gid = str(game_id or "").strip()
    sid = str(session_id or "").strip()
    meta = dict(metadata or {})
    if gid:
        meta.setdefault("game_id", gid)
    if sid:
        meta.setdefault("session_id", sid)
    meta.setdefault("milestone_kind", milestone_kind)

    cols = _table_columns(store.db, "game_milestones")
    with store.db:
        if "milestone_key" in cols and "save_key" in cols:
            store.db.execute(
                "INSERT OR REPLACE INTO game_milestones("
                "account_id, character_id, game_id, session_id, scope, milestone_kind, title, summary, "
                "status, metadata_json, occurred_at, created_at, save_key, milestone_key, kind, updated_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    acct,
                    char,
                    gid,
                    sid,
                    scope_str,
                    milestone_kind,
                    title,
                    text,
                    status,
                    dump(meta),
                    ts,
                    now,
                    "default",
                    key,
                    milestone_kind,
                    ts,
                ),
            )
        else:
            store.db.execute(
                "INSERT OR REPLACE INTO game_milestones("
                "id, account_id, character_id, game_id, session_id, scope, milestone_kind, title, summary, status, metadata_json, occurred_at, created_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, acct, char, gid, sid, scope_str, milestone_kind, title, text, status, dump(meta), ts, now),
            )
    if index and status in {"achieved", "confirmed", "completed", "active", "published"}:
        EpisodicFtsIndex(store).index_entry(
            source_kind="game_milestone",
            source_key=key,
            scope=scope_str,
            character_id=char,
            account_id=acct,
            title=title or gid,
            content=text,
            metadata=meta,
            occurred_at=ts,
        )
    return {
        "id": key,
        "source_kind": "game_milestone",
        "source_key": key,
        "scope": scope_str,
        "character_id": char,
        "account_id": acct,
        "game_id": gid,
        "session_id": sid,
        "title": title,
        "summary": text,
        "status": status,
        "occurred_at": ts,
    }


class EpisodicFtsIndex:
    """Rebuildable SQLite FTS5 + entity/time index for Layer 2 episodic recall."""

    def __init__(self, store) -> None:
        self.store = store
        self._caps = detect_fts5_capabilities(store.db)
        self.fts5_available = bool(self._caps["fts5"])
        self._ensure_tables()

    def capabilities(self) -> dict[str, bool]:
        return dict(self._caps)

    def _ensure_tables(self) -> None:
        with self.store.db:
            self.store.db.executescript(
                """
                CREATE TABLE IF NOT EXISTS memory_episodic_entries(
                    entry_id TEXT PRIMARY KEY,
                    source_kind TEXT NOT NULL,
                    source_key TEXT NOT NULL,
                    scope TEXT NOT NULL CHECK(scope IN ('owner', 'public')),
                    character_id TEXT NOT NULL DEFAULT '',
                    account_id TEXT NOT NULL DEFAULT '',
                    resource TEXT NOT NULL DEFAULT '',
                    root_id TEXT NOT NULL DEFAULT '',
                    author_uid TEXT NOT NULL DEFAULT '',
                    author_name TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    occurred_at REAL NOT NULL DEFAULT 0.0,
                    indexed_at REAL NOT NULL DEFAULT 0.0,
                    UNIQUE(source_kind, source_key)
                );
                CREATE INDEX IF NOT EXISTS idx_episodic_entries_scope
                    ON memory_episodic_entries(scope, character_id, account_id, occurred_at DESC);
                CREATE INDEX IF NOT EXISTS idx_episodic_entries_source
                    ON memory_episodic_entries(source_kind, source_key);
                CREATE INDEX IF NOT EXISTS idx_episodic_entries_resource
                    ON memory_episodic_entries(resource, root_id);
                CREATE TABLE IF NOT EXISTS memory_episodic_tombstones(
                    source_kind TEXT NOT NULL,
                    source_key TEXT NOT NULL,
                    deleted_at REAL NOT NULL,
                    PRIMARY KEY(source_kind, source_key)
                );
                """
            )
            if self.fts5_available:
                self.store.db.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS memory_episodic_fts "
                    "USING fts5(entry_id UNINDEXED, tokens, raw_text, chars, tokenize='unicode61')"
                )

    def count_entries(
        self,
        *,
        scope: str | MemoryScope | None = None,
        character_id: str | None = None,
    ) -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if scope is not None:
            clauses.append("scope=?")
            params.append(str(parse_memory_scope(scope)))
        if character_id is not None:
            clauses.append("character_id=?")
            params.append(str(character_id).strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        row = self.store.one(f"SELECT COUNT(*) AS n FROM memory_episodic_entries {where}", tuple(params))
        return int(row["n"]) if row else 0

    def _upsert_fts_row(self, entry_id: str, searchable: str) -> None:
        if not self.fts5_available:
            return
        self.store.db.execute("DELETE FROM memory_episodic_fts WHERE entry_id=?", (entry_id,))
        tokens = tokenize_cjk_for_fts(searchable)
        raw_text = " ".join((searchable or "").split()).casefold()
        chars = tokenize_cjk_chars(searchable)
        self.store.db.execute(
            "INSERT INTO memory_episodic_fts(entry_id, tokens, raw_text, chars) VALUES(?,?,?,?)",
            (entry_id, tokens, raw_text, chars),
        )

    def index_entry(
        self,
        *,
        source_kind: str,
        source_key: str,
        content: str,
        scope: str | MemoryScope = "public",
        character_id: str = "",
        account_id: str = "",
        resource: str = "",
        root_id: str = "",
        author_uid: str = "",
        author_name: str = "",
        title: str = "",
        metadata: dict[str, Any] | None = None,
        occurred_at: float | None = None,
        entry_id: str | None = None,
        search_text: str | None = None,
    ) -> dict[str, Any]:
        kind = str(source_kind or "").strip()
        if kind not in _VALID_SOURCE_KIND_SET:
            raise ValueError(f"不支持的 episodic source_kind: {kind!r}")
        key = str(source_key or "").strip()
        if not key:
            raise ValueError("source_key 不能为空")
        body = str(content or "").strip()
        if not body:
            raise ValueError("content 不能为空")
        scope_str = str(parse_memory_scope(scope))
        if kind == "owner_chat_turn" and scope_str != "owner":
            raise ValueError("owner_chat_turn 只能写入 owner 作用域")
        if scope_str == "public" and contains_memory_credential(body):
            raise ValueError("公开情景索引不能包含凭据或密钥")
        if kind == "live_spoken_episode" and _table_exists(self.store.db, "jobs") and _table_exists(self.store.db, "events"):
            if self.store.one(f"SELECT 1 WHERE {private_live_job_sql('?')}", (key,)):
                raise ValueError("号主导播记录不可进入情景索引")
            if self.store.one(f"SELECT 1 WHERE {non_speech_live_job_sql('?')}", (key,)):
                raise ValueError("媒体播放回执不可作为台词进入情景索引")

        eid = str(entry_id or _canonical_entry_id(kind, key)).strip()
        char = str(character_id or "").strip()
        acct = str(account_id or "").strip()
        res = str(resource or "").strip()
        root = str(root_id or "").strip()
        auid = str(author_uid or "").strip()
        aname = str(author_name or "").strip()
        ttl = str(title or "").strip()
        meta = dict(metadata or {})
        now = time.time()
        ts = float(occurred_at if occurred_at is not None else now)

        searchable = " ".join(
            part for part in (search_text or body, ttl, res, root, aname, auid, key) if part
        )
        with self.store._lock, memory_transaction(self.store.db):
            if self.store.db.execute(
                "SELECT 1 FROM memory_episodic_tombstones WHERE source_kind=? AND source_key=?", (kind, key)
            ).fetchone():
                raise ValueError("已撤回的来源不能重新索引")
            existing = self.store.db.execute(
                "SELECT entry_id FROM memory_episodic_entries WHERE source_kind=? AND source_key=?",
                (kind, key),
            ).fetchone()
            if existing and existing["entry_id"] != eid and self.fts5_available:
                self.store.db.execute(
                    "DELETE FROM memory_episodic_fts WHERE entry_id=?",
                    (existing["entry_id"],),
                )
            self.store.db.execute(
                "INSERT OR REPLACE INTO memory_episodic_entries("
                "entry_id, source_kind, source_key, scope, character_id, account_id, "
                "resource, root_id, author_uid, author_name, title, content, metadata_json, occurred_at, indexed_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (eid, kind, key, scope_str, char, acct, res, root, auid, aname, ttl, body, dump(meta), ts, now),
            )
            self._upsert_fts_row(eid, searchable)
        return {
            "entry_id": eid,
            "source_kind": kind,
            "source_key": key,
            "scope": scope_str,
            "character_id": char,
            "account_id": acct,
            "resource": res,
            "root_id": root,
            "content": body,
            "occurred_at": ts,
        }

    def delete_by_source(self, source_kind: str, source_key: str, *, tombstone: bool = False) -> int:
        kind = str(source_kind or "").strip()
        key = str(source_key or "").strip()
        if not kind or not key:
            return 0
        with self.store.db:
            rows = self.store.db.execute(
                "SELECT entry_id FROM memory_episodic_entries WHERE source_kind=? AND source_key=?",
                (kind, key),
            ).fetchall()
            deleted = 0
            for row in rows:
                if self.fts5_available:
                    self.store.db.execute("DELETE FROM memory_episodic_fts WHERE entry_id=?", (row["entry_id"],))
                cur = self.store.db.execute(
                    "DELETE FROM memory_episodic_entries WHERE entry_id=?",
                    (row["entry_id"],),
                )
                deleted += int(cur.rowcount or 0)
            if tombstone:
                from .facts import withdraw

                withdraw(self.store.db, kind, key)
                self.store.db.execute(
                    "INSERT OR REPLACE INTO memory_episodic_tombstones(source_kind, source_key, deleted_at) "
                    "VALUES(?,?,?)",
                    (kind, key, time.time()),
                )
        return deleted

    def delete_by_entry_id(self, entry_id: str, *, tombstone: bool = False) -> bool:
        eid = str(entry_id or "").strip()
        if not eid:
            return False
        row = self.store.one(
            "SELECT source_kind, source_key FROM memory_episodic_entries WHERE entry_id=?",
            (eid,),
        )
        if row is None:
            return False
        return self.delete_by_source(row["source_kind"], row["source_key"], tombstone=tombstone) > 0

    def rebuild_from_store(self, *, clear_tombstones: bool = False) -> dict[str, int]:
        """Rebuild the entire FTS5 episodic index cleanly from authoritative SQLite tables."""
        file = self.store.one("SELECT file FROM pragma_database_list WHERE name='main'")["file"]
        path = Path(file) if file else None
        budget = optional_space(path, max(1, path.stat().st_size), store=self.store) if path else nullcontext(True)
        with budget as admitted, self.store._lock, memory_transaction(self.store.db):
            if not admitted:
                raise ValueError("存储空间不足，已保留现有索引")
            # The legacy flag cannot revoke a withdrawal, even on full rebuild.
            self.store.db.execute("DELETE FROM memory_episodic_entries")
            if self.fts5_available:
                self.store.db.execute("DELETE FROM memory_episodic_fts")

            records = iter_verified_episodic_records(self.store, respect_tombstones=True)
            counts: dict[str, int] = {kind: 0 for kind in VALID_SOURCE_KINDS}
            now = time.time()
            for rec in records:
                if rec["scope"] == "public" and contains_memory_credential(rec["content"]):
                    continue
                self.store.db.execute(
                    "INSERT OR REPLACE INTO memory_episodic_entries("
                    "entry_id, source_kind, source_key, scope, character_id, account_id, "
                    "resource, root_id, author_uid, author_name, title, content, metadata_json, occurred_at, indexed_at"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        rec["entry_id"],
                        rec["source_kind"],
                        rec["source_key"],
                        rec["scope"],
                        rec["character_id"],
                        rec["account_id"],
                        rec["resource"],
                        rec["root_id"],
                        rec["author_uid"],
                        rec["author_name"],
                        rec["title"],
                        rec["content"],
                        dump(rec["metadata"]),
                        rec["occurred_at"],
                        now,
                    ),
                )
                searchable = " ".join(
                    part
                    for part in (
                        rec.get("search_text") or rec["content"],
                        rec["title"],
                        rec["resource"],
                        rec["root_id"],
                        rec["author_name"],
                        rec["author_uid"],
                        rec["source_key"],
                    )
                    if part
                )
                self._upsert_fts_row(rec["entry_id"], searchable)
                counts[rec["source_kind"]] = counts.get(rec["source_kind"], 0) + 1
        counts["total"] = sum(counts[k] for k in VALID_SOURCE_KINDS)
        return counts

    def search(
        self,
        query: str = "",
        *,
        scope: str | MemoryScope = "owner",
        character_id: str = "",
        account_id: str = "",
        days: int | None = 14,
        start_ts: float | None = None,
        end_ts: float | None = None,
        resource: str | None = None,
        root_id: str | None = None,
        source_kinds: Iterable[str] | None = None,
        private_owner: str | None = None,
        include_public_in_owner: bool = True,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        """Search indexed episodic entries with strict scope/entity/date filtering and hybrid ranking."""
        scope_str = str(parse_memory_scope(scope))
        char = str(character_id or "").strip()
        acct = str(account_id or "").strip()
        res = str(resource or "").strip()
        root = str(root_id or "").strip()
        max_items = max(1, min(int(limit), 50))
        now = time.time()

        effective_start = start_ts
        if effective_start is None and days is not None:
            effective_start = now - max(1, min(int(days), 3650)) * 86400

        clauses: list[str] = []
        params: list[Any] = []

        if scope_str == "public":
            clauses.append("e.scope='public'")
        elif include_public_in_owner:
            clauses.append("e.scope IN ('owner', 'public')")
        else:
            clauses.append("e.scope='owner'")

        if char:
            clauses.append("e.character_id=?")
            params.append(char)

        if acct:
            strict_placeholders = ",".join("?" for _ in _ACCOUNT_STRICT_KINDS)
            clauses.append(
                f"(e.account_id=? OR (e.account_id='' AND e.source_kind NOT IN ({strict_placeholders})))"
            )
            params.extend((acct, *sorted(_ACCOUNT_STRICT_KINDS)))

        if private_owner:
            clauses.append(
                "(e.source_kind!='owner_chat_turn' OR COALESCE(json_extract(e.metadata_json,'$.owner_source'), ?) = ?)"
            )
            params.extend((private_owner, private_owner))

        if effective_start is not None:
            clauses.append("e.occurred_at>=?")
            params.append(float(effective_start))
        if end_ts is not None:
            clauses.append("e.occurred_at<?")
            params.append(float(end_ts))
        if res:
            clauses.append("e.resource=?")
            params.append(res)
        if root:
            clauses.append("e.root_id=?")
            params.append(root)
        if source_kinds is not None:
            kind_list = [str(k) for k in source_kinds]
            if not kind_list:
                return []
            placeholders = ",".join("?" for _ in kind_list)
            clauses.append(f"e.source_kind IN ({placeholders})")
            params.extend(kind_list)
        if _table_exists(self.store.db, "jobs") and _table_exists(self.store.db, "events"):
            clauses.append(f"(e.source_kind!='live_spoken_episode' OR NOT {private_live_job_sql('e.source_key')})")
            clauses.append(f"(e.source_kind!='live_spoken_episode' OR NOT {non_speech_live_job_sql('e.source_key')})")
        clauses.append(
            "(e.source_kind!='live_spoken_episode' OR "
            "COALESCE(json_extract(e.metadata_json, '$.event_id'), '') NOT GLOB 'voice:*')"
        )

        filter_sql = " AND ".join(clauses) if clauses else "1=1"
        cleaned_query = (query or "").strip()
        needle = cleaned_query.casefold()
        fts_expr, _ = build_fts_match_query(cleaned_query)

        rows: list[dict[str, Any]] = []
        if cleaned_query and self.fts5_available and fts_expr:
            sql = (
                "SELECT e.*, bm25(memory_episodic_fts) AS raw_bm25 "
                "FROM memory_episodic_fts f "
                "JOIN memory_episodic_entries e ON e.entry_id = f.entry_id "
                f"WHERE memory_episodic_fts MATCH ? AND {filter_sql} "
                "ORDER BY raw_bm25 ASC, e.occurred_at DESC "
                "LIMIT ?"
            )
            try:
                rows = self.store.all(sql, (fts_expr, *params, max(max_items * 6, 48)))
            except sqlite3.OperationalError:
                rows = []
        elif not cleaned_query:
            sql = (
                "SELECT e.*, 0.0 AS raw_bm25 FROM memory_episodic_entries e "
                f"WHERE {filter_sql} ORDER BY e.occurred_at DESC, e.entry_id DESC LIMIT ?"
            )
            rows = self.store.all(sql, (*params, max(max_items * 4, 32)))

        # Safe SQL fallback when FTS5 is unavailable on host SQLite.
        if cleaned_query and not self.fts5_available:
            query_tokens = _extract_cjk_and_mixed_tokens(cleaned_query, include_single_cjk=True)
            terms = query_tokens[:16] or [needle]
            term_sql = " OR ".join("instr(lower(e.content || ' ' || e.title || ' ' || e.resource || ' ' || e.author_name), ?) > 0" for _ in terms)
            sql = (
                "SELECT e.*, 0.0 AS raw_bm25 FROM memory_episodic_entries e "
                f"WHERE {filter_sql} AND ({term_sql}) ORDER BY e.occurred_at DESC LIMIT ?"
            )
            rows = self.store.all(sql, (*params, *terms, max(max_items * 6, 48)))

        if not rows:
            return []

        bvids_in_query = {b.casefold() for b in _BVID_RE.findall(cleaned_query)}
        query_tokens = _extract_cjk_and_mixed_tokens(cleaned_query, include_single_cjk=True)

        ranked: list[tuple[float, float, str, dict[str, Any]]] = []
        for row in rows:
            meta = _parse_json_dict(row.get("metadata_json"))
            content = str(row["content"])
            title = str(row.get("title") or "")
            row_res = str(row.get("resource") or "")
            row_root = str(row.get("root_id") or "")
            author_name = str(row.get("author_name") or "")
            haystack = f"{content} {title} {row_res} {row_root} {author_name}".casefold()

            raw_bm25 = float(row.get("raw_bm25") or 0.0)
            # In SQLite FTS5, bm25() returns negative scores; more negative = stronger match.
            bm25_score = max(0.0, -raw_bm25)

            exact_boost = 0.0
            if needle:
                if needle in haystack:
                    exact_boost += 4.0 + min(len(needle), 24) * 0.25
                if row_res and row_res.casefold() in bvids_in_query:
                    exact_boost += 8.0
                if row_res and row_res.casefold() == needle:
                    exact_boost += 8.0
                if row.get("source_key", "").casefold() == needle:
                    exact_boost += 6.0
                matched_tokens = sum(1 for tok in query_tokens if tok in haystack)
                exact_boost += matched_tokens * 0.6

            ts = float(row.get("occurred_at") or 0.0)
            age_days = max(0.0, (now - ts) / 86400.0) if ts > 0 else 365.0
            recency_score = 1.5 / (1.0 + age_days / 7.0)

            hybrid_score = bm25_score + exact_boost + recency_score
            # If query was given and nothing matched at all in haystack/bm25 (e.g. edge token), skip.
            if needle and bm25_score <= 0.0 and exact_boost <= 0.0:
                continue

            item = {
                "entry_id": row["entry_id"],
                "source_kind": row["source_kind"],
                "source_key": row["source_key"],
                "scope": row["scope"],
                "character_id": row["character_id"],
                "account_id": row["account_id"],
                "resource": row_res,
                "root_id": row_root,
                "author_uid": row.get("author_uid") or "",
                "author_name": author_name,
                "title": title,
                "content": content,
                "metadata": meta,
                "occurred_at": ts,
                "bm25": round(raw_bm25, 6),
                "score": round(hybrid_score, 6),
            }
            ranked.append((hybrid_score, ts, row["entry_id"], item))

        ranked.sort(key=lambda entry: (-entry[0], -entry[1], entry[2]))
        return [entry[3] for entry in ranked[:max_items]]


__all__ = [
    "EpisodicFtsIndex",
    "VALID_SOURCE_KINDS",
    "build_fts_match_query",
    "detect_fts5_capabilities",
    "ensure_game_milestones_table",
    "iter_verified_episodic_records",
    "record_game_milestone",
    "tokenize_cjk_chars",
    "tokenize_cjk_for_fts",
]
