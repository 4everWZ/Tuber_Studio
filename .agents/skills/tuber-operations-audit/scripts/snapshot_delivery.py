"""Inspect one DM handoff in a compressed deployment snapshot, without opening the live store."""

import argparse
import gzip
import json
import shutil
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path


def inspect_delivery(snapshot: Path, since: datetime, until: datetime):
    if since.utcoffset() is None or until.utcoffset() is None or until <= since:
        raise ValueError("An explicit timezone and non-empty window are required")
    if not snapshot.name.endswith(".sqlite3.gz") or snapshot.is_symlink() or not snapshot.is_file():
        raise ValueError("Expected a regular managed backup")
    with tempfile.TemporaryDirectory() as folder:
        restored = Path(folder) / "snapshot.sqlite3"
        with gzip.open(snapshot, "rb") as src, restored.open("xb") as dst:
            if src.peek(16)[:16] != b"SQLite format 3\x00":
                raise ValueError("Invalid database header")
            shutil.copyfileobj(src, dst)
        db = sqlite3.connect(restored.as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            db.execute("PRAGMA query_only=ON")
            # The deployment's SQLite 3.40 rejects even reading the existing
            # JSON expression indexes with trusted_schema disabled.
            if sqlite3.sqlite_version_info >= (3, 42, 0):
                db.execute("PRAGMA trusted_schema=OFF")
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("Invalid snapshot")
            return _facts(db, since.timestamp(), until.timestamp())
        finally:
            db.close()


def _facts(db, start, stop):
    db.row_factory = sqlite3.Row
    matches = db.execute(
        "SELECT id, account_id, character_id, status, length(text)>0 AS generated, "
        "length(receipt)>0 AS receipt_present FROM dm_drafts WHERE created_at>=? AND created_at<? LIMIT 2",
        (start, stop),
    ).fetchall()
    if len(matches) != 1:
        return {"match": "ambiguous" if matches else "absent"}
    row = matches[0]
    scope = (row["account_id"], row["character_id"], str(row["id"]))
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    facts = {"match": "unique", "body_present": bool(row["generated"]), "receipt_present": bool(row["receipt_present"])}
    statuses = {"pending_review", "published", "publish_uncertain", "queued", "waiting", "cancelled",
                "rejected", "failed", "generating", "publishing"}
    facts["status"] = row["status"] if row["status"] in statuses else "other"
    for key, table in (("attempts", "dm_attempts"), ("reassessments", "dm_reassessment_audit")):
        facts[key] = db.execute(
            f"SELECT count(*) FROM {table} WHERE draft_id=?", (row["id"],)
        ).fetchone()[0] if table in tables else None
    for key, table in (("queue_rows", "operation_send_queue"), ("fault_records", "delivery_faults")):
        facts[key] = db.execute(
            f"SELECT count(*) FROM {table} WHERE account_id=? AND character_id=? "
            "AND channel='messages' AND source_id=?", scope,
        ).fetchone()[0] if table in tables else None
    return facts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private-metrics", action="store_true", required=True)
    parser.add_argument("--since", type=datetime.fromisoformat, required=True)
    parser.add_argument("--until", type=datetime.fromisoformat, required=True)
    parser.add_argument("snapshot", type=Path)
    args = parser.parse_args()
    try:
        result = inspect_delivery(args.snapshot, args.since, args.until)
    except (ValueError, OSError, EOFError, sqlite3.Error) as error:
        parser.exit(1, f"Snapshot check unavailable ({type(error).__name__})\n")
    print(json.dumps(result))
    raise SystemExit(0 if result["match"] == "unique" else 1)
