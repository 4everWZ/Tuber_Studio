"""Source visibility shared by live receipts and memory readers."""

from ...core.models import NON_SPEECH_LIVE_TYPES
from .sources import has_table

PRIVATE_LIVE_VOICE_PLATFORM = "voice_bridge"
HANDOFF_PLATFORM = "operator_handoff"


def private_live_event_sql(payload_column: str) -> str:
    return f"COALESCE(json_extract({payload_column}, '$.platform'), '') IN ('{PRIVATE_LIVE_VOICE_PLATFORM}', '{HANDOFF_PLATFORM}')"


def non_speech_live_event_sql(payload_column: str) -> str:
    """SQL predicate for media receipts, distinct from natural-language speech."""
    types = ", ".join(f"'{kind}'" for kind in NON_SPEECH_LIVE_TYPES)
    return f"COALESCE(json_extract({payload_column}, '$.type'), '') IN ({types})"


def non_speech_live_job_sql(job_id_column: str) -> str:
    return (
        "EXISTS (SELECT 1 FROM jobs media_job JOIN events media_event ON media_event.id=media_job.event_id "
        f"WHERE media_job.id={job_id_column} AND {non_speech_live_event_sql('media_event.payload')})"
    )


def public_playback_sql() -> str:
    """Predicate for jobs j joined to events e, shared by room recall and activity counts."""
    return (
        "j.status='completed' AND LENGTH(TRIM(j.text))>0 "
        f"AND NOT ({private_live_event_sql('e.payload')}) "
        "AND COALESCE(e.event_id, '') NOT GLOB 'voice:*' "
        f"AND NOT ({non_speech_live_event_sql('e.payload')}) "
        "AND (json_extract(j.answer_check, '$.fictional_life') IS NULL "
        "OR json_type(j.answer_check, '$.fictional_life.public')='true')"
    )


def private_live_job_sql(job_id_column: str) -> str:
    return (
        "EXISTS (SELECT 1 FROM jobs private_job JOIN events private_event ON private_event.id=private_job.event_id "
        f"WHERE private_job.id={job_id_column} AND {private_live_event_sql('private_event.payload')})"
    )


def non_speech_live_grounded_sql(scope_column: str, event_id_column: str) -> str:
    return (
        f"{scope_column} GLOB 'live:*' AND EXISTS (SELECT 1 FROM events media_event "
        f"WHERE media_event.session_id=SUBSTR({scope_column}, 6) AND media_event.event_id={event_id_column} "
        f"AND {non_speech_live_event_sql('media_event.payload')})"
    )


def private_live_grounded_sql(scope_column: str, event_id_column: str) -> str:
    return (
        f"{scope_column} GLOB 'live:*' AND ({event_id_column} GLOB 'voice:*' OR EXISTS ("
        "SELECT 1 FROM events private_event "
        f"WHERE private_event.session_id=SUBSTR({scope_column}, 6) AND private_event.event_id={event_id_column} "
        f"AND {private_live_event_sql('private_event.payload')}))"
    )


def private_live_memory_ids(store) -> set[str]:
    """Keep legacy public memory derived from director audio out of new prompts."""
    if not all(has_table(store.db, table) for table in ("jobs", "events", "memories")):
        return set()
    rows = store.all(
        "SELECT id FROM memories WHERE scope='public' AND source='dreaming' "
        f"AND ({private_live_job_sql('memories.source_key')} OR {non_speech_live_job_sql('memories.source_key')})"
    )
    excluded = {row["id"] for row in rows}
    if has_table(store.db, "grounded_memory"):
        rows = store.all(
            "SELECT memories.id FROM memories JOIN grounded_memory g ON memories.source_key=('mig:gm:' || g.id) "
            "WHERE memories.scope='public' AND memories.source='legacy_grounded_memory' "
            f"AND ({private_live_grounded_sql('g.scope', 'g.event_id')} OR {non_speech_live_grounded_sql('g.scope', 'g.event_id')})"
        )
        excluded.update(row["id"] for row in rows)
    if has_table(store.db, "memory_dreaming_runs"):
        source_key = "json_extract(op.value, '$.source_key')"
        rows = store.all(
            "SELECT DISTINCT json_extract(op.value, '$.memory_id') AS id "
            "FROM memory_dreaming_runs run, json_each(run.details_json, '$.operations') op "
            "WHERE run.scope='public' AND json_extract(op.value, '$.outcome')='merged' "
            f"AND ({private_live_job_sql(source_key)} OR {non_speech_live_job_sql(source_key)})"
        )
        excluded.update(row["id"] for row in rows if row["id"])
    return excluded


def spoken_episode(*, job_id, session_id, character_id, event, spoken, check, occurred_at):
    """Project a completed playback, never the planning inputs or the underlying story."""
    story = check.get("fictional_life")
    if story is not None and (not isinstance(story, dict) or story.get("public") is not True):
        return None
    event_id = str(event.get("event_id") or "")
    kind = str(event.get("type") or "chat")
    spoken = str(spoken or "").strip()
    if (
        not spoken or kind in NON_SPEECH_LIVE_TYPES or event_id.startswith("voice:")
        or event.get("platform") in {PRIVATE_LIVE_VOICE_PLATFORM, HANDOFF_PLATFORM}
    ):
        return None
    speaker = str(event.get("display_name") or "").strip()
    user_text = str(event.get("text") or "").strip()
    label = "直播台词（含角色故事）" if story else "直播播报"
    prompt = f"回应（{speaker or '观众'}）：{user_text[:140]} → " if user_text else ""
    return {
        "entry_id": f"live:{job_id}", "source_kind": "live_spoken_episode", "source_key": str(job_id),
        "scope": "public", "character_id": str(character_id or ""),
        "account_id": str((event.get("metadata") or {}).get("_live_account") or event.get("account_id") or ""),
        "resource": "", "root_id": "", "author_name": speaker,
        "author_uid": str(event.get("platform_user_id") or event.get("uid") or "").strip(),
        "title": label, "content": f"{label}：{prompt}{spoken[:320]}",
        "search_text": f"{speaker} {user_text} {spoken} {session_id}",
        "metadata": {
            "origin": "live_spoken_episode", "job_id": str(job_id), "session_id": session_id,
            "event_id": event_id, "event_type": kind, "speaker": speaker or "观众",
            "user_text": user_text[:240], "spoken_text": spoken[:400], "fictional_context": bool(story),
        },
        "occurred_at": occurred_at,
    }
