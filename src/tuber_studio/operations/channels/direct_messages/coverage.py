"""Indexed, recipient-scoped coverage. A draft claim is never a delivery receipt."""

def install_coverage(store):
    db = store.db
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dm_draft_coverage'").fetchone():
        return
    # Keep historic source links when a retired body is compressed. Only the
    # originally selected incoming IDs may be linked, never all recent messages.
    def insert(source):
        return f"""
            INSERT OR IGNORE INTO dm_draft_coverage(draft_id,incoming_id)
            SELECT d.id,i.id FROM dm_drafts d
            JOIN json_each(CASE WHEN json_valid(d.answer_check)
                                THEN d.answer_check ELSE '{{}}' END,'$.reply_incoming_ids') j
            JOIN dm_inbox i ON i.id=j.value AND j.type='integer'
              AND (i.account_id,i.character_id,i.platform,i.platform_user_id)=
                  (d.account_id,d.character_id,d.platform,d.platform_user_id)
            WHERE d.source_kind='message' AND {source};
        """

    db.executescript(f"""
        BEGIN IMMEDIATE;
        CREATE TABLE dm_draft_coverage(draft_id INTEGER NOT NULL,incoming_id INTEGER NOT NULL,
            PRIMARY KEY(draft_id,incoming_id));
        CREATE INDEX dm_covered ON dm_draft_coverage(incoming_id,draft_id);
        {insert('1')}
        CREATE TRIGGER dm_cover_added AFTER INSERT ON dm_drafts WHEN NEW.source_kind='message'
        BEGIN
          {insert('d.id=NEW.id')}
        END;
        CREATE TRIGGER dm_cover_updated AFTER UPDATE OF answer_check ON dm_drafts
        WHEN NEW.source_kind='message' AND NEW.status!='cancelled'
        BEGIN
          DELETE FROM dm_draft_coverage WHERE draft_id=NEW.id;
          {insert('d.id=NEW.id')}
        END;
        CREATE TRIGGER dm_cover_removed AFTER DELETE ON dm_drafts
        BEGIN DELETE FROM dm_draft_coverage WHERE draft_id=OLD.id; END;
        COMMIT;
    """)


def incoming_states(store, incoming):
    """Resolve all visible original and merged messages with one indexed query."""
    if not incoming:
        return []
    ids = [row["id"] for row in incoming]
    rows = store.all(f"""
        SELECT i.id, s.outgoing_id,
            EXISTS(SELECT 1 FROM dm_operator_replies r
                WHERE r.platform=i.platform AND r.account_id=i.account_id AND r.platform_user_id=i.platform_user_id
                  AND r.character_id=i.character_id AND r.message_id=s.outgoing_id AND r.origin='operator') AS taken,
            COALESCE((SELECT MAX(draft_id) FROM dm_draft_coverage WHERE incoming_id=i.id),
                     (SELECT d.id FROM dm_drafts d WHERE d.account_id=i.account_id AND d.source_kind='message'
                      AND d.source_id=i.id AND d.character_id=i.character_id AND d.platform=i.platform
                      AND d.platform_user_id=i.platform_user_id)) AS draft_id
        FROM dm_inbox i LEFT JOIN dm_incoming_settlements s ON s.incoming_id=i.id
        WHERE i.id IN ({','.join('?' for _ in ids)})
    """, ids)
    states = {row["id"]: {"draft_id": row["draft_id"], "settlement": (
        "operator" if row["taken"] else "settled" if row["outgoing_id"] else None
    )} for row in rows}
    return [item | states[item["id"]] for item in incoming]
