"""Source visibility shared by live receipts and memory readers."""

from .sources import has_table

PRIVATE_LIVE_VOICE_PLATFORM = "voice_bridge"


def private_live_event_sql(payload_column: str) -> str:
    return f"COALESCE(json_extract({payload_column}, '$.platform'), '') = '{PRIVATE_LIVE_VOICE_PLATFORM}'"


def private_live_job_sql(job_id_column: str) -> str:
    return (
        "EXISTS (SELECT 1 FROM jobs private_job JOIN events private_event ON private_event.id=private_job.event_id "
        f"WHERE private_job.id={job_id_column} AND {private_live_event_sql('private_event.payload')})"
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
        f"AND {private_live_job_sql('memories.source_key')}"
    )
    excluded = {row["id"] for row in rows}
    if has_table(store.db, "grounded_memory"):
        rows = store.all(
            "SELECT memories.id FROM memories JOIN grounded_memory g ON memories.source_key=('mig:gm:' || g.id) "
            "WHERE memories.scope='public' AND memories.source='legacy_grounded_memory' "
            f"AND ({private_live_grounded_sql('g.scope', 'g.event_id')})"
        )
        excluded.update(row["id"] for row in rows)
    if has_table(store.db, "memory_dreaming_runs"):
        source_key = "json_extract(op.value, '$.source_key')"
        rows = store.all(
            "SELECT DISTINCT json_extract(op.value, '$.memory_id') AS id "
            "FROM memory_dreaming_runs run, json_each(run.details_json, '$.operations') op "
            "WHERE run.scope='public' AND json_extract(op.value, '$.outcome')='merged' "
            f"AND {private_live_job_sql(source_key)}"
        )
        excluded.update(row["id"] for row in rows if row["id"])
    return excluded
