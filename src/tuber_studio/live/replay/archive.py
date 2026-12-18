"""Durable recording, media sequence and public event records. No cascading dependency on live jobs."""

from ...core.replay import MAX_DRIFT_MS
from ...core.store import dump
from .models import ReplayEvent


def initialize(store):
    store.db.executescript("""
        CREATE TABLE IF NOT EXISTS replay_owners(
            owner_id TEXT PRIMARY KEY,account_id TEXT NOT NULL,character_id TEXT NOT NULL,character_version INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS replay_recordings(
            id TEXT PRIMARY KEY,session_id TEXT NOT NULL,started_at REAL NOT NULL,ended_at REAL,
            expires_at REAL,state TEXT NOT NULL,reason TEXT NOT NULL DEFAULT '',last_seen REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS replay_segments(
            id TEXT PRIMARY KEY,recording_id TEXT NOT NULL,sequence INTEGER NOT NULL,
            start_ms INTEGER NOT NULL,end_ms INTEGER NOT NULL,asset_id TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL,reason TEXT NOT NULL DEFAULT '',UNIQUE(recording_id,sequence)
        );
        CREATE TABLE IF NOT EXISTS replay_events(
            recording_id TEXT NOT NULL, at_ms INTEGER NOT NULL,kind TEXT NOT NULL,
            text TEXT NOT NULL,speaker TEXT NOT NULL,emotion TEXT NOT NULL,source TEXT NOT NULL,
            UNIQUE(recording_id,kind,source)
        );
        CREATE INDEX IF NOT EXISTS replay_clock ON replay_events(recording_id,at_ms);
        CREATE TABLE IF NOT EXISTS replay_candidates(
            id TEXT PRIMARY KEY,recording_id TEXT NOT NULL,start_ms INTEGER NOT NULL,end_ms INTEGER NOT NULL,
            title TEXT NOT NULL,reason TEXT NOT NULL,state TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS replay_ranges(
            owner_id TEXT NOT NULL,start_ms INTEGER NOT NULL,end_ms INTEGER NOT NULL,
            PRIMARY KEY(owner_id,start_ms)
        );
        CREATE TABLE IF NOT EXISTS replay_clips(
            id TEXT PRIMARY KEY, recording_id TEXT NOT NULL, candidate_id TEXT NOT NULL, asset_id TEXT NOT NULL,
            title TEXT NOT NULL,start_ms INTEGER NOT NULL,end_ms INTEGER NOT NULL,duration_ms INTEGER NOT NULL,
            events TEXT NOT NULL,created_at REAL NOT NULL
        );
    """)
    if "end_ms" not in {r[1] for r in store.db.execute("PRAGMA table_info(replay_events)")}:
        store.execute("ALTER TABLE replay_events ADD COLUMN end_ms INTEGER")


def events_for(store, recording_id):
    return store.all(
        "SELECT at_ms,end_ms,kind,text,speaker,emotion,source FROM replay_events WHERE recording_id=? ORDER BY at_ms,rowid",
        (recording_id,),
    )


def public_event(event):
    return ReplayEvent.model_validate({k: event[k] for k in ReplayEvent.model_fields if k in event})


def slice_plan(segments, start, end):
    """Resolve half-open source bounds. Never replace missing footage with invented frames."""
    parts = []
    cursor = start
    for segment in segments:
        if segment["end_ms"] <= cursor or segment["start_ms"] >= end:
            continue
        if segment["state"] != "ready" or not segment["asset_id"]:
            raise ValueError("选段包含缺失或未完成的音画")
        if segment["start_ms"] - cursor > (MAX_DRIFT_MS if parts else 0):
            raise ValueError("选段跨越断流，请调整入出点")
        left = max(cursor, segment["start_ms"])
        right = min(end, segment["end_ms"])
        parts.append((segment, left, right))
        cursor = right
        if cursor == end:
            break
    if cursor != end or not parts:
        raise ValueError("选段超出可用录播范围")
    return parts


def cut_events(parts, events):
    """Rebase events on actual retained intervals (including overlap trimming)."""
    output = []
    offset = 0
    # A line can straddle adjacent files. Stop it at a real edit, never carry
    # its subtitle across an omitted interval into another reaction.
    boundaries = [right for _, _, right in parts]
    for i in range(len(parts) - 2, -1, -1):
        if parts[i][2] == parts[i + 1][1]:
            boundaries[i] = boundaries[i + 1]
    for i, (segment, left, right) in enumerate(parts):
        for event in events:
            if left <= event["at_ms"] < right:
                output.append(
                    event
                    | {
                        "at_ms": offset + event["at_ms"] - left,
                        "end_ms": offset + min(boundaries[i], event["end_ms"]) - left
                        if event.get("end_ms")
                        else None,
                        "parent_at_ms": event["at_ms"],
                        "source_at_ms": event.get("source_at_ms", event["at_ms"]),
                        "segment_id": event.get("segment_id", segment["id"]),
                    }
                )
        offset += right - left
    return dump(output)


def ranges_for(store, key):
    return store.all("SELECT start_ms,end_ms FROM replay_ranges WHERE owner_id=? ORDER BY start_ms", (key,))


def set_ranges(db, key, ranges):
    db.execute("DELETE FROM replay_ranges WHERE owner_id=?", (key,))
    db.executemany("INSERT INTO replay_ranges VALUES(?,?,?)", [(key, r.start_ms, r.end_ms) for r in ranges])


def plan_ranges(segments, body):
    return [part for span in body.spans() for part in slice_plan(segments, span.start_ms, span.end_ms)]
