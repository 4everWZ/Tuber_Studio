"""SQLite ownership of versions, identities, events and delivered interactions."""

import json
import logging
import sqlite3
import threading
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .models import NON_SPEECH_LIVE_TYPES, Character, canonical_voice_id

logger = logging.getLogger(__name__)
DELETED_CHARACTER = "角色工作室删除"


def dump(value):
    return json.dumps(value, ensure_ascii=False)


def _read_character(config):
    # A startup UPDATE would fire the active-card edit trigger and revoke pending tasks.
    # Translate on read. An actual save persists the canonical ID via Character validation.
    card = json.loads(config)
    if "voice_profile" in card:
        card["voice_profile"] = canonical_voice_id(card["voice_profile"])
    return card


def editable_character(config):
    return {
        key: value for key, value in config.items()
        if key not in {"_edit_identity", "avatar_url", "persona_type", "fine_tuned_model", "compact_system_prompt"}
    }


def character_card(config):
    card = editable_character(config)
    card.pop("version", None)
    return card


class CharacterConflict(ValueError):
    """The selected card changed since it was read."""


@dataclass(frozen=True)
class CharacterEditState:
    card: dict
    base: dict
    revision: str
    expires_at: float | None
    web_revision: str


def validate_character_edit(config, current):
    """Carry opaque extensions on imported cards without allowing clients to write new ones."""
    extensions = {
        key: value for key, value in editable_character(current).items() if key not in Character.model_fields
    }
    known = {
        key: value for key, value in config.items() if key not in extensions or value != extensions[key]
    }
    validated = Character.model_validate(known).model_dump()
    # Imported bindings may omit optional profile fields. Editing prose must leave them intact.
    if current.get("bilibili_owner") and known.get("bilibili_owner") == current["bilibili_owner"]:
        validated["bilibili_owner"] = current["bilibili_owner"]
    return validated | extensions


def _without_unchanged_overrides(submitted, effective, base):
    """A full editor/voice save must not silently promote unchanged temporary fields."""
    result = submitted.copy()
    for key in effective.keys() | base.keys():
        if submitted.get(key) == effective.get(key):
            if key in base:
                result[key] = base[key]
            else:
                result.pop(key, None)
        elif all(isinstance(card.get(key), dict) for card in (submitted, effective, base)):
            result[key] = _without_unchanged_overrides(submitted[key], effective[key], base[key])
    return result


