"""Dates of completed domain activity and authorized prior contact, without private excerpts."""

from ...core.models import content_hash
from ...core.time import _parse_unix_ts, format_relative_elapsed

LONG_GAP_SECONDS = 86400


def owner_history_preference(store, owner_id, character_id, enabled=None):
    key = "owner_chat_history:" + content_hash([owner_id, character_id])
    value = store.get(key, {"history_enabled": True, "history_revision": 0})
    if enabled is not None and value["history_enabled"] != enabled:
        value = {"history_enabled": enabled, "history_revision": value["history_revision"] + 1}
        store.set(key, value)
    return value


def owner_conversation_key(owner_id, character_id):
    return f"operator_conversation:{owner_id}:{character_id}"


def long_gap(timestamp, *, now, timezone="Asia/Taipei"):
    previous, current = _parse_unix_ts(timestamp), _parse_unix_ts(now)
    if previous is None or current is None or current - previous < LONG_GAP_SECONDS:
        return ""
    return format_relative_elapsed(previous, now=current, tz_name=timezone, include_hm=False)


def latest_autonomous_activity(store, character, account_id, now):
    """Observe only completed rounds with recorded work or receipt-backed autonomous writes."""
    timestamps = []
    scope = (account_id, character["id"], character["version"], now)
    if store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='browsing_rounds'"):
        row = store.one(
            "SELECT MAX(updated_at) AS at FROM browsing_rounds WHERE account_id=? AND character_id=? "
            "AND character_version=? AND updated_at<=? AND preview=0 AND status IN ('completed','partial') "
            "AND COALESCE(source_pipeline,'discovery')!='manual' AND json_valid(config) AND json_valid(metrics) "
            "AND COALESCE(json_extract(config,'$.full_video'),0)=0 "
            "AND (COALESCE(json_extract(metrics,'$.viewed'),0)>0 OR COALESCE(json_extract(metrics,'$.prepared'),0)>0)",
            scope,
        )
        timestamps.append(_parse_unix_ts(row["at"]))
    if store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dynamic_posts'"):
        row = store.one(
            "SELECT MAX(published_at) AS at FROM dynamic_posts WHERE account_id=? AND character_id=? "
            "AND character_version=? AND published_at<=? AND manual=0 AND status='published' "
            "AND json_valid(receipt) AND COALESCE(CAST(json_extract(receipt,'$.dynamic_id') AS TEXT),'')!=''", scope,
        )
        timestamps.append(_parse_unix_ts(row["at"]))
    if store.one("SELECT 1 FROM sqlite_master WHERE type='view' AND name='operation_write_attempts'"):
        row = store.one(
            "SELECT MAX(started_at) AS at FROM operation_write_attempts WHERE account_id=? AND character_id=? "
            "AND character_version=? AND started_at<=? AND automatic=1 AND resolved_status='published'", scope,
        )
        timestamps.append(_parse_unix_ts(row["at"]))
    return max((ts for ts in timestamps if ts is not None), default=None)


def previous_owner_contact(store, memory, scope, now):
    preference = owner_history_preference(store, scope.principal, scope.character_id)
    if not preference["history_enabled"] or not store.one(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='operator_chat_turns'"
    ):
        return None
    conversation = store.get(owner_conversation_key(scope.principal, scope.character_id), scope.character_id)
    row = store.one(
        "SELECT request_id,created_at FROM operator_chat_turns WHERE character_id=? AND character_version=? "
        "AND json_extract(result,'$.account_id')=? AND json_extract(result,'$.owner_source')=? "
        "AND COALESCE(json_extract(result,'$.conversation_id'),character_id)=? "
        "AND length(trim(message))>0 AND COALESCE(json_extract(result,'$.assistant_only'),0)=0 AND created_at<=? "
        "ORDER BY created_at DESC,request_id DESC LIMIT 1",
        (scope.character_id, scope.character_version, scope.account_id, scope.principal, conversation, now),
    )
    identity = (scope.account_id, scope.character_id, scope.character_version)
    if row and _parse_unix_ts(row["created_at"]) and memory.history_turn_available(identity, "turn:" + row["request_id"], scope.principal):
        return {"request_id": row["request_id"], "at": row["created_at"], "conversation": conversation,
                "history_revision": preference["history_revision"]}
    return None
