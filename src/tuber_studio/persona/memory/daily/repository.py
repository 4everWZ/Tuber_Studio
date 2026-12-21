"""SQLite persistence, highlight tracking, and raw provenance retrieval for daily memory."""

from __future__ import annotations

import datetime
import json
import re
import time
from typing import Any
from zoneinfo import ZoneInfo

from ....core.store import dump as dump_memory
from ....core.time import _parse_unix_ts
from ..activity_gaps import LONG_GAP_SECONDS
from .. import sources as memory_sources
from .models import (
    _PUBLIC_MEMORY_SOURCE,
    ANECDOTE_CATEGORIES,
    HIGHLIGHT_ACCOUNT_FILTER,
    HIGHLIGHT_CATEGORIES,
    HIGHLIGHT_STATUSES,
    contains_memory_credential,
)
from .scoring import extract_recall_keywords, is_retrospective_query, score_highlight_match


class DailyMemoryRepository:
    def __init__(self, store):
        self.store = store
        self.private_owner = None
        if store is None:
            return
        store.db.create_function("memory_title_key", 1, self._title_key, deterministic=True)
        columns = {row[1] for row in store.db.execute("PRAGMA table_info(daily_highlights)")}
        for name, definition in (
            ("incident_key", "TEXT"),
            ("public_sources", "TEXT NOT NULL DEFAULT '[]'"),
            ("source_evidence", "TEXT"),
        ):
            if name not in columns:
                store.execute(f"ALTER TABLE daily_highlights ADD COLUMN {name} {definition}")
        store.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS daily_incident_identity "
            "ON daily_highlights(character_id,character_version,incident_key) WHERE incident_key IS NOT NULL"
        )
        for row in store.all(
            "SELECT * FROM daily_highlights WHERE source_evidence IS NULL AND category!='public_incident'"
        ):
            proof = self._legacy_source_evidence(row)
            if proof:
                store.execute(
                    "UPDATE daily_highlights SET source_evidence=? WHERE id=?",
                    (json.dumps(proof, ensure_ascii=False), row["id"]),
                )

    def _upgrade_pending(self):
        self.store.db.execute(
            """UPDATE daily_highlights SET status='active' WHERE status='pending_review'
               AND CASE WHEN json_valid(source_evidence) THEN
                 (json_extract(source_evidence,'$.memory_kind') IN ('private','experience')
                  OR (json_extract(source_evidence,'$.kind') IN ('viewer','live')
                   AND category!='public_incident' AND source_ref NOT LIKE 'operator-public:%'))
               END"""
        )

    @staticmethod
    def _source_proof(kind, source_ref, quote):
        return {"version": 1, "kind": kind, "source_ref": source_ref, "quote": quote,
                "confirmed_by": "operator" if kind == "operator_note" else "runtime_event" if kind == "runtime_event" else "source_match"}

    def _legacy_source_evidence(self, row):
        ref, quote = row.get("source_ref") or "", row.get("quote") or ""
        if not quote:
            return None
        match = re.fullmatch(r"video:(.+):comment:(.+)", ref)
        if match:
            source = self.store.one("SELECT content FROM comments WHERE platform='bilibili' AND video_id=? AND comment_id=?", match.groups())
            if source and quote in source["content"]:
                return self._source_proof("viewer", ref, quote)
        elif ref.startswith("live:"):
            for source in self.store.all("SELECT event_text,reply_text FROM conversations WHERE session_id=? AND character_id=?",
                                         (ref.removeprefix("live:"), row.get("character_id"))):
                text = f"观众说：{source['event_text']} | 主播回：{source['reply_text']}" if source["reply_text"] else source["event_text"]
                if quote in text:
                    return self._source_proof("live", ref, quote)
        return None

    def _source_evidence(self, row):
        if row.get("category") == "public_incident":
            return {"kind": "operator_note"}
        try:
            proof = json.loads(row.get("source_evidence") or "null")
        except (TypeError, ValueError):
            proof = None
        if isinstance(proof, dict) and proof.get("version") == 1 and proof.get("kind") in {
            "viewer", "live", "runtime_event", "operator_note"
        } and (
            proof.get("source_ref") == (row.get("source_ref") or "") and proof.get("quote") == row.get("quote")
        ) and proof.get("confirmed_by") == {
            "viewer": "source_match", "live": "source_match", "runtime_event": "runtime_event", "operator_note": "operator"
        }.get(proof.get("kind")):
            return proof
        return self._legacy_source_evidence(row)

    @staticmethod
    def _title_key(title):
        return re.sub(r"\W", "", title).casefold()

    def preference(self, scope):
        account, character, _ = scope
        default = {"enabled": True, "revision": 0}
        legacy = self.store.get(f"memory_preference:{account}:{character}", default)
        if not self.private_owner:
            # A detached worker may still see an existing owner opt-out before authority binds.
            # Preserve legacy-only stores, but never fall back to opt-in past an explicit denial.
            disabled = self.store.one(
                """SELECT 1 FROM kv WHERE key GLOB 'owner_memory_preference:*'
                AND substr(key,-length(?))=? AND json_extract(value,'$.enabled')=0 LIMIT 1""",
                (f":{character}", f":{character}"),
            )
            return {**legacy, "enabled": False} if disabled else legacy
        principal = self.store.get(f"owner_memory_preference:{self.private_owner}:{character}", default)
        return {"enabled": principal["enabled"] and legacy["enabled"],
                "revision": principal["revision"] + legacy["revision"]}

    def set_preference(self, scope, enabled):
        account, character, _ = scope
        legacy = f"memory_preference:{account}:{character}"
        owner = f"owner_memory_preference:{self.private_owner}:{character}" if self.private_owner else legacy
        keys = [owner]
        if enabled and self.private_owner:
            # A legacy account-specific opt-out survives until the owner explicitly
            # enables memory while viewing that account.
            keys.append(legacy)
        with memory_sources.memory_transaction(self.store.db):
            for key in keys:
                self.store.db.execute("INSERT OR IGNORE INTO kv VALUES(?,?)",
                                      (key, dump_memory({"enabled": True, "revision": 0})))
                self.store.db.execute(
                    "UPDATE kv SET value=json_set(value,'$.enabled',json(?),"
                    "'$.revision',json_extract(value,'$.revision')+1) "
                    "WHERE key=? AND json_extract(value,'$.enabled')!=?",
                    (dump_memory(enabled), key, enabled),
                )
            return self.preference(scope)

    def source_deleted(self, scope, key, owner):
        return bool(self.store.one(
            "SELECT 1 FROM memory_source_tombstones WHERE owner=? AND character=? AND source_key=? "
            "UNION ALL SELECT 1 FROM memory_organization WHERE account=? AND character=? AND version=? "
            "AND source=? AND status='deleted' LIMIT 1", (owner, scope[1], key, *scope, key),
        ))

    def history_turn_available(self, scope, key, owner):
        return not (self.source_deleted(scope, key, owner) or self.store.one(
            "SELECT 1 FROM superseded_private_turns WHERE character=? AND account=? AND version=? AND source_key=?",
            (scope[1], scope[0], scope[2], key)))

    def _invalidate_previous_turn(self, row):
        source = row["proof"]["memory_source"]
        origin = source.get("scope") or (row["proof"]["operation_account_id"], row["character_id"], row["character_version"])
        memory_sources.invalidate_turn(self.store.db, origin, source["key"])
        memory_sources.invalidate_outdated_reads(self.store.db, row["id"])

    def _forget_sources(self, scope, row):
        db = self.store.db
        keys = set(row["proof"].get("preference_sources", [])) | {row["source_ref"], row["source"]["key"]}
        owner = row["owner_principal"]
        origins = {}
        for source in self.store.all("SELECT * FROM memory_sources WHERE item_id=?", (row["id"],)):
            origins[source["source_key"]] = (source["account"], source["character"], source["version"])
        legacy_scope = (row["proof"]["operation_account_id"], scope[1], row["character_version"])
        for key in keys | origins.keys():
            if owner:
                db.execute("INSERT OR IGNORE INTO memory_source_tombstones VALUES(?,?,?)", (owner, scope[1], key))
                if key not in origins:
                    continue  # Stable key is known, historical account is not.
            origin = origins.get(key, legacy_scope)
            db.execute("INSERT INTO memory_organization VALUES(?,?,?,?,?,'deleted',?) "
                       "ON CONFLICT(account,character,version,source) DO UPDATE SET status='deleted',updated_at=excluded.updated_at",
                       (*origin, key, "", time.time()))
            if row["memory_kind"] == "private":
                memory_sources.invalidate_turn(db, origin, key)
        if row["memory_kind"] == "private":
            memory_sources.invalidate_outdated_reads(db, row["id"])

    def record_public_incident(
        self,
        character_id,
        character_version,
        *,
        incident_key,
        highlight_date,
        headline,
        anecdote,
        public_sources,
        tags=None,
    ):
        """Record an operator-confirmed event, never a model-generated personality rule."""
        if not isinstance(incident_key, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,99}", incident_key
        ):
            raise ValueError("公开经历需要稳定事件编号")
        datetime.date.fromisoformat(highlight_date)
        if not isinstance(headline, str) or not 1 <= len(headline.strip()) <= 40:
            raise ValueError("公开经历标题须为1至40字")
        if not isinstance(anecdote, str) or not 1 <= len(anecdote.strip()) <= 150:
            raise ValueError("公开经历事实须为1至150字")
        if not isinstance(public_sources, list) or not 1 <= len(public_sources) <= 8:
            raise ValueError("公开经历须绑定1至8条公开来源")
        if tags is not None and (
            not isinstance(tags, list)
            or len(tags) > 12
            or any(not isinstance(tag, str) or not 1 <= len(tag.strip()) <= 40 for tag in tags)
        ):
            raise ValueError("经历关键词须为至多12个短词")
        sources, seen = [], set()
        for source in public_sources:
            if not isinstance(source, dict) or set(source) != {"bvid", "thread_id", "comment_id", "quote"}:
                raise ValueError("公开经历只接受公开视频、评论编号和原话")
            bvid, comment_id, quote = (source[key] for key in ("bvid", "comment_id", "quote"))
            thread_id = source["thread_id"]
            if (
                not isinstance(bvid, str)
                or not re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid)
                or not isinstance(comment_id, str)
                or not re.fullmatch(r"[1-9][0-9]{0,19}", comment_id)
                or not isinstance(thread_id, str)
                or not re.fullmatch(r"[1-9][0-9]{0,19}", thread_id)
                or not isinstance(quote, str)
                or not 1 <= len(quote.strip()) <= 2000
            ):
                raise ValueError("公开经历来源格式无效")
            identity = (bvid, comment_id)
            if identity in seen:
                raise ValueError("公开经历来源不能重复")
            seen.add(identity)
            sources.append(
                {
                    "bvid": bvid,
                    "thread_id": thread_id,
                    "comment_id": comment_id,
                    "quote": quote.strip(),
                    "url": f"https://www.bilibili.com/video/{bvid}#reply{comment_id}",
                }
            )
        existing = self.store.one(
            "SELECT id FROM daily_highlights WHERE character_id=? AND character_version=? AND incident_key=?",
            (character_id, character_version, incident_key),
        )
        if existing:
            return existing["id"]
        now = time.time()
        cursor = self.store.execute(
            "INSERT OR IGNORE INTO daily_highlights(character_id,character_version,highlight_date,category,headline,"
            "source_ref,source_user,quote,anecdote,tags,status,created_at,updated_at,incident_key,public_sources) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                character_id,
                character_version,
                highlight_date,
                "public_incident",
                headline.strip(),
                "incident:" + incident_key,
                "公开评论区",
                sources[0]["quote"],
                anecdote.strip(),
                json.dumps(tags or [], ensure_ascii=False),
                "active",
                now,
                now,
                incident_key,
                json.dumps(sources, ensure_ascii=False),
            ),
        )
        return (
            cursor.lastrowid
            if cursor.rowcount
            else self.store.one(
                "SELECT id FROM daily_highlights WHERE character_id=? AND character_version=? AND incident_key=?",
                (character_id, character_version, incident_key),
            )["id"]
        )

    def context(self, character, query_text="", *, video_id=None, thread_id=None, comment_id=None):
        """Recall factual experiences by their public floor, or relevant conversation text."""
        result = []
        query_words = extract_recall_keywords(query_text)
        sources = self.public_incident_sources(character["id"], character["version"])
        sources.extend(self.public_experience_sources(character["id"], character["version"]))
        for source in sources:
            linked = any(
                ref["bvid"] == str(video_id or "")
                and (
                    thread_id is not None
                    and ref.get("thread_id") == str(thread_id)
                    or comment_id is not None
                    and ref["comment_id"] == str(comment_id)
                )
                for ref in source["public_sources"]
            )
            row = self.store.one(
                "SELECT tags FROM daily_highlights WHERE id=?", (int(source["id"].split(":")[1]),)
            )
            tags = json.loads(row["tags"])
            relevant = any(tag and tag in query_text for tag in tags) or any(
                len(word) >= 2 and word in source["text"] for word in query_words
            )
            if linked or relevant:
                result.append(source)
        return result[:2]

    def public_experience_sources(self, character_id, character_version, *, material_query=None, bound_ids=()):
        where, args = material_query.sql("headline||' '||quote", "created_at", None) if material_query else ("", ())
        rows = self.store.all(
            "SELECT * FROM daily_highlights WHERE character_id=? AND character_version=? AND status='active' "
            "AND (source_ref LIKE 'system:downtime:%' OR source_ref LIKE 'operator-public:%') "
            "AND ('experience:'||id IN (SELECT value FROM json_each(?)) OR (1" + where + ")) "
            "ORDER BY ('experience:'||id IN (SELECT value FROM json_each(?))) DESC,highlight_date DESC,id DESC LIMIT 10",
            (character_id, character_version, dump_memory(bound_ids), *args, dump_memory(bound_ids)),
        )
        return [
            {"id": f"experience:{row['id']}", "type": proof["kind"], "fictional": False,
             "text": row["quote"], "public_sources": [], "observed_at": row["created_at"]}
            for row in rows if (proof := self._source_evidence(row))
            and proof["kind"] in {"runtime_event", "operator_note"}
            and not proof.get("operation_sources")
        ]

    def business_date(self, now):
        zone = self.store.get("browsing_policy", {}).get("business_timezone", "Asia/Taipei")
        return datetime.datetime.fromtimestamp(now, ZoneInfo(zone)).date().isoformat()

    def public_incident_sources(self, character_id, character_version, *, material_query=None, bound_ids=()):
        where, args = material_query.sql(
            "headline||' '||COALESCE(public_sources,'')", "created_at",
            "json_extract(public_sources,'$[0].bvid')", "json_extract(public_sources,'$[0].thread_id')",
        ) if material_query else ("", ())
        rows = self.store.all(
            "SELECT id,incident_key,public_sources,created_at,updated_at FROM daily_highlights "
            "WHERE character_id=? AND character_version=? AND category='public_incident' AND status='active' "
            "AND ('incident:'||id IN (SELECT value FROM json_each(?)) OR (1" + where + ")) "
            "ORDER BY ('incident:'||id IN (SELECT value FROM json_each(?))) DESC,highlight_date DESC,id DESC LIMIT 20",
            (character_id, character_version, dump_memory(bound_ids), *args, dump_memory(bound_ids)),
        )
        result = []
        for row in rows:
            sources = [ref for ref in json.loads(row["public_sources"] or "[]")
                       if _PUBLIC_MEMORY_SOURCE.fullmatch(ref.get("url") or "")
                       and ref.get("quote") and not contains_memory_credential(ref["quote"])]
            if not sources:
                continue
            result.append({
                "id": f"incident:{row['id']}",
                "type": "public_incident",
                "fictional": False,
                "text": "；".join(f"「{ref['quote'][:150]}」" for ref in sources[:2]),
                "incident_key": row["incident_key"],
                "public_sources": sources,
                "memory_version": row["updated_at"],
                "observed_at": row["created_at"],
            })
        return result

    def record_highlight(
        self,
        character_id: str,
        character_version: int,
        highlight_date: str,
        category: str,
        headline: str,
        quote: str,
        anecdote: str,
        *,
        source_ref: str = "",
        source_user: str = "",
        tags: list[str] | None = None,
        status: str = "active",
        source_evidence: dict | None = None,
        operator_confirmed: bool = False,
    ) -> int:
        """Insert or record a verified daily highlight."""
        if category not in ANECDOTE_CATEGORIES:
            raise ValueError(f"Unsupported category: {category}")
        if status not in HIGHLIGHT_STATUSES:
            raise ValueError(f"Unsupported status: {status}")
        if not headline.strip() or not quote.strip() or not anecdote.strip():
            raise ValueError("Headline, quote and anecdote are required")

        now = time.time()
        tags_json = json.dumps(tags or [], ensure_ascii=False)
        source_ref, quote = source_ref.strip()[:100], quote.strip()
        proof = self._source_proof("operator_note", source_ref, quote) if operator_confirmed else source_evidence
        if proof is None:
            proof = self._legacy_source_evidence({"source_ref": source_ref, "quote": quote, "character_id": character_id})
        cursor = self.store.execute(
            """
            INSERT INTO daily_highlights(
                character_id, character_version, highlight_date, category,
                headline, source_ref, source_user, quote, anecdote,
                tags, status, created_at, updated_at, source_evidence
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                character_id,
                character_version,
                highlight_date,
                category,
                headline.strip()[:40],
                source_ref.strip()[:100],
                source_user.strip()[:30],
                quote.strip(),
                anecdote.strip()[:150],
                tags_json,
                status,
                now,
                now,
                json.dumps(proof, ensure_ascii=False) if proof else None,
            ),
        )
        self.store.db.commit()
        return cursor.lastrowid

    def update_active_timestamp(self, current_time: float | None = None):
        """Update system last active timestamp."""
        now = self._runtime_timestamp(time.time() if current_time is None else current_time)
        if now is not None:
            self.store.set("system_runtime_heartbeat_at", now)

    @staticmethod
    def _runtime_timestamp(value):
        timestamp = _parse_unix_ts(value)
        if timestamp is None:
            return None
        try:
            datetime.datetime.fromtimestamp(timestamp, datetime.UTC)
        except (ValueError, OverflowError, OSError):
            return None
        return timestamp

    def check_and_record_downtime(
        self,
        character_id: str,
        character_version: int,
        current_time: float | None = None,
    ) -> dict | None:
        """Inspect last active timestamp and record a downtime highlight if offline for >= 1 day."""
        now = self._runtime_timestamp(time.time() if current_time is None else current_time)
        if now is None:
            return None
        last_active = self._runtime_timestamp(self.store.get("system_runtime_heartbeat_at"))
        self.store.set("system_runtime_started_at", now)
        self.update_active_timestamp(now)
        if last_active is None:
            return None

        gap_seconds = now - last_active
        if gap_seconds < LONG_GAP_SECONDS:
            return None

        days = max(1, int(gap_seconds // LONG_GAP_SECONDS))
        today_str = self.business_date(now)
        source_ref = f"system:downtime:{int(last_active)}"

        existing = self.store.one(
            "SELECT id FROM daily_highlights WHERE character_id=? AND character_version=? AND source_ref=?",
            (character_id, character_version, source_ref),
        )
        if existing:
            return None

        headline = f"工作台恢复运行（间隔约 {days} 天）"
        quote = f"本次启动距上次工作台运行记录约 {days} 天。"
        anecdote = quote
        tags = ["停机", "开机", "睡了好久", "小窝", "没开机", "好几天", "休眠", "去哪了", "失踪"]
        proof = {
            "version": 1,
            "kind": "runtime_event",
            "source_ref": source_ref,
            "quote": quote,
            "confirmed_by": "runtime_event",
            "last_heartbeat_at": last_active,
            "resumed_at": now,
        }
        highlight_id = self.record_highlight(
            character_id=character_id,
            character_version=character_version,
            highlight_date=today_str,
            category="community_meme",
            headline=headline,
            quote=quote,
            anecdote=anecdote,
            source_ref=source_ref,
            source_user="工作站饲养员",
            tags=tags,
            status="active",
            source_evidence=proof,
        )
        return {
            "id": highlight_id,
            "days": days,
            "headline": headline,
            "anecdote": anecdote,
        }

    def current_downtime(self, character_id, character_version):
        """Return the verified long interruption for this launch and role only."""
        started = self._runtime_timestamp(self.store.get("system_runtime_started_at"))
        if started is None:
            return None
        row = self.store.one(
            "SELECT * FROM daily_highlights WHERE character_id=? AND character_version=? AND status='active' "
            "AND source_ref LIKE 'system:downtime:%' AND CASE WHEN json_valid(source_evidence) "
            "THEN json_extract(source_evidence,'$.resumed_at')=? ELSE 0 END "
            "ORDER BY id DESC LIMIT 1",
            (character_id, character_version, started),
        )
        if not row or not (proof := self._source_evidence(row)) or proof.get("kind") != "runtime_event":
            return None
        before = self._runtime_timestamp(proof.get("last_heartbeat_at"))
        if before is None or started - before < LONG_GAP_SECONDS:
            return None
        return {"id": row["id"], "last_heartbeat_at": before, "resumed_at": started, "quote": row["quote"]}

    def get_active_anecdotes(
        self,
        character_id: str,
        character_version: int,
        *,
        query_text: str = "",
        days: int = 3,
        limit: int = 2,
        max_tokens: int = 160,
        include_incidents: bool = True,
    ) -> list[dict[str, Any]]:
        """Retrieve bounded, active anecdotes for prompt injection.

        Strictly limits count and length to prevent context bloat.
        """
        today = datetime.date.today()
        cutoff = (today - datetime.timedelta(days=days)).isoformat()

        rows = self.store.all(
            """
            SELECT id, highlight_date, category, headline, source_user, quote, anecdote, tags,source_ref,source_evidence,character_id
            FROM daily_highlights
            WHERE character_id = ? AND character_version = ? AND status = 'active'
              AND highlight_date >= ?
            ORDER BY highlight_date DESC, id DESC
            LIMIT 20
            """,
            (character_id, character_version, cutoff),
        )
        if not rows:
            return []

        # Score and rank relevance if query_text is given
        scored = []
        for row in rows:
            proof = self._source_evidence(row)
            if not proof or proof.get("memory_kind"):
                continue
            if (row.get("source_ref") or "").startswith(("operator-public:", "system:downtime:")):
                continue  # Only the relevant public-experience path recalls these facts.
            if row["category"] == "public_incident" and not include_incidents:
                continue
            score = 0
            if query_text:
                q = query_text.lower()
                tags = json.loads(row["tags"] or "[]")
                for tag in tags:
                    if tag.lower() in q:
                        score += 3
                if row["headline"].lower() in q:
                    score += 2
                for word in ("昨天", "评论", "上次", "视频", "尾巴", "饭", "连跪"):
                    if word in q and (word in row["anecdote"] or word in row["headline"]):
                        score += 2
            if row["category"] == "public_incident" and query_text and score == 0:
                continue
            scored.append((score, row))

        # Sort by relevance score, then recent date
        scored.sort(key=lambda pair: (pair[0], pair[1]["highlight_date"]), reverse=True)

        selected = []
        total_chars = 0
        char_cap = max_tokens * 2  # Chinese characters roughly 1-2 tokens

        for _, row in scored:
            anecdote = row["anecdote"]
            if total_chars + len(anecdote) > char_cap and selected:
                break
            selected.append(
                {
                    "id": row["id"],
                    "date": row["highlight_date"],
                    "topic": row["headline"],
                    "memory": anecdote,
                    "source_role": self._source_evidence(row)["kind"],
                    "source_ref": row["source_ref"],
                }
            )
            total_chars += len(anecdote)
            if len(selected) >= limit:
                break

        return selected

    def recall_historical_highlight(
        self,
        character_id: str,
        character_version: int,
        query_text: str,
        *,
        exclude_ids: set[int] | None = None,
        max_chars: int = 70,
        min_score: int = 3,
    ) -> dict[str, Any] | None:
        """Passive fallback retrieval for archived or older highlights when user asks retrospective questions.

        Strictly returns at most 1 item (<60-70 chars) to prevent context bloat.
        Returns None if not a retrospective question or no high-confidence match found.
        """
        if not is_retrospective_query(query_text):
            return None

        keywords = extract_recall_keywords(query_text)
        if not keywords:
            return None

        rows = self.store.all(
            """
            SELECT id, highlight_date, category, headline, source_user, quote, anecdote, tags,source_ref,source_evidence,character_id
            FROM daily_highlights
            WHERE character_id = ? AND character_version = ?
              AND status IN ('active', 'archived')
            ORDER BY highlight_date DESC, id DESC
            """,
            (character_id, character_version),
        )
        if not rows:
            return None

        exclude = exclude_ids or set()
        best_score = 0
        best_row = None

        for row in rows:
            if row["id"] in exclude or row["category"] == "public_incident":
                continue
            proof = self._source_evidence(row)
            if not proof or proof.get("operation_sources") or proof.get("memory_kind"):
                continue
            score = score_highlight_match(row, keywords, query_text)
            if score > best_score:
                best_score = score
                best_row = row

        if not best_row or best_score < min_score:
            return None

        anecdote = (best_row["anecdote"] or "").strip()
        if len(anecdote) > max_chars:
            anecdote = anecdote[: max_chars - 1] + "…"

        return {
            "id": best_row["id"],
            "date": best_row["highlight_date"],
            "headline": best_row["headline"],
            "memory": anecdote,
            "source_role": self._source_evidence(best_row)["kind"],
            "source_ref": best_row["source_ref"],
            "source_user": best_row["source_user"],
            "score": best_score,
            "formatted_clue": f"[{best_row['highlight_date']} {best_row['headline']}: {anecdote}]",
        }

    def list_highlights(
        self,
        character_id: str,
        character_version: int,
        *,
        date_str: str | None = None,
        status: str | None = None,
        limit: int = 50,
        account_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List daily highlights for UI visualization and editing."""
        clauses = ["character_id = ?", "character_version = ?"]
        params: list[Any] = [character_id, character_version]
        if account_id is not None:
            clauses.append(HIGHLIGHT_ACCOUNT_FILTER)
            params.extend((account_id, account_id))
        if date_str:
            clauses.append("highlight_date = ?")
            params.append(date_str)
        if status:
            clauses.append("status = ?")
            params.append(status)

        query = f"""
            SELECT id, character_id, character_version, highlight_date, category,
                   headline, source_ref, source_user, quote, anecdote, tags, status,
                   created_at, updated_at, incident_key, public_sources
            FROM daily_highlights
            WHERE {" AND ".join(clauses)}
              AND CASE WHEN json_valid(source_evidence) THEN json_extract(source_evidence,'$.memory_kind') END IS NULL
            ORDER BY highlight_date DESC, id DESC
            LIMIT ?
        """
        params.append(limit)
        rows = self.store.all(query, tuple(params))
        result = []
        for r in rows:
            item = dict(r)
            item["tags"] = json.loads(item["tags"] or "[]")
            item["public_sources"] = json.loads(item["public_sources"] or "[]")
            result.append(item)
        return result

    def update_highlight(self, highlight_id: int, updates: dict[str, Any]) -> dict[str, Any] | None:
        """Update headline, anecdote, tags or status of a highlight."""
        allowed = {"headline", "anecdote", "status", "category", "tags"}
        filtered = {k: v for k, v in updates.items() if k in allowed}
        if not filtered:
            return None

        if "status" in filtered and filtered["status"] not in HIGHLIGHT_STATUSES:
            raise ValueError(f"Invalid status: {filtered['status']}")
        if "category" in filtered and filtered["category"] not in HIGHLIGHT_CATEGORIES:
            raise ValueError(f"Invalid category: {filtered['category']}")
        existing = self.store.one("SELECT category FROM daily_highlights WHERE id=?", (highlight_id,))
        if (
            "category" in filtered
            and existing
            and filtered["category"] != existing["category"]
            and ("public_incident" in (filtered["category"], existing["category"]))
        ):
            raise ValueError("公开经历分类与来源绑定，不可转换分类")
        if "tags" in filtered:
            filtered["tags"] = json.dumps(filtered["tags"], ensure_ascii=False)

        filtered["updated_at"] = time.time()
        set_clause = ", ".join(f"{k} = ?" for k in filtered)
        values = list(filtered.values()) + [highlight_id]

        self.store.execute(f"UPDATE daily_highlights SET {set_clause} WHERE id = ?", tuple(values))
        self.store.db.commit()
        row = self.store.one("SELECT * FROM daily_highlights WHERE id = ?", (highlight_id,))
        if not row:
            return None
        res = dict(row)
        res["tags"] = json.loads(res["tags"] or "[]")
        return res

    def delete_highlight(self, highlight_id: int) -> bool:
        """Permanently remove a highlight entry."""
        cursor = self.store.execute("DELETE FROM daily_highlights WHERE id = ?", (highlight_id,))
        self.store.db.commit()
        return bool(cursor.rowcount)
