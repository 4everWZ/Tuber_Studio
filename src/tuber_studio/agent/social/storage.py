"""Durable local inbox/outbox, remote cursors and encrypted session material."""

import base64
import hashlib
import json

from cryptography.fernet import Fernet, InvalidToken

from ...core.store import dump


def install(store):
    with store._lock, store.db:
        store.db.executescript("""
        CREATE TABLE IF NOT EXISTS social_accounts(
            channel TEXT PRIMARY KEY, platform TEXT NOT NULL, scope_key TEXT NOT NULL,
            state TEXT NOT NULL, account_id TEXT NOT NULL, name TEXT NOT NULL,
            token TEXT NOT NULL, caps TEXT NOT NULL, policy TEXT NOT NULL DEFAULT '{}',
            epoch TEXT NOT NULL, owner TEXT NOT NULL DEFAULT '', binding TEXT NOT NULL DEFAULT '',
            cursor TEXT NOT NULL DEFAULT '', qr TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',
            last_sync REAL NOT NULL DEFAULT 0, granted_at REAL NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS social_threads(
            id TEXT PRIMARY KEY, channel TEXT NOT NULL, account_id TEXT NOT NULL, scope_key TEXT NOT NULL,
            scope TEXT NOT NULL, peer TEXT NOT NULL, name TEXT NOT NULL, muted INTEGER NOT NULL DEFAULT 0,
            departed INTEGER NOT NULL DEFAULT 0, person_id TEXT NOT NULL DEFAULT '', revision INTEGER NOT NULL DEFAULT 0,
            UNIQUE(channel,account_id,scope_key,scope,peer)
        );
        CREATE TABLE IF NOT EXISTS social_challenges(
            channel TEXT PRIMARY KEY, thread TEXT NOT NULL, code_hash TEXT NOT NULL, expires REAL NOT NULL,
            epoch TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS social_messages(
            id TEXT PRIMARY KEY, thread TEXT NOT NULL REFERENCES social_threads(id), direction TEXT NOT NULL,
            wire_id TEXT NOT NULL, sender TEXT NOT NULL, name TEXT NOT NULL DEFAULT '', text TEXT NOT NULL,
            at REAL NOT NULL, mentioned INTEGER NOT NULL DEFAULT 0, forwarded INTEGER NOT NULL DEFAULT 0,
            quote TEXT NOT NULL DEFAULT '', state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
            receipt TEXT NOT NULL DEFAULT '', reply_to TEXT NOT NULL DEFAULT '', context TEXT NOT NULL DEFAULT '',
            grant TEXT NOT NULL DEFAULT '', audit TEXT NOT NULL DEFAULT '', request_hash TEXT NOT NULL DEFAULT '',
            UNIQUE(thread,direction,wire_id)
        );
        CREATE TABLE IF NOT EXISTS social_shares(
            message TEXT PRIMARY KEY REFERENCES social_messages(id) ON DELETE CASCADE,
            stamp TEXT NOT NULL, nonce TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS social_policy_settings(
            scope_key TEXT PRIMARY KEY,
            preferred_contact_channel TEXT NOT NULL DEFAULT '',
            studio_incoming_calls INTEGER NOT NULL DEFAULT 0,
            revision INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS social_permission_overrides(
            id TEXT PRIMARY KEY,
            scope_key TEXT NOT NULL,
            channel TEXT NOT NULL DEFAULT '',
            account_id TEXT NOT NULL DEFAULT '',
            owner_uid TEXT NOT NULL DEFAULT '',
            binding TEXT NOT NULL DEFAULT '',
            overrides_json TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            revoked_at REAL
        );
        CREATE INDEX IF NOT EXISTS social_overrides_lookup
            ON social_permission_overrides(scope_key, channel, revoked_at, expires_at);
        CREATE TABLE IF NOT EXISTS social_approval_grants(
            id TEXT PRIMARY KEY,
            grant_kind TEXT NOT NULL DEFAULT 't1',
            request_id TEXT NOT NULL,
            scope_key TEXT NOT NULL,
            channel TEXT NOT NULL,
            account_id TEXT NOT NULL,
            thread_id TEXT NOT NULL,
            owner_uid TEXT NOT NULL,
            binding TEXT NOT NULL,
            account_epoch TEXT NOT NULL,
            preview_version TEXT NOT NULL,
            optimistic_scope_hash TEXT NOT NULL,
            scope TEXT NOT NULL,
            selected_op_ids_json TEXT NOT NULL,
            expected_value INTEGER,
            approve_code_hash TEXT NOT NULL DEFAULT '',
            cancel_code_hash TEXT NOT NULL DEFAULT '',
            approve_token_hash TEXT NOT NULL DEFAULT '',
            cancel_token_hash TEXT NOT NULL DEFAULT '',
            dispatch_message_id TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT 'pending',
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            resolved_at REAL,
            resolution_reason TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS social_approvals_lookup
            ON social_approval_grants(request_id, scope_key, state);
        CREATE INDEX IF NOT EXISTS social_approvals_channel
            ON social_approval_grants(channel, thread_id, state, expires_at);
        CREATE INDEX IF NOT EXISTS social_messages_state ON social_messages(state,thread);
        CREATE INDEX IF NOT EXISTS social_timeline ON social_messages(thread);
        CREATE INDEX IF NOT EXISTS social_replies ON social_messages(thread,reply_to,state);
        CREATE INDEX IF NOT EXISTS social_endpoints ON social_threads(scope_key,person_id);
        UPDATE social_messages SET state='uncertain',reason='进程中断，只能核对原提交' WHERE state='sending';
        UPDATE social_messages SET state='blocked',reason='处理已中断，请人工核对' WHERE state='processing';
        UPDATE social_approval_grants SET state='revoked',resolution_reason='进程中断，原外部确认已失效' WHERE state='processing';
        """)
        if "timeline_revision" not in {row[1] for row in store.db.execute("PRAGMA table_info(social_threads)")}:
            store.db.execute("ALTER TABLE social_threads ADD COLUMN timeline_revision INTEGER NOT NULL DEFAULT 0")
        for action, row in (("insert", "NEW"), ("update", "NEW"), ("delete", "OLD")):
            store.db.execute(f"""
                CREATE TRIGGER IF NOT EXISTS social_revision_{action} AFTER {action} ON social_messages
                BEGIN
                    UPDATE social_threads SET timeline_revision=timeline_revision+1 WHERE id={row}.thread;
                END
            """)
        store.db.execute("""
            CREATE TRIGGER IF NOT EXISTS social_revision_shares AFTER INSERT ON social_shares
            BEGIN
                UPDATE social_threads SET timeline_revision=timeline_revision+1 WHERE id=(
                    SELECT thread FROM social_messages WHERE id=NEW.message);
            END
        """)
        columns = {row[1] for row in store.db.execute("PRAGMA table_info(social_messages)")}
        if "source_kind" not in columns:
            store.db.execute("ALTER TABLE social_messages ADD COLUMN source_kind TEXT NOT NULL DEFAULT 'self'")
            # Existing typed transports admitted only direct and group messages.
            # Some blocked entries were lifecycle events with no sender classification.
            store.db.execute("""
                UPDATE social_messages AS m SET source_kind=CASE
                  WHEN m.state='blocked' THEN 'unknown'
                  WHEN t.scope='group' THEN 'group' ELSE 'user' END
                FROM social_threads AS t WHERE t.id=m.thread AND m.direction='in'
            """)
        for column in ("voice", "duration_ms"):
            if column not in columns:
                store.db.execute(f"ALTER TABLE social_messages ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
        approval_cols = {row[1] for row in store.db.execute("PRAGMA table_info(social_approval_grants)")}
        if "grant_kind" not in approval_cols:
            store.db.execute("ALTER TABLE social_approval_grants ADD COLUMN grant_kind TEXT NOT NULL DEFAULT 't1'")
        if "expected_value" not in approval_cols:
            store.db.execute("ALTER TABLE social_approval_grants ADD COLUMN expected_value INTEGER")
        store.db.execute(
            "UPDATE social_messages SET context='' WHERE voice=1 AND direction='in' AND text='' AND state='blocked' AND context<>''"
        )


class Secrets:
    def __init__(self, settings):
        self.settings = settings
        self._box = None

    @property
    def box(self):
        if self._box is None:
            key = self.settings._secret("social-session-key").encode()
            self._box = Fernet(base64.urlsafe_b64encode(hashlib.sha256(key).digest()))
        return self._box

    def seal(self, value):
        return self.box.encrypt(dump(value).encode()).decode() if value else ""

    def read(self, raw, empty=None):
        if not raw:
            return empty
        try:
            return json.loads(self.box.decrypt(raw.encode()))
        except (InvalidToken, ValueError):
            raise ValueError("无法还原渠道凭据，请核对本机密钥或重新登录") from None
