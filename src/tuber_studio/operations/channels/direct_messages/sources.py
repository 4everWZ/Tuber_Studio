"""One source projection for inbox processing, draft recovery and the workbench."""

from ....core.inbound import InboundKind
from ....infra.platforms.bilibili.messages import historical_dm_kind


def install_sources(store):
    db = store.db
    if "source_kind" not in {row[1] for row in db.execute("PRAGMA table_info(dm_inbox)")}:
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("ALTER TABLE dm_inbox ADD COLUMN source_kind TEXT NOT NULL DEFAULT 'unknown'")
            # A text/image type alone cannot reconstruct a stripped sender envelope.
            for row in db.execute(
                "SELECT id,metadata,platform_user_id,account_id FROM dm_inbox WHERE platform='bilibili'"
            ):
                kind = historical_dm_kind(row["metadata"], row["platform_user_id"], row["account_id"])
                if kind != InboundKind.UNKNOWN:
                    db.execute("UPDATE dm_inbox SET source_kind=? WHERE id=?", (kind, row["id"]))
    db.executescript("""
        CREATE VIEW IF NOT EXISTS dm_user_inbox AS
            SELECT * FROM dm_inbox WHERE source_kind='user' AND platform_user_id<>account_id;
        CREATE VIEW IF NOT EXISTS dm_reply_sources AS
            SELECT d.id, i.source_kind AS inbound_kind, i.sent_at,
                CASE WHEN u.id IS NULL OR EXISTS (
                    SELECT 1 FROM json_each(CASE WHEN json_valid(d.answer_check)
                        THEN d.answer_check END,'$.reply_incoming_ids') j
                    LEFT JOIN dm_user_inbox r ON j.type='integer' AND r.id=j.value AND
                        (r.account_id,r.character_id,r.platform,r.platform_user_id)=
                        (d.account_id,d.character_id,d.platform,d.platform_user_id)
                    WHERE r.id IS NULL
                ) THEN 0 ELSE 1 END AS reply_eligible
            FROM dm_drafts d LEFT JOIN dm_inbox i ON i.id=d.source_id AND
                (i.account_id,i.character_id,i.platform,i.platform_user_id)=
                (d.account_id,d.character_id,d.platform,d.platform_user_id)
            LEFT JOIN dm_user_inbox u ON u.id=i.id
            WHERE d.source_kind='message';
        CREATE VIEW IF NOT EXISTS dm_actionable_drafts AS
            SELECT d.* FROM dm_drafts d
            WHERE d.status IN ('publishing','publish_uncertain') OR d.source_kind<>'message'
               OR EXISTS (SELECT 1 FROM dm_reply_sources r WHERE r.id=d.id AND r.reply_eligible);
    """)


def reply_eligible(store, draft):
    if draft["source_kind"] != "message":
        return True
    source = store.one("SELECT reply_eligible FROM dm_reply_sources WHERE id=?", (draft["id"],))
    return bool(source and source["reply_eligible"])


def require_reply_sources(store, draft):
    if not reply_eligible(store, draft):
        raise ValueError("私信来源未核实为该会话的用户来信，不能回复")


def mark_sources(store, users, messages, drafts, account, character):
    """Read the saved baseline without establishing one by opening the workbench."""
    cutoff = store.get(f"message_inbox_cutoff:{account}:{character}")

    def historical(timestamp):
        return bool(cutoff is not None and timestamp is not None and timestamp < cutoff)

    for row in (*users, *messages):
        row["historical"] = historical(row.get("sent_at", row.get("recent")))
        row["reply_eligible"] = row.get("source_kind") == InboundKind.USER and row["platform_user_id"] != account
    if not drafts:
        return
    sources = {row["id"]: row for row in store.all(
        f"SELECT * FROM dm_reply_sources WHERE id IN ({','.join('?' for _ in drafts)})",
        tuple(draft["id"] for draft in drafts),
    )}
    for draft in drafts:
        source = sources.get(draft["id"], {})
        draft["inbound_kind"] = source.get("inbound_kind")
        draft["reply_eligible"] = bool(source.get("reply_eligible")) if draft["source_kind"] == "message" else None
        draft["historical"] = historical(source.get("sent_at"))
