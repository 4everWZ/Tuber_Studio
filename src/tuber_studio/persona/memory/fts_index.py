"""SQLite FTS5 + entity/time episodic index over verified authoritative events."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Iterable
from typing import Any

from ...core.agent_types import MemoryScope, parse_memory_scope
from ...core.store import dump
from ...infra.platforms.bilibili.urls import comment_href
from .daily.models import contains_memory_credential
from .live_receipts import PRIVATE_LIVE_VOICE_PLATFORM, private_live_job_sql

VALID_SOURCE_KINDS: tuple[str, ...] = (
    "owner_chat_turn",
    "live_spoken_episode",
    "game_milestone",
    "watched_video",
    "public_comment_receipt",
    "published_dynamic",
)
_VALID_SOURCE_KIND_SET = frozenset(VALID_SOURCE_KINDS)
_ACCOUNT_STRICT_KINDS = frozenset({"watched_video", "public_comment_receipt", "published_dynamic"})

_CJK_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_ASCII_WORD_RE = re.compile(r"[a-z0-9_]+")
_MIXED_RUN_RE = re.compile(r"[a-z0-9\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_DYNAMIC_ID_RE = re.compile(r"^[1-9][0-9]{0,19}$")
_BVID_RE = re.compile(r"BV[0-9A-Za-z]{10}")


def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        is not None
    )


def _table_columns(db: sqlite3.Connection, table: str) -> set[str]:
    if not _table_exists(db, table):
        return set()
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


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


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _canonical_entry_id(source_kind: str, source_key: str) -> str:
    return f"{source_kind}:{source_key}"


def _after_cursor(
    ts: float,
    source_key: str,
    after_cursors: dict[str, tuple[float, str]] | None,
    source_kind: str,
) -> bool:
    if not after_cursors or source_kind not in after_cursors:
        return True
    last_ts, last_key = after_cursors[source_kind]
    if ts > last_ts:
        return True
    if ts == last_ts and source_key > last_key:
        return True
    return False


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


def _extract_video_excerpt(material: dict[str, Any]) -> str:
    fragments: list[str] = []
    meta = material.get("metadata") if isinstance(material.get("metadata"), dict) else {}
    desc = str(meta.get("desc") or "").strip()
    if desc:
        fragments.append(desc[:140])
    for key in ("summary", "transcript"):
        val = material.get(key)
        if isinstance(val, str) and val.strip():
            fragments.append(val.strip()[:160])
    for sub_key in ("subtitles", "captions", "parts"):
        raw_items = material.get(sub_key)
        if isinstance(raw_items, list):
            for entry in raw_items[:6]:
                if isinstance(entry, dict):
                    txt = str(entry.get("text") or entry.get("content") or "").strip()
                    if txt:
                        fragments.append(txt[:100])
                    sub_list = entry.get("subtitles") or entry.get("lines")
                    if isinstance(sub_list, list):
                        for line in sub_list[:4]:
                            if isinstance(line, dict) and str(line.get("text") or "").strip():
                                fragments.append(str(line["text"]).strip()[:80])
                elif isinstance(entry, str) and entry.strip():
                    fragments.append(entry.strip()[:100])
    return " ".join(fragments)[:320]


def iter_verified_episodic_records(
    store,
    *,
    source_kinds: Iterable[str] | None = None,
    after_cursors: dict[str, tuple[float, str]] | None = None,
    scope: str | MemoryScope | None = None,
    character_id: str = "",
    account_id: str = "",
    private_owner: str | None = None,
    respect_tombstones: bool = True,
) -> list[dict[str, Any]]:
    """Read ONLY verified, delivered/played/executed episodic records from authoritative SQLite tables."""
    db = store.db
    kinds = set(source_kinds) if source_kinds is not None else set(VALID_SOURCE_KINDS)
    scope_str = str(parse_memory_scope(scope)) if scope is not None else None
    char = str(character_id or "").strip()
    acct = str(account_id or "").strip()

    tombstones: set[tuple[str, str]] = set()
    if respect_tombstones and _table_exists(db, "memory_episodic_tombstones"):
        for row in store.all("SELECT source_kind, source_key FROM memory_episodic_tombstones"):
            tombstones.add((str(row["source_kind"]), str(row["source_key"])))

    cleared_requests: set[str] = set()
    if _table_exists(db, "operator_chat_cleared_requests"):
        cleared_requests = {
            str(r["request_id"]) for r in store.all("SELECT request_id FROM operator_chat_cleared_requests")
        }

    legacy_deleted_turns: set[tuple[str, str]] = set()
    if _table_exists(db, "memory_source_tombstones"):
        for row in store.all("SELECT character, source_key FROM memory_source_tombstones"):
            legacy_deleted_turns.add((str(row["character"]), str(row["source_key"])))

    records: list[dict[str, Any]] = []

    # 1. owner_chat_turn (`operator_chat_turns`) — strictly owner scope.
    if (
        "owner_chat_turn" in kinds
        and scope_str != "public"
        and _table_exists(db, "operator_chat_turns")
    ):
        sql = "SELECT request_id, character_id, message, result, created_at FROM operator_chat_turns WHERE 1=1"
        params: list[Any] = []
        if char:
            sql += " AND character_id=?"
            params.append(char)
        sql += " ORDER BY created_at ASC, request_id ASC"
        for row in store.all(sql, tuple(params)):
            req_id = str(row["request_id"])
            if req_id in cleared_requests:
                continue
            if (row["character_id"], f"turn:{req_id}") in legacy_deleted_turns:
                continue
            if ("owner_chat_turn", req_id) in tombstones:
                continue
            saved = _parse_json_dict(row.get("result"))
            if not saved or saved.get("temporary") or saved.get("hidden"):
                continue
            row_owner = saved.get("owner_source") or saved.get("private_owner")
            if private_owner and row_owner not in (None, "", private_owner):
                continue
            row_acct = str(saved.get("account_id") or "")
            if acct and row_acct and row_acct != acct and saved.get("private_owner") != (private_owner or acct):
                continue
            user_msg = str(row.get("message") or "").strip()
            reply = "" if saved.get("fictional_life") else str(saved.get("reply_text") or "").strip()
            if not user_msg and not reply:
                continue
            ts = float(row.get("created_at") or 0.0)
            if not _after_cursor(ts, req_id, after_cursors, "owner_chat_turn"):
                continue
            text = f"过往私聊：{user_msg[:220]}" + (f" -> 回复：{reply[:260]}" if reply else "")
            records.append(
                {
                    "entry_id": f"chat:{req_id}",
                    "source_kind": "owner_chat_turn",
                    "source_key": req_id,
                    "scope": "owner",
                    "character_id": str(row.get("character_id") or ""),
                    "account_id": row_acct,
                    "resource": "",
                    "root_id": "",
                    "author_uid": "",
                    "author_name": "",
                    "title": "",
                    "content": text,
                    "search_text": f"{user_msg} {reply}",
                    "metadata": {
                        "origin": "operator_chat",
                        "request_id": req_id,
                        "user_text": user_msg[:400],
                        "reply_text": reply[:500],
                        "owner_source": saved.get("owner_source"),
                        "private_owner": saved.get("private_owner"),
                    },
                    "occurred_at": ts,
                }
            )

    # 2. live_spoken_episode (confirmed `jobs.status = 'completed'` + fallback `conversations`).
    if "live_spoken_episode" in kinds:
        seen_job_ids: set[str] = set()
        if _table_exists(db, "jobs") and _table_exists(db, "events"):
            answer_check = "j.answer_check" if "answer_check" in _table_columns(db, "jobs") else "'{}'"
            sql = (
                "SELECT j.id AS job_id, j.session_id, j.character_id, j.text AS spoken_text, "
                f"j.updated_at, j.created_at, e.event_id, e.payload, {answer_check} AS answer_check "
                "FROM jobs j JOIN events e ON e.id = j.event_id "
                "WHERE j.status = 'completed'"
            )
            params = []
            if char:
                sql += " AND j.character_id=?"
                params.append(char)
            sql += " ORDER BY COALESCE(j.updated_at, j.created_at) ASC, j.id ASC"
            for row in store.all(sql, tuple(params)):
                job_id = str(row["job_id"])
                seen_job_ids.add(job_id)
                if ("live_spoken_episode", job_id) in tombstones:
                    continue
                payload = _parse_json_dict(row.get("payload"))
                ev_type = str(payload.get("type") or "chat")
                if (
                    ev_type == "song" or payload.get("platform") == PRIVATE_LIVE_VOICE_PLATFORM
                    or _parse_json_dict(row.get("answer_check")).get("fictional_life")
                ):
                    continue
                spoken = str(row.get("spoken_text") or "").strip()
                if not spoken:
                    continue
                user_text = str(payload.get("text") or "").strip()
                if ev_type == "idle" and not user_text:
                    # Confirmed spoken idle monologues can still be indexed as spoken episodes.
                    pass
                row_acct = str(payload.get("account_id") or "")
                if acct and row_acct and row_acct != acct:
                    continue
                speaker = str(payload.get("display_name") or "").strip()
                speaker_uid = str(payload.get("platform_user_id") or payload.get("uid") or "").strip()
                session_id = str(row.get("session_id") or "")
                ts = float(row.get("updated_at") or row.get("created_at") or 0.0)
                if not _after_cursor(ts, job_id, after_cursors, "live_spoken_episode"):
                    continue
                if user_text:
                    prefix = f"直播回应（{speaker or '观众'}）：{user_text[:140]} -> 播报："
                else:
                    prefix = "直播播报："
                content = f"{prefix}{spoken[:320]}"
                records.append(
                    {
                        "entry_id": f"live:{job_id}",
                        "source_kind": "live_spoken_episode",
                        "source_key": job_id,
                        "scope": "public",
                        "character_id": str(row.get("character_id") or ""),
                        "account_id": row_acct,
                        "resource": "",
                        "root_id": "",
                        "author_uid": speaker_uid,
                        "author_name": speaker,
                        "title": session_id,
                        "content": content,
                        "search_text": f"{speaker} {user_text} {spoken} {session_id}",
                        "metadata": {
                            "origin": "live_spoken_episode",
                            "job_id": job_id,
                            "session_id": session_id,
                            "event_id": str(payload.get("event_id") or row.get("event_id") or ""),
                            "event_type": ev_type,
                            "speaker": speaker or "观众",
                            "user_text": user_text[:240],
                            "spoken_text": spoken[:400],
                        },
                        "occurred_at": ts,
                    }
                )
        if _table_exists(db, "conversations"):
            sql = "SELECT id, session_id, character_id, event_text, reply_text, job_id, created_at FROM conversations WHERE 1=1"
            if _table_exists(db, "jobs") and _table_exists(db, "events"):
                sql += f" AND NOT {private_live_job_sql('conversations.job_id')}"
            params = []
            if char:
                sql += " AND character_id=?"
                params.append(char)
            sql += " ORDER BY created_at ASC, id ASC"
            for row in store.all(sql, tuple(params)):
                job_id = str(row.get("job_id") or "")
                if job_id and job_id in seen_job_ids:
                    continue
                skey = job_id or f"conv:{row['id']}"
                if ("live_spoken_episode", skey) in tombstones:
                    continue
                spoken = str(row.get("reply_text") or "").strip()
                user_text = str(row.get("event_text") or "").strip()
                if not spoken:
                    continue
                ts = float(row.get("created_at") or 0.0)
                if not _after_cursor(ts, skey, after_cursors, "live_spoken_episode"):
                    continue
                session_id = str(row.get("session_id") or "")
                content = (
                    f"直播回应：{user_text[:140]} -> 播报：{spoken[:320]}"
                    if user_text
                    else f"直播播报：{spoken[:320]}"
                )
                records.append(
                    {
                        "entry_id": f"live:{skey}",
                        "source_kind": "live_spoken_episode",
                        "source_key": skey,
                        "scope": "public",
                        "character_id": str(row.get("character_id") or ""),
                        "account_id": "",
                        "resource": "",
                        "root_id": "",
                        "author_uid": "",
                        "author_name": "",
                        "title": session_id,
                        "content": content,
                        "search_text": f"{user_text} {spoken} {session_id}",
                        "metadata": {
                            "origin": "live_spoken_episode",
                            "job_id": job_id or None,
                            "session_id": session_id,
                            "user_text": user_text[:240],
                            "spoken_text": spoken[:400],
                        },
                        "occurred_at": ts,
                    }
                )

    # 3. game_milestone (`game_milestones` table + confirmed `kv` simulation_handoff:* receipts).
    if "game_milestone" in kinds:
        seen_game_keys: set[str] = set()
        if _table_exists(db, "game_milestones"):
            cols = _table_columns(db, "game_milestones")
            status_clause = (
                "status IN ('achieved','confirmed','completed','active','published')"
                if "status" in cols
                else "1=1"
            )
            if "milestone_key" in cols:
                status_clause += " AND milestone_key != '__active_goal__'"
            if "kind" in cols:
                status_clause += " AND kind != 'goal'"
            scope_expr = "scope" if "scope" in cols else "'public' AS scope"
            acct_expr = "account_id" if "account_id" in cols else "'' AS account_id"
            char_expr = "character_id" if "character_id" in cols else "'' AS character_id"
            game_expr = "game_id" if "game_id" in cols else "'' AS game_id"
            sess_expr = "session_id" if "session_id" in cols else "'' AS session_id"
            title_expr = "title" if "title" in cols else "'' AS title"
            kind_expr = "milestone_kind" if "milestone_kind" in cols else "'milestone' AS milestone_kind"
            meta_expr = "metadata_json" if "metadata_json" in cols else "'{}' AS metadata_json"
            mkey_expr = "milestone_key" if "milestone_key" in cols else "'' AS milestone_key"
            ts_parts = [c for c in ("NULLIF(occurred_at, 0.0)", "updated_at", "created_at") if c.split("(")[-1].split(",")[0] in cols]
            ts_expr = f"COALESCE({', '.join(ts_parts)}, 0.0) AS occurred_at" if ts_parts else "0.0 AS occurred_at"
            sql = (
                f"SELECT id, {mkey_expr}, {acct_expr}, {char_expr}, {game_expr}, {sess_expr}, {scope_expr}, "
                f"{kind_expr}, {title_expr}, summary, {meta_expr}, {ts_expr} "
                f"FROM game_milestones WHERE {status_clause}"
            )
            params = []
            if char and "character_id" in cols:
                sql += " AND character_id=?"
                params.append(char)
            sql += " ORDER BY occurred_at ASC, id ASC"
            for row in store.all(sql, tuple(params)):
                raw_mkey = str(row.get("milestone_key") or "").strip() if "milestone_key" in cols else ""
                skey = raw_mkey or str(row["id"])
                seen_game_keys.add(skey)
                if ("game_milestone", skey) in tombstones:
                    continue
                row_scope = str(row.get("scope") or "public")
                if row_scope not in {"owner", "public"}:
                    row_scope = "public"
                if scope_str == "public" and row_scope != "public":
                    continue
                row_acct = str(row.get("account_id") or "")
                if acct and row_acct and row_acct != acct:
                    continue
                summary = str(row.get("summary") or "").strip()
                if not summary:
                    continue
                ts = float(row.get("occurred_at") or 0.0)
                if not _after_cursor(ts, skey, after_cursors, "game_milestone"):
                    continue
                meta = _parse_json_dict(row.get("metadata_json"))
                game_id = str(row.get("game_id") or meta.get("game_id") or "")
                title = str(row.get("title") or game_id)
                records.append(
                    {
                        "entry_id": f"game:{skey}",
                        "source_kind": "game_milestone",
                        "source_key": skey,
                        "scope": row_scope,
                        "character_id": str(row.get("character_id") or ""),
                        "account_id": row_acct,
                        "resource": "",
                        "root_id": "",
                        "author_uid": "",
                        "author_name": "",
                        "title": title,
                        "content": summary,
                        "search_text": f"{title} {game_id} {summary}",
                        "metadata": {
                            **meta,
                            "origin": "game_milestone",
                            "game_id": game_id,
                            "session_id": str(row.get("session_id") or meta.get("session_id") or ""),
                            "milestone_kind": str(row.get("milestone_kind") or "milestone"),
                        },
                        "occurred_at": ts,
                    }
                )

        if _table_exists(db, "kv"):
            for row in store.all("SELECT key, value FROM kv WHERE key LIKE 'simulation_handoff:%' ORDER BY key ASC"):
                raw_key = str(row["key"])
                skey = f"handoff:{raw_key.removeprefix('simulation_handoff:')}"
                if skey in seen_game_keys or ("game_milestone", skey) in tombstones:
                    continue
                val = _parse_json_dict(row.get("value"))
                res = val.get("result") if isinstance(val.get("result"), dict) else {}
                if not res or res.get("error"):
                    continue
                state_summary = str(res.get("state") or res.get("summary") or "").strip()
                if not state_summary:
                    continue
                ts = float(res.get("timestamp") or 0.0)
                if not _after_cursor(ts, skey, after_cursors, "game_milestone"):
                    continue
                game_id = str(val.get("game") or res.get("game") or "")
                action = str(val.get("requested_action") or res.get("action") or "")
                content = f"游戏里程碑（{game_id or '游戏'}·{action or 'step'}）：{state_summary[:320]}"
                records.append(
                    {
                        "entry_id": f"game:{skey}",
                        "source_kind": "game_milestone",
                        "source_key": skey,
                        "scope": "public",
                        "character_id": char,
                        "account_id": "",
                        "resource": "",
                        "root_id": "",
                        "author_uid": "",
                        "author_name": "",
                        "title": game_id,
                        "content": content,
                        "search_text": f"{game_id} {action} {state_summary}",
                        "metadata": {
                            "origin": "game_milestone",
                            "game_id": game_id,
                            "action": action,
                        },
                        "occurred_at": ts,
                    }
                )

    # 4. watched_video (`browsing_video_progress`).
    if "watched_video" in kinds and _table_exists(db, "browsing_video_progress"):
        cols = _table_columns(db, "browsing_video_progress")
        read_col = "read_state" if "read_state" in cols else "'' AS read_state"
        sql = (
            f"SELECT account_id, character_id, bvid, material, {read_col}, updated_at "
            "FROM browsing_video_progress WHERE 1=1"
        )
        params = []
        if char:
            sql += " AND character_id=?"
            params.append(char)
        if acct:
            sql += " AND account_id=?"
            params.append(acct)
        sql += " ORDER BY updated_at ASC, bvid ASC"
        for row in store.all(sql, tuple(params)):
            read_state = str(row.get("read_state") or "").strip().casefold()
            if read_state in {"pending", "failed", "unread", "cancelled", "error"}:
                continue
            bvid = str(row.get("bvid") or "").strip()
            row_acct = str(row.get("account_id") or "")
            row_char = str(row.get("character_id") or "")
            skey = f"{row_acct}:{row_char}:{bvid}"
            if ("watched_video", skey) in tombstones:
                continue
            material = _parse_json_dict(row.get("material"))
            meta = material.get("metadata") if isinstance(material.get("metadata"), dict) else {}
            title = str(meta.get("title") or "").strip()
            if not bvid and not title:
                continue
            author = str(
                meta.get("author")
                or (meta.get("owner") or {}).get("name")
                or ""
            ).strip()
            excerpt = _extract_video_excerpt(material)
            ts = float(row.get("updated_at") or 0.0)
            if not _after_cursor(ts, skey, after_cursors, "watched_video"):
                continue
            content = f"看过视频 {bvid}" + (f"《{title}》" if title else "")
            if author:
                content += f"（UP主：{author}）"
            if excerpt:
                content += f"：{excerpt}"
            records.append(
                {
                    "entry_id": f"video:{skey}",
                    "source_kind": "watched_video",
                    "source_key": skey,
                    "scope": "public",
                    "character_id": row_char,
                    "account_id": row_acct,
                    "resource": bvid,
                    "root_id": "",
                    "author_uid": str((meta.get("owner") or {}).get("mid") or ""),
                    "author_name": author,
                    "title": title,
                    "content": content,
                    "search_text": f"{bvid} {title} {author} {excerpt}",
                    "metadata": {
                        "origin": "watched_video",
                        "bvid": bvid,
                        "title": title,
                        "author": author,
                        "read_state": read_state or "viewed",
                        "href": f"https://www.bilibili.com/video/{bvid}" if bvid else None,
                    },
                    "occurred_at": ts,
                }
            )

    # 5. public_comment_receipt (`browsing_comment_timeline` + published `browsing_intents` + published `drafts`).
    if "public_comment_receipt" in kinds:
        if _table_exists(db, "browsing_comment_timeline"):
            sql = (
                "SELECT account_id, character_id, resource, root_id, comment_id, author_uid, author_name, text, created_at "
                "FROM browsing_comment_timeline WHERE 1=1"
            )
            params = []
            if char:
                sql += " AND character_id=?"
                params.append(char)
            if acct:
                sql += " AND account_id=?"
                params.append(acct)
            sql += " ORDER BY COALESCE(created_at, 0) ASC, comment_id ASC"
            for row in store.all(sql, tuple(params)):
                body = str(row.get("text") or "").strip()
                if not body:
                    continue
                row_acct = str(row.get("account_id") or "")
                row_char = str(row.get("character_id") or "")
                res = str(row.get("resource") or "")
                root = str(row.get("root_id") or "")
                cid = str(row.get("comment_id") or "")
                skey = f"timeline:{row_acct}:{row_char}:{res}:{cid}"
                if ("public_comment_receipt", skey) in tombstones:
                    continue
                ts = float(row.get("created_at") or 0.0)
                if not _after_cursor(ts, skey, after_cursors, "public_comment_receipt"):
                    continue
                author_uid = str(row.get("author_uid") or "").strip()
                author = str(row.get("author_name") or author_uid or "未知作者").strip()
                records.append(
                    {
                        "entry_id": f"comment:{res}:{cid}",
                        "source_kind": "public_comment_receipt",
                        "source_key": skey,
                        "scope": "public",
                        "character_id": row_char,
                        "account_id": row_acct,
                        "resource": res,
                        "root_id": root,
                        "author_uid": author_uid,
                        "author_name": author,
                        "title": "",
                        "content": f"{author}在{res}楼#{root}的评论原文：{body}",
                        "search_text": f"{author} {res} {body}",
                        "metadata": {
                            "origin": "public_comment",
                            "resource": res,
                            "root_id": root,
                            "comment_id": cid,
                            "author_name": author,
                            "author_uid": author_uid or None,
                        },
                        "occurred_at": ts,
                    }
                )

        if _table_exists(db, "browsing_intents"):
            cols = _table_columns(db, "browsing_intents")
            vis_col = "visibility" if "visibility" in cols else "'' AS visibility"
            sql = (
                f"SELECT id, account_id, character_id, kind, status, text, target, receipt, {vis_col}, "
                "created_at, updated_at FROM browsing_intents "
                "WHERE status='published' AND kind IN ('top_level', 'reply_public')"
            )
            params = []
            if char:
                sql += " AND character_id=?"
                params.append(char)
            if acct:
                sql += " AND account_id=?"
                params.append(acct)
            sql += " ORDER BY COALESCE(updated_at, created_at) ASC, id ASC"
            for row in store.all(sql, tuple(params)):
                if str(row.get("visibility") or "") == "self_only":
                    continue
                body = str(row.get("text") or "").strip()
                if not body:
                    continue
                skey = f"intent:{row['id']}"
                if ("public_comment_receipt", skey) in tombstones:
                    continue
                ts = float(row.get("updated_at") or row.get("created_at") or 0.0)
                if not _after_cursor(ts, skey, after_cursors, "public_comment_receipt"):
                    continue
                target = _parse_json_dict(row.get("target"))
                receipt = _parse_json_dict(row.get("receipt"))
                res = str(target.get("resource") or target.get("bvid") or "")
                root = str(target.get("root_id") or target.get("thread_id") or target.get("root") or "")
                receipt_id = str(receipt.get("rpid") or receipt.get("comment_id") or row["id"])
                row_acct = str(row.get("account_id") or "")
                href = comment_href(res, receipt_id) if res and receipt_id.isdigit() else None
                records.append(
                    {
                        "entry_id": f"reply:intent:{row['id']}",
                        "source_kind": "public_comment_receipt",
                        "source_key": skey,
                        "scope": "public",
                        "character_id": str(row.get("character_id") or ""),
                        "account_id": row_acct,
                        "resource": res,
                        "root_id": root,
                        "author_uid": row_acct,
                        "author_name": "",
                        "title": "",
                        "content": f"已发公开评论（{res or 'B站'}）：{body[:360]}",
                        "search_text": f"{res} {body}",
                        "metadata": {
                            "origin": "published_reply",
                            "receipt_id": receipt_id,
                            "resource": res,
                            "root_id": root,
                            "href": href,
                        },
                        "occurred_at": ts,
                    }
                )

        if _table_exists(db, "drafts"):
            d_cols = _table_columns(db, "drafts")
            has_comments = _table_exists(db, "comments")
            vis_col = "d.visibility" if "visibility" in d_cols else "'' AS visibility"
            acct_col = "d.account_id" if "account_id" in d_cols else "'' AS account_id"
            join_clause = "LEFT JOIN comments c ON c.id = d.comment_id" if has_comments else ""
            res_cols = "c.video_id, c.thread_id" if has_comments else "'' AS video_id, '' AS thread_id"
            sql = (
                f"SELECT d.id, d.comment_id, d.text, d.character_id, d.receipt, {acct_col}, {vis_col}, "
                f"d.created_at, d.updated_at, {res_cols} "
                f"FROM drafts d {join_clause} WHERE d.status='published'"
            )
            params = []
            if char:
                sql += " AND d.character_id=?"
                params.append(char)
            if acct and "account_id" in d_cols:
                sql += " AND d.account_id=?"
                params.append(acct)
            sql += " ORDER BY COALESCE(d.updated_at, d.created_at) ASC, d.id ASC"
            for row in store.all(sql, tuple(params)):
                if str(row.get("visibility") or "") == "self_only":
                    continue
                body = str(row.get("text") or "").strip()
                if not body:
                    continue
                skey = f"draft:{row['id']}"
                if ("public_comment_receipt", skey) in tombstones:
                    continue
                receipt = _parse_json_dict(row.get("receipt"))
                receipt_id = str(receipt.get("rpid") or receipt.get("comment_id") or "")
                row_acct = str(row.get("account_id") or receipt.get("account_id") or "")
                if acct and row_acct and row_acct != acct:
                    continue
                ts = float(row.get("updated_at") or row.get("created_at") or 0.0)
                if not _after_cursor(ts, skey, after_cursors, "public_comment_receipt"):
                    continue
                res = str(row.get("video_id") or "")
                root = str(row.get("thread_id") or "")
                records.append(
                    {
                        "entry_id": f"reply:draft:{row['id']}",
                        "source_kind": "public_comment_receipt",
                        "source_key": skey,
                        "scope": "public",
                        "character_id": str(row.get("character_id") or ""),
                        "account_id": row_acct,
                        "resource": res,
                        "root_id": root,
                        "author_uid": row_acct,
                        "author_name": "",
                        "title": "",
                        "content": f"已发评论回复（{res or 'B站'}）：{body[:360]}",
                        "search_text": f"{res} {body}",
                        "metadata": {
                            "origin": "published_reply",
                            "receipt_id": receipt_id or str(row["id"]),
                            "resource": res,
                            "root_id": root,
                            "href": comment_href(res, receipt_id) if res and receipt_id.isdigit() else None,
                        },
                        "occurred_at": ts,
                    }
                )

    # 6. published_dynamic (`dynamic_posts` status='published' with valid `dynamic_id`).
    if "published_dynamic" in kinds and _table_exists(db, "dynamic_posts"):
        cols = _table_columns(db, "dynamic_posts")
        acct_col = "account_id" if "account_id" in cols else "'' AS account_id"
        sql = (
            f"SELECT id, {acct_col}, character_id, content, published_at, updated_at, receipt "
            "FROM dynamic_posts WHERE status='published'"
        )
        params = []
        if char:
            sql += " AND character_id=?"
            params.append(char)
        if acct and "account_id" in cols:
            sql += " AND account_id=?"
            params.append(acct)
        sql += " ORDER BY COALESCE(published_at, updated_at) ASC, id ASC"
        for row in store.all(sql, tuple(params)):
            skey = str(row["id"])
            if ("published_dynamic", skey) in tombstones:
                continue
            receipt = _parse_json_dict(row.get("receipt"))
            dynamic_id = str(receipt.get("dynamic_id") or "")
            if not _DYNAMIC_ID_RE.fullmatch(dynamic_id):
                continue
            body = str(row.get("content") or "").strip()
            if not body:
                continue
            ts = float(row.get("published_at") or row.get("updated_at") or 0.0)
            if not _after_cursor(ts, skey, after_cursors, "published_dynamic"):
                continue
            row_acct = str(row.get("account_id") or "")
            records.append(
                {
                    "entry_id": f"dynamic_post:{row['id']}",
                    "source_kind": "published_dynamic",
                    "source_key": skey,
                    "scope": "public",
                    "character_id": str(row.get("character_id") or ""),
                    "account_id": row_acct,
                    "resource": f"dynamic:{dynamic_id}",
                    "root_id": "",
                    "author_uid": row_acct,
                    "author_name": "",
                    "title": "",
                    "content": f"已发动态：{body[:400]}",
                    "search_text": f"dynamic:{dynamic_id} {body}",
                    "metadata": {
                        "origin": "dynamic_post",
                        "platform_id": dynamic_id,
                        "author_uid": row_acct or None,
                    },
                    "occurred_at": ts,
                }
            )

    if scope_str is not None:
        if scope_str == "public":
            records = [r for r in records if r["scope"] == "public"]
        else:
            records = [r for r in records if r["scope"] in {"owner", "public"}]
    return records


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
        with self.store.db:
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
        with self.store.db:
            if clear_tombstones:
                self.store.db.execute("DELETE FROM memory_episodic_tombstones")
            self.store.db.execute("DELETE FROM memory_episodic_entries")
            if self.fts5_available:
                self.store.db.execute("DELETE FROM memory_episodic_fts")

        records = iter_verified_episodic_records(self.store, respect_tombstones=not clear_tombstones)
        counts: dict[str, int] = {kind: 0 for kind in VALID_SOURCE_KINDS}
        now = time.time()
        with self.store.db:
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
