import gzip
import sqlite3
from datetime import UTC, datetime

import pytest
from snapshot_delivery import inspect_delivery

SINCE = datetime.fromtimestamp(100, UTC)
UNTIL = datetime.fromtimestamp(110, UTC)


def snapshot(folder, *, duplicate=False):
    db = sqlite3.connect(":memory:")
    try:
        db.executescript("""
            CREATE TABLE dm_drafts(id, account_id, character_id, status, text, receipt, created_at);
            INSERT INTO dm_drafts VALUES(1,'sensitive','sensitive','published','sensitive','sensitive',100);
            INSERT INTO dm_drafts VALUES(2,'other','other','sensitive','sensitive',NULL,110);
            CREATE TABLE dm_attempts(draft_id);
            CREATE TABLE metadata(payload TEXT);
            CREATE INDEX metadata_kind ON metadata(json_extract(payload,'$.kind'));
            INSERT INTO dm_attempts VALUES(1),(2);
            CREATE TABLE delivery_faults(account_id,character_id,channel,source_id);
            INSERT INTO delivery_faults VALUES('other','sensitive','messages','1'),
                  ('sensitive','other','messages','1'),('sensitive','sensitive','comments','1');
        """)
        if duplicate:
            db.execute("UPDATE dm_drafts SET created_at=100")
        path = folder / "fixture.sqlite3.gz"
        path.write_bytes(gzip.compress(db.serialize()))
        return path
    finally:
        db.close()


def test_fixed_scoped_facts_no_text_and_no_false_zero_for_old_schema(tmp_path):
    path = snapshot(tmp_path)
    assert inspect_delivery(path, SINCE, UNTIL) == {
        "match": "unique", "body_present": True, "receipt_present": True, "attempts": 1,
        "status": "published", "queue_rows": None, "fault_records": 0, "reassessments": None,
    }
    assert inspect_delivery(snapshot(tmp_path, duplicate=True), SINCE, UNTIL) == {"match": "ambiguous"}
    assert inspect_delivery(path, UNTIL, UNTIL.replace(year=2000)) == {"match": "absent"}


def test_no_live_or_ambiguous_source(tmp_path, monkeypatch):
    path = snapshot(tmp_path)
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("must not open input"))
    with pytest.raises(ValueError):
        inspect_delivery(path, SINCE.replace(tzinfo=None), UNTIL)
    path.write_bytes(gzip.decompress(path.read_bytes()))
    with pytest.raises(gzip.BadGzipFile):
        inspect_delivery(path, SINCE, UNTIL)
    with pytest.raises(ValueError):
        inspect_delivery(path.rename(tmp_path / "runtime.sqlite3"), SINCE, UNTIL)
