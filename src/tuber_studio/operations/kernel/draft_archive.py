"""Lossless storage of retired autonomous draft bodies, with checked expiry."""

import json
import secrets
from itertools import islice

from ...core.history_storage import pack, unpack
from ...core.plugins import PluginMeta
from .draft_governance import (
    BODY,
    TABLES,
    _fingerprint,
    _row,
    has_table,
    inventory_existing,
    safe_retired,
    setup,
)


class DraftArchive:
    meta = PluginMeta(domain="history_storage", id="retired_drafts", name="淘汰的自主草稿",
                      capabilities=["archive", "restore", "prune"],
                      description="已确认合并的自主稿立即压缩，默认淘汰满七日后可清理正文。保留来源与替代稿链接。")
    archive_description = "无损压缩已确认淘汰的自主草稿，仍可恢复正文。"
    prune_description = "永久清理已达到保留期限的压缩正文及冗余稿件载荷。保留来源、处理原因和替代稿链接。"
    batch_size = 64
    supports_automatic_prune = True

    def setup(self, db):
        setup(db)
        inventory_existing(db)
        db.execute("CREATE TABLE IF NOT EXISTS operation_draft_archives("
                   "seq INTEGER PRIMARY KEY REFERENCES operation_draft_dispositions(seq) ON DELETE CASCADE,"
                   "original_bytes INTEGER NOT NULL, body BLOB NOT NULL, token TEXT NOT NULL)")
        # Existing explicit deletion/reset operations still own the lifetime of
        # the source draft. Remove packed text and its fingerprint with that row.
        for channel, table in TABLES.items():
            if has_table(db, table):
                db.execute(f"""CREATE TRIGGER IF NOT EXISTS operation_draft_remove_{table} AFTER DELETE ON {table}
                    BEGIN
                    DELETE FROM operation_draft_archives WHERE seq IN (SELECT seq FROM operation_draft_dispositions
                        WHERE channel='{channel}' AND draft_id=CAST(OLD.id AS TEXT));
                    DELETE FROM operation_draft_dispositions WHERE channel='{channel}' AND draft_id=CAST(OLD.id AS TEXT);
                    END""")

    def _candidates(self, db, action, cutoff):
        storage = "hot" if action == "archive" else "packed"
        for record in db.execute("SELECT * FROM operation_draft_dispositions WHERE storage=? AND protected=0 "
                                 "AND retired_at IS NOT NULL AND (?<>'prune' OR retired_at<=?) ORDER BY seq",
                                 (storage, action, cutoff)):
            row = _row(db, record["channel"], record["draft_id"])
            if safe_retired(db, record, row):
                yield record, row

    def stats(self, db, cutoff):
        eligible = sum(1 for _ in self._candidates(db, "archive", cutoff))
        archived, original, stored = db.execute("SELECT COUNT(*),COALESCE(SUM(original_bytes),0),"
                                               "COALESCE(SUM(length(body)),0) FROM operation_draft_archives").fetchone()
        return dict(eligible=eligible, archived=archived, original_bytes=original, stored_bytes=stored,
                    prunable=sum(1 for _ in self._candidates(db, "prune", cutoff)))

    def prune_marker(self, db, cutoff):
        return tuple((r["seq"], r["retired_at"], r["fingerprint"], db.execute(
            "SELECT token FROM operation_draft_archives WHERE seq=?", (r["seq"],)).fetchone()[0])
            for r, _ in self._candidates(db, "prune", cutoff))

    def _archive(self, db, record, row):
        channel = record["channel"]
        table, body_field = TABLES[channel], BODY[channel]
        if _fingerprint(row[body_field]) != record["fingerprint"]:
            raise ValueError("淘汰草稿正文已变化，保留原稿")
        fields = {body_field: row[body_field]}
        if channel in {"comments", "messages"}:
            fields["answer_check"] = row["answer_check"]
        if channel == "comments":
            fields["input_summary"] = row["input_summary"]
        decision = None
        if channel == "dynamics" and has_table(db, "dynamic_decisions"):
            decision = db.execute("SELECT id,content FROM dynamic_decisions WHERE id=? AND post_id=? AND content=?",
                                  (row["decision_id"], row["id"], row[body_field])).fetchone()
        raw = json.dumps({"fields": fields, "decision": dict(decision) if decision else None},
                         ensure_ascii=False, separators=(",", ":")).encode()
        db.execute("INSERT INTO operation_draft_archives VALUES(?,?,?,?)", (record["seq"], len(raw), pack(raw), secrets.token_hex(16)))
        self._update_fields(db, table, row["id"], {name: "" if name == body_field else None for name in fields})
        if decision:
            db.execute("UPDATE dynamic_decisions SET content='' WHERE id=?", (decision["id"],))

    @staticmethod
    def _update_fields(db, table, identity, fields):
        sql = ",".join(f"{key}=?" for key in fields)
        db.execute(f"UPDATE {table} SET {sql} WHERE id=?", (*fields.values(), identity))

    def _unpack(self, db, record, row):
        saved = db.execute("SELECT body,original_bytes FROM operation_draft_archives WHERE seq=?", (record["seq"],)).fetchone()
        if saved is None:
            raise ValueError("草稿归档缺失")
        raw = unpack(saved["body"])
        if len(raw) != saved["original_bytes"]:
            raise ValueError("草稿归档长度错误")
        payload = json.loads(raw)
        fields, decision = payload["fields"], payload["decision"]
        field = BODY[record["channel"]]
        permitted = {field}
        if record["channel"] in {"comments", "messages"}:
            permitted.add("answer_check")
        if record["channel"] == "comments":
            permitted.add("input_summary")
        if set(fields) != permitted or _fingerprint(fields[field]) != record["fingerprint"]:
            raise ValueError("草稿归档内容已经变化")
        if any(row[name] != ("" if name == field else None) for name in fields):
            raise ValueError("草稿正文已变化，保留归档")
        if decision:
            if record["channel"] != "dynamics" or decision["id"] != row["decision_id"] or decision["content"] != fields[field]:
                raise ValueError("草稿评估关联已变化")
            if not db.execute("SELECT 1 FROM dynamic_decisions WHERE id=? AND post_id=? AND content=''",
                              (decision["id"], row["id"])).fetchone():
                raise ValueError("草稿评估已变化，保留归档")
        return fields, decision

    def process(self, db, action, cutoff, limit):
        if not db.in_transaction or action not in {"archive", "restore", "prune"} or limit <= 0:
            raise ValueError("需要有效的历史维护事务")
        count = 0
        for record, row in list(islice(self._candidates(db, action, cutoff), limit)):
            if action == "archive":
                self._archive(db, record, row)
            else:
                fields, decision = self._unpack(db, record, row)
                if action == "restore":
                    self._update_fields(db, TABLES[record["channel"]], row["id"], fields)
                    if decision:
                        db.execute("UPDATE dynamic_decisions SET content=? WHERE id=?", (decision["content"], decision["id"]))
                db.execute("DELETE FROM operation_draft_archives WHERE seq=?", (record["seq"],))
            storage = {"archive": "packed", "restore": "hot", "prune": "pruned"}[action]
            db.execute("UPDATE operation_draft_dispositions SET storage=? WHERE seq=?", (storage, record["seq"]))
            count += 1
            if count >= limit:
                break
        return count
