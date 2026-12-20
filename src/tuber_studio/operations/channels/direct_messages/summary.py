"""Scoped, text-free inbox counts. Never mix contacts, incoming rows and drafts."""

from ....core.inbound import InboundKind


def inbound_counts(store, account_id: str, character_id: str) -> list[dict]:
    if not account_id or not character_id:
        return []
    # The lightweight notification collector can start without a DM store.
    columns = {r[1] for r in store.db.execute("PRAGMA table_info(dm_inbox)")}
    if not {"platform", "platform_user_id", "account_id", "character_id", "source_kind", "sent_at"} <= columns:
        return []
    cutoff = store.get(f"message_inbox_cutoff:{account_id}:{character_id}")
    return store.all(
        """SELECT platform,source_kind,COUNT(*) AS messages,
                  COUNT(DISTINCT platform_user_id) AS conversations,
                  SUM(CASE WHEN sent_at<? THEN 1 ELSE 0 END) AS historical
           FROM dm_inbox WHERE account_id=? AND character_id=?
           GROUP BY platform,source_kind ORDER BY platform,source_kind""",
        (cutoff, account_id, character_id),
    )


def user_messages(counts: list[dict]) -> int:
    return sum(i["messages"] for i in counts if i["source_kind"] == InboundKind.USER)