class StoreConnection:
    """Shared connection operations. Opening a maintenance handle must not run business migrations."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        self.db.row_factory = sqlite3.Row
        self._lock = threading.RLock()

    @contextmanager
    def read_snapshot(self):
        """Keep hot and archived observations on the same WAL snapshot."""
        with self._lock:
            if self.db.in_transaction:
                yield
            else:
                self.db.execute("BEGIN")
                try:
                    yield
                finally:
                    self.db.rollback()

    def close(self):
        with self._lock:
            try:
                self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error as exc:
                logger.warning("Failed to checkpoint SQLite WAL on close: %s", exc)
            finally:
                self.db.close()

    def one(self, sql, args=()):
        with self._lock:
            row = self.db.execute(sql, args).fetchone()
            return dict(row) if row else None

    def all(self, sql, args=()):
        with self._lock:
            return [dict(row) for row in self.db.execute(sql, args).fetchall()]

    def execute(self, sql, args=()):
        with self._lock, self.db:
            cursor = self.db.execute(sql, args)
        return cursor

    def get(self, key, default=None):
        row = self.one("SELECT value FROM kv WHERE key=?", (key,))
        return json.loads(row["value"]) if row else default

    def set(self, key, value):
        self.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (key, dump(value)))


class Store(StoreConnection):
    def __init__(self, path: Path, seeds: list[dict], *, migrations=()):
        self.display_names = {seed["id"]: seed["display_name"] for seed in seeds if seed.get("display_name")}
        self.preset_personas = {
            seed["id"]: (seed["name"], (seed.get("core") or {}).get("identity"), seed["aliases"])
            for seed in seeds if seed.get("aliases")
        }
        super().__init__(sqlite3.connect(path, check_same_thread=False))
        self._expired_cards = set()
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS operation_image_uploads(
                id INTEGER PRIMARY KEY,channel TEXT NOT NULL,draft_id TEXT NOT NULL,asset_id TEXT NOT NULL,
                sha256 TEXT NOT NULL,picture TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS operation_image_upload_draft ON operation_image_uploads(channel,draft_id);
            CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS characters(id TEXT PRIMARY KEY,active_version INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS character_versions(
                character_id TEXT,version INTEGER,config TEXT NOT NULL,created_at REAL NOT NULL,
                PRIMARY KEY(character_id,version));
            CREATE TABLE IF NOT EXISTS character_edits(
                seq INTEGER PRIMARY KEY,character_id TEXT NOT NULL,version INTEGER NOT NULL,
                revision TEXT NOT NULL UNIQUE,previous_revision TEXT NOT NULL,
                before_config TEXT NOT NULL,after_config TEXT NOT NULL,
                origin TEXT NOT NULL,proposal_id TEXT NOT NULL,created_at REAL NOT NULL,expires_at REAL);
            CREATE INDEX IF NOT EXISTS character_edit_history ON character_edits(character_id,version,seq);
            CREATE UNIQUE INDEX IF NOT EXISTS character_edit_proposal ON character_edits(proposal_id)
                WHERE proposal_id<>'';
            CREATE TABLE IF NOT EXISTS character_overrides(
                character_id TEXT,version INTEGER,config TEXT NOT NULL,expires_at REAL NOT NULL,
                PRIMARY KEY(character_id,version));
            CREATE TABLE IF NOT EXISTS character_archives(
                character_id TEXT,version INTEGER,reason TEXT NOT NULL,created_at REAL NOT NULL,
                PRIMARY KEY(character_id,version));
            CREATE TABLE IF NOT EXISTS users(
                id INTEGER PRIMARY KEY,platform TEXT NOT NULL,platform_user_id TEXT NOT NULL,
                display_name TEXT NOT NULL,UNIQUE(platform,platform_user_id));
            CREATE TABLE IF NOT EXISTS relations(
                character_id TEXT,user_id INTEGER,data TEXT NOT NULL,PRIMARY KEY(character_id,user_id));
            CREATE TABLE IF NOT EXISTS sessions(
                id TEXT PRIMARY KEY,character_id TEXT,character_version INTEGER,started_at REAL,summary TEXT);
            CREATE TABLE IF NOT EXISTS events(
                id INTEGER PRIMARY KEY,event_key TEXT UNIQUE NOT NULL,event_id TEXT NOT NULL,
                session_id TEXT,user_id INTEGER,payload TEXT NOT NULL,status TEXT NOT NULL,
                reason TEXT,duplicates INTEGER DEFAULT 0,created_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS jobs(
                id TEXT PRIMARY KEY,event_id INTEGER,session_id TEXT,character_id TEXT,
                character_version INTEGER,status TEXT NOT NULL,text TEXT,emotion TEXT,
                animation_id TEXT,audio_ref TEXT,error TEXT,llm_ms REAL,tts_ms REAL,
                playback_token TEXT,answer_check TEXT,created_at REAL NOT NULL,updated_at REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS events_session ON events(session_id,id);
            CREATE INDEX IF NOT EXISTS jobs_session_played ON jobs(session_id,status,updated_at);
            CREATE TABLE IF NOT EXISTS conversations(
                id INTEGER PRIMARY KEY,session_id TEXT,character_id TEXT,user_id INTEGER,
                event_text TEXT,reply_text TEXT,job_id TEXT UNIQUE,created_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS comments(
                id INTEGER PRIMARY KEY,platform TEXT DEFAULT 'bilibili',video_id TEXT,
                comment_id TEXT,thread_id TEXT,parent_comment_id TEXT,platform_user_id TEXT,display_name TEXT,content TEXT,
                category TEXT DEFAULT 'general',category_source TEXT DEFAULT 'auto',like_count INTEGER DEFAULT 0,created_at TEXT,
                imported_at REAL,UNIQUE(platform,video_id,comment_id));
            CREATE TABLE IF NOT EXISTS drafts(
                id INTEGER PRIMARY KEY,comment_id INTEGER UNIQUE NOT NULL,text TEXT NOT NULL,
                status TEXT NOT NULL,character_id TEXT,character_version INTEGER,model TEXT,
                input_summary TEXT,answer_check TEXT,error TEXT,receipt TEXT,created_at REAL,updated_at REAL);
            CREATE TABLE IF NOT EXISTS comment_tasks(
                id TEXT PRIMARY KEY,status TEXT,total INTEGER,done INTEGER DEFAULT 0,
                errors INTEGER DEFAULT 0,error TEXT,character_id TEXT,created_at REAL,updated_at REAL);
            CREATE TABLE IF NOT EXISTS publish_attempts(
                id INTEGER PRIMARY KEY,draft_id INTEGER,started_at REAL,status TEXT,receipt TEXT,error TEXT);
            CREATE TABLE IF NOT EXISTS daily_highlights(
                id INTEGER PRIMARY KEY AUTOINCREMENT,character_id TEXT NOT NULL,character_version INTEGER NOT NULL,
                highlight_date TEXT NOT NULL,category TEXT NOT NULL,headline TEXT NOT NULL,
                source_ref TEXT,source_user TEXT,quote TEXT NOT NULL,anecdote TEXT NOT NULL,
                tags TEXT NOT NULL,status TEXT DEFAULT 'active',created_at REAL NOT NULL,updated_at REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS daily_highlights_lookup
                ON daily_highlights(character_id,character_version,highlight_date,status);
        """)
        upload_columns = {row[1] for row in self.db.execute("PRAGMA table_info(operation_image_uploads)")}
        for column in ("write_token", "upload_hash"):
            if column not in upload_columns:
                self.db.execute(f"ALTER TABLE operation_image_uploads ADD COLUMN {column} TEXT")
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(comments)")}
        if "category_source" not in columns:
            self.db.execute("ALTER TABLE comments ADD COLUMN category_source TEXT DEFAULT 'auto'")
        for column in ("thread_id", "parent_comment_id"):
            if column not in columns:
                self.db.execute(f"ALTER TABLE comments ADD COLUMN {column} TEXT")
        self.db.execute("UPDATE comments SET thread_id=comment_id WHERE thread_id IS NULL OR thread_id=''")
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS comments_thread ON comments(platform,video_id,thread_id,id)"
        )
        for table in ("jobs", "drafts"):
            if "answer_check" not in {row[1] for row in self.db.execute(f"PRAGMA table_info({table})")}:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN answer_check TEXT")
        if "media" not in {row[1] for row in self.db.execute("PRAGMA table_info(jobs)")}:
            self.db.execute("ALTER TABLE jobs ADD COLUMN media TEXT")
        self.db.execute(
            "UPDATE jobs SET status='cancelled',error='服务重启，取消遗留任务' "
            "WHERE status NOT IN ('completed','failed','cancelled','expired','skipped')"
        )
        self.db.execute("UPDATE events SET status='cancelled',reason='服务重启' WHERE status='queued'")
        self.db.execute(
            "UPDATE comment_tasks SET status='cancelled',error='服务重启' "
            "WHERE status IN ('pending','running')"
        )
        # An interrupted HTTP write has an uncertain external outcome: never retry it automatically.
        self.db.execute(
            "UPDATE drafts SET status='publish_uncertain',error='发布中重启，请核对平台回执' "
            "WHERE status='publishing'"
        )
        self.db.execute(
            "UPDATE publish_attempts SET status='uncertain',error='发布中重启' WHERE status='sending'"
        )
        self.db.commit()
        for seed in seeds:
            if not self.one("SELECT id FROM characters WHERE id=?", (seed["id"],)):
                self.save_character(seed)
        for migration in migrations:
            migration(self, seeds)
        if seeds and self.get("active_character") is None:
            self.set("active_character", seeds[0]["id"])

    def character(self, character_id=None, version=None):
        character_id = character_id or self.get("active_character")
        if version is None:
            row = self.one("SELECT active_version FROM characters WHERE id=?", (character_id,))
            if row is None:
                raise ValueError("角色不存在")
            version = row["active_version"]
        row = self.one(
            "SELECT COALESCE(o.config,v.config) AS config,o.expires_at FROM character_versions v "
            "LEFT JOIN character_overrides o USING(character_id,version) WHERE v.character_id=? AND v.version=?",
            (character_id, version),
        )
        if row is None:
            raise ValueError("角色版本不存在")
        if row["expires_at"] is not None and row["expires_at"] <= time.time():
            self._expire_character_overrides()
            return self.character(character_id, version)
        return _read_character(row["config"])

    def persona_defaults(self, card):
        preset = self.preset_personas.get(card["id"])
        if ("aliases" not in card and preset
                and (card["name"], (card.get("core") or {}).get("identity")) == preset[:2]):
            return card | {"aliases": list(preset[2])}
        return card

    def web_character(self, card):
        name = self.get("character_display:" + card["id"], self.display_names.get(card["id"]))
        return card | {"display_name": name} if name is not None else card

    def display_name(self, character_id):
        return self.web_character({"id": character_id}).get("display_name") or character_id

    def characters(self):
        return [
            self.character(row["id"])
            for row in self.all(
                "SELECT c.id FROM characters c WHERE NOT EXISTS "
                "(SELECT 1 FROM character_archives a WHERE a.character_id=c.id AND a.version=c.active_version) "
                "ORDER BY (SELECT v.created_at FROM character_versions v WHERE v.character_id=c.id "
                "ORDER BY v.version LIMIT 1) ASC, c.id"
            )
        ]

    def deleted_characters(self):
        return [
            self.character(row["character_id"], row["version"])
            for row in self.all(
                "SELECT a.character_id,a.version FROM character_archives a JOIN characters c "
                "ON c.id=a.character_id AND c.active_version=a.version "
                "WHERE a.reason=? ORDER BY a.created_at DESC,a.character_id",
                (DELETED_CHARACTER,),
            )
        ]

    def managed_character(self, character_id, version=None):
        current = self.character(character_id)
        if self.one(
            "SELECT 1 FROM character_archives WHERE character_id=? AND version IN (?,?)",
            (character_id, current["version"], version or current["version"]),
        ):
            raise ValueError("该角色已移除或归档，请先恢复")
        return self.character(character_id, version) if version is not None else current

    def delete_character(self, character_id):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.get("active_character") == character_id:
                raise ValueError("请先激活另一张角色卡")
            current = self.character(character_id)
            archived = self.one(
                "SELECT reason FROM character_archives WHERE character_id=? AND version=?",
                (character_id, current["version"]),
            )
            if archived and archived["reason"] != DELETED_CHARACTER:
                raise ValueError("该角色已归档")
            self.db.execute(
                "INSERT OR IGNORE INTO character_archives VALUES(?,?,?,?)",
                (character_id, current["version"], DELETED_CHARACTER, time.time()),
            )

    def restore_character(self, character_id):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            current = self.character(character_id)
            self.db.execute(
                "DELETE FROM character_archives WHERE character_id=? AND version=? AND reason=?",
                (character_id, current["version"], DELETED_CHARACTER),
            )
            return self.managed_character(character_id)

    def versions(self, character_id, *, include_archived=False):
        return [
            _read_character(r["config"])
            for r in self.all(
                "SELECT v.config FROM character_versions v WHERE v.character_id=? AND "
                "(? OR NOT EXISTS (SELECT 1 FROM character_archives a "
                "WHERE a.character_id=v.character_id AND a.version=v.version)) ORDER BY v.version DESC",
                (character_id, int(include_archived)),
            )
        ]

    def save_character(self, config):
        data = Character.model_validate(editable_character(config)).model_dump()
        display_name = data.pop("display_name", None)
        row = self.one("SELECT MAX(version) AS v FROM character_versions WHERE character_id=?", (data["id"],))
        data["version"] = (row["v"] or 0) + 1
        with self.db:
            self.db.execute(
                "INSERT INTO character_versions VALUES(?,?,?,?)",
                (data["id"], data["version"], dump(data), time.time()),
            )
            self.db.execute("INSERT OR REPLACE INTO characters VALUES(?,?)", (data["id"], data["version"]))
            if display_name is not None:
                self.db.execute("INSERT OR REPLACE INTO kv VALUES(?,?)",
                                ("character_display:" + data["id"], dump(display_name)))
        return data

    def character_edit_state(self, character_id):
        """Read base, effective card and revision together, preserving legacy card versions."""
        with self._lock:
            row = self.one(
                "SELECT v.config AS base,o.config,o.expires_at,v.version,a.reason,"
                "(SELECT revision FROM character_edits e WHERE e.character_id=v.character_id "
                "AND e.version=v.version AND e.origin<>'display' ORDER BY seq DESC LIMIT 1) AS revision,"
                "(SELECT revision FROM character_edits e WHERE e.character_id=v.character_id "
                "AND e.version=v.version ORDER BY seq DESC LIMIT 1) AS web_revision "
                "FROM characters c JOIN character_versions v ON c.id=v.character_id AND c.active_version=v.version "
                "LEFT JOIN character_overrides o USING(character_id,version) "
                "LEFT JOIN character_archives a USING(character_id,version) WHERE c.id=?", (character_id,),
            )
            if not row:
                raise ValueError("角色不存在")
            if row["reason"]:
                raise ValueError("该角色已移除或归档，请先恢复")
            if row["expires_at"] is not None and row["expires_at"] <= time.time():
                self._expire_character_overrides()
                return self.character_edit_state(character_id)
            base = _read_character(row["base"])
            revision = row["revision"] or f"{character_id}-{row['version']}"
            return CharacterEditState(
                _read_character(row["config"]) if row["config"] else base, base,
                revision, row["expires_at"], row["web_revision"] or revision,
            )

    def character_edits(self, character_id, *, revision=None, proposal_id=None):
        # Display-only edits advance the editor ETag, never the role or its undo target.
        where = "character_id=? AND origin<>'display'"
        args = [character_id]
        if revision is not None:
            where += " AND revision=?"
            args.append(revision)
        if proposal_id:
            where += " AND proposal_id=?"
            args.append(proposal_id)
        rows = self.all(f"SELECT * FROM character_edits WHERE {where} ORDER BY seq DESC", args)
        for row in rows:
            for column in ("before_config", "after_config"):
                row[column] = json.loads(row[column])
        return rows

    def character_operations_bound(self, character_id):
        return bool(self.get("operations_policy", {}).get("enabled")
                    and self.get("operations_binding", {}).get("character_id") == character_id)

    def _write_character_content(self, data):
        # A fresh identity on every transition also invalidates grants when a temporary edit ends.
        key = (data["id"], data["version"])
        self.db.execute(
            "UPDATE character_versions SET config=? WHERE character_id=? AND version=?",
            (dump(data | {"_edit_identity": uuid4().hex}), *key),
        )
        if self.character_operations_bound(data["id"]) and self.one(
            "SELECT 1 FROM characters WHERE id=? AND active_version=?", key
        ):
            binding = self.get("operations_binding")
            self.db.executemany(
                "UPDATE kv SET value=? WHERE key=?",
                (
                    (dump(self.get("operations_policy") | {"enabled": False}), "operations_policy"),
                    (dump(binding | {"epoch": binding["epoch"] + 1}), "operations_binding"),
                ),
            )

    def _record_character_edit(self, before, after, previous_revision, origin, proposal_id="", expires_at=None):
        self.db.execute(
            "INSERT INTO character_edits(character_id,version,revision,previous_revision,before_config,after_config,"
            "origin,proposal_id,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (after["id"], after["version"], uuid4().hex, previous_revision,
             dump(editable_character(before)), dump(editable_character(after)),
             origin, proposal_id, time.time(), expires_at),
        )

    def _expire_character_overrides(self):
        with self._lock:
            owns_transaction = not self.db.in_transaction
            with self.db if owns_transaction else nullcontext():
                if owns_transaction:
                    self.db.execute("BEGIN IMMEDIATE")
                rows = self.all(
                    "SELECT v.config AS base,o.config,e.revision FROM character_overrides o "
                    "JOIN character_versions v USING(character_id,version) JOIN character_edits e ON e.seq=("
                    "SELECT MAX(seq) FROM character_edits WHERE character_id=o.character_id AND version=o.version "
                    "AND origin<>'display') "
                    "WHERE o.expires_at<=?", (time.time(),),
                )
                for row in rows:
                    base = editable_character(_read_character(row["base"]))
                    key = (base["id"], base["version"])
                    self.db.execute("DELETE FROM character_overrides WHERE character_id=? AND version=?", key)
                    self._write_character_content(base)
                    self._record_character_edit(_read_character(row["config"]), base, row["revision"], "expired")
                    self._expired_cards.add(key)

    def expire_character_edits(self):
        with self._lock:
            if self.one("SELECT 1 FROM character_overrides WHERE expires_at<=?", (time.time(),)):
                self._expire_character_overrides()
            expired, self._expired_cards = self._expired_cards, set()
            return expired

    def replace_character(self, config, *, expected_revision=None, expected_web_revision=None, origin="manual", proposal_id="",
                          expires_at=None, from_base=False):
        with self._lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            state = self.character_edit_state(config["id"])
            if proposal_id and self.get("active_character") != config["id"]:
                raise CharacterConflict("当前角色已切换，请重新预览")
            if expected_revision is not None and expected_revision != state.revision:
                raise CharacterConflict("角色卡已修改，请重新读取后再保存")
            if expected_web_revision is not None and expected_web_revision != state.web_revision:
                raise CharacterConflict("角色资料已修改，请重新读取后再保存")
            current = state.card
            data = validate_character_edit(config, current)
            display_name = data.pop("display_name", None)
            if expires_at is not None and (state.expires_at is not None or expires_at <= time.time()):
                raise CharacterConflict("临时覆盖已变化，请重新预览")
            data["version"] = current["version"]
            if "aliases" not in current and "aliases" in data:
                without_aliases = {key: value for key, value in data.items() if key != "aliases"}
                if data["aliases"] == self.persona_defaults(without_aliases).get("aliases"):
                    data = without_aliases
            original = validate_character_edit(editable_character(current), current)
            original.pop("display_name", None)
            old_name = self.web_character(current).get("display_name")
            name_changed = display_name is not None and display_name != old_name
            if data == original and not name_changed and not (from_base and state.expires_at):
                return data
            if name_changed:
                self.db.execute("INSERT OR REPLACE INTO kv VALUES(?,?)",
                                ("character_display:" + data["id"], dump(display_name)))
            before = current if old_name is None else current | {"display_name": old_name}
            if data == original and name_changed:
                self._record_character_edit(before, self.web_character(data), state.web_revision, "display")
                return data
            primary = editable_character(state.base)
            primary.pop("display_name", None)
            if state.expires_at and not from_base:
                data = _without_unchanged_overrides(data, original, primary)
            key = (data["id"], data["version"])
            if expires_at is not None:
                self.db.execute(
                    "INSERT INTO character_overrides VALUES(?,?,?,?)",
                    (*key, dump(data | {"_edit_identity": uuid4().hex}), expires_at),
                )
            elif state.expires_at:
                self.db.execute("DELETE FROM character_overrides WHERE character_id=? AND version=?", key)
            if data != original or state.expires_at:
                self._write_character_content(primary if expires_at is not None else data)
            self._record_character_edit(
                before, self.web_character(data), state.revision, origin, proposal_id, expires_at,
            )
            # A newer edit refreshes the same session itself. Do not replay an old expiry later.
            self._expired_cards.discard(key)
        return data

    def activate(self, character_id, version=None):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            character = self.managed_character(character_id, version)
            self.db.execute(
                "UPDATE characters SET active_version=? WHERE id=?", (character["version"], character_id)
            )
            self.db.execute(
                "INSERT OR REPLACE INTO kv VALUES('active_character',?)", (dump(character_id),)
            )
            return character

    def user(self, event):
        if not event.platform_user_id:
            return None
        row = self.one(
            "SELECT id FROM users WHERE platform=? AND platform_user_id=?",
            (event.platform, event.platform_user_id),
        )
        return row["id"] if row else None

    def ensure_user(self, platform, platform_user_id, display_name):
        self.execute(
            "INSERT INTO users(platform,platform_user_id,display_name) VALUES(?,?,?) "
            "ON CONFLICT(platform,platform_user_id) DO UPDATE SET display_name=CASE WHEN excluded.display_name!='' THEN excluded.display_name ELSE users.display_name END",
            (platform, platform_user_id, display_name),
        )
        return self.one(
            "SELECT id FROM users WHERE platform=? AND platform_user_id=?",
            (platform, platform_user_id),
        )["id"]

    def relationship(self, character_id, user_id):
        row = self.one(
            "SELECT data FROM relations WHERE character_id=? AND user_id=?", (character_id, user_id)
        )
        return json.loads(row["data"]) if row else {}

    def duplicate_event(self, event):
        key = dump([event.platform, event.room_id, event.event_id])
        existing = self.one("SELECT id FROM events WHERE event_key=?", (key,))
        if existing:
            self.execute("UPDATE events SET duplicates=duplicates+1 WHERE id=?", (existing["id"],))
            return existing["id"]
        return None

    def add_event(self, event, session_id, status, reason=None):
        if existing := self.duplicate_event(event):
            return existing, False
        key = dump([event.platform, event.room_id, event.event_id])
        user_id = self.user(event)
        cursor = self.execute(
            "INSERT INTO events(event_key,event_id,session_id,user_id,payload,status,reason,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (key, event.event_id, session_id, user_id, event.model_dump_json(), status, reason, time.time()),
        )
        return cursor.lastrowid, True

    def event(self, event_id):
        row = self.one("SELECT * FROM events WHERE id=?", (event_id,))
        row["payload"] = json.loads(row["payload"])
        return row

    def job(self, job_id):
        return self.one("SELECT * FROM jobs WHERE id=?", (job_id,))

    def update_job(self, job_id, **fields):
        allowed = {
            "status",
            "text",
            "emotion",
            "animation_id",
            "audio_ref",
            "error",
            "llm_ms",
            "tts_ms",
            "playback_token",
            "answer_check",
            "media",
        }
        if not fields.keys() <= allowed:
            raise ValueError("未知任务字段")
        if isinstance(fields.get("answer_check"), (dict, list)):
            fields["answer_check"] = dump(fields["answer_check"])
        if isinstance(fields.get("media"), dict):
            fields["media"] = dump(fields["media"])
        fields["updated_at"] = time.time()
        self.execute(
            "UPDATE jobs SET " + ",".join(f"{k}=?" for k in fields) + " WHERE id=?",
            (*fields.values(), job_id),
        )

    def recent(self, session_id, character_id, limit=4):
        rows = self.all(
            "SELECT event_text,reply_text FROM conversations WHERE session_id=? AND character_id=? "
            "ORDER BY id DESC LIMIT ?",
            (session_id, character_id, limit),
        )
        return list(reversed(rows))

    def complete(self, job_id, spoken_text):
        job = self.job(job_id)
        if job["status"] != "playing":
            return False
        event = self.event(job["event_id"])
        with self.db:
            self.db.execute(
                "UPDATE jobs SET status='completed',text=?,updated_at=? WHERE id=?",
                (spoken_text, time.time(), job_id),
            )
            self.db.execute("UPDATE events SET status='completed' WHERE id=?", (event["id"],))
            if event["payload"]["type"] in (*NON_SPEECH_LIVE_TYPES, "idle"):
                return True
            self.db.execute(
                "INSERT OR IGNORE INTO conversations(session_id,character_id,user_id,event_text,"
                "reply_text,job_id,created_at) VALUES(?,?,?,?,?,?,?)",
                (
                    job["session_id"],
                    job["character_id"],
                    event["user_id"],
                    event["payload"]["text"],
                    spoken_text,
                    job_id,
                    time.time(),
                ),
            )
        return True
