"""Cross-entry retirement only changes unsubmitted autonomous drafts."""

import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from tuber_studio.app import create_app
from tuber_studio.core.history_storage import HistoryConfirmation, HistoryRequest
from tuber_studio.operations.kernel.control import OperationsControl, canonical_intent
from tuber_studio.operations.kernel.draft_archive import DraftArchive
from tuber_studio.operations.kernel.draft_governance import (
    dispositions,
    protect_draft,
    register_draft,
    retire_draft,
)
from tuber_studio.operations.kernel.public_expression import public_history, reserve_expression
from tuber_studio.persona.interaction import Interaction


def _insert_dynamic(db, character, body, *, account="acct", source="source-a", manual=0):
    return db.execute("""INSERT INTO dynamic_posts(character_id,character_version,account_id,content,source_ids,
        sources,status,created_at,updated_at,content_hash,manual) VALUES(?,1,?,?,?,'[]','pending_review',1,1,'fake',?)""",
        (character, account, body, f'["{source}"]', manual)).lastrowid


def test_exact_source_duplicate_retires_only_autonomous_and_restores(settings):
    app = create_app(settings)
    store = app.state.store
    db = store.db
    character = store.character()["id"]
    body = "长一点的测试草稿" * 40
    archive = DraftArchive()
    try:
        with db:
            first = _insert_dynamic(db, character, body)
            assert not register_draft(db, "dynamics", first, autonomous=True)
            second = _insert_dynamic(db, character, body)
            assert register_draft(db, "dynamics", second, autonomous=True)
            owner = _insert_dynamic(db, character, body, manual=1)
            assert not register_draft(db, "dynamics", owner, autonomous=False)
            other = _insert_dynamic(db, character, body, account="other")
            assert not register_draft(db, "dynamics", other, autonomous=True)
            independent = _insert_dynamic(db, character, body, source="source-b")
            assert not register_draft(db, "dynamics", independent, autonomous=True)
            assert not retire_draft(db, "dynamics", owner, reason="duplicate", replacement=("dynamics", first))
            assert not retire_draft(db, "dynamics", other, reason="duplicate", replacement=("dynamics", first))
            retired = db.execute("SELECT retired_at FROM operation_draft_dispositions WHERE draft_id=?", (second,)).fetchone()[0]
            assert not register_draft(db, "dynamics", second, autonomous=True)
            assert db.execute("SELECT retired_at FROM operation_draft_dispositions WHERE draft_id=?", (second,)).fetchone()[0] == retired
        assert store.one("SELECT status FROM dynamic_posts WHERE id=?", (second,))["status"] == "duplicate"
        assert archive.stats(db, retired)["eligible"] == 1
        with db:
            db.execute("BEGIN IMMEDIATE")
            assert archive.process(db, "archive", retired, 64) == 1
        assert store.one("SELECT content FROM dynamic_posts WHERE id=?", (second,))["content"] == ""
        assert archive.stats(db, retired - .001)["prunable"] == 0
        assert archive.stats(db, retired)["prunable"] == 1
        assert archive.stats(db, retired)["stored_bytes"] < archive.stats(db, retired)["original_bytes"]
        marker = archive.prune_marker(db, retired)
        with db:
            db.execute("BEGIN IMMEDIATE")
            assert archive.process(db, "restore", retired, 64) == 1
        assert store.one("SELECT content FROM dynamic_posts WHERE id=?", (second,))["content"] == body
        with db:
            db.execute("BEGIN IMMEDIATE")
            assert archive.process(db, "archive", retired, 64) == 1
        assert archive.prune_marker(db, retired) != marker
        with db:
            db.execute("UPDATE operation_draft_archives SET body=x'00'")
        with pytest.raises(ValueError), db:
            db.execute("BEGIN IMMEDIATE")
            archive.process(db, "prune", retired, 64)
        assert archive.stats(db, retired)["archived"] == 1
        assert store.one("SELECT content FROM dynamic_posts WHERE id=?", (owner,))["content"] == body
        first_page = dispositions(store, "acct", character, limit=2)
        next_page = dispositions(store, "acct", character, before=first_page.next_before, limit=2)
        assert len(first_page.items) == len(next_page.items) == 2
        assert not ({r.draft_id for r in first_page.items} & {r.draft_id for r in next_page.items})
        assert len(dispositions(store, "other", character).items) == 1
    finally:
        store.close()


def test_comment_and_browsing_share_source_but_private_drafts_do_not(settings):
    app = create_app(settings)
    store = app.state.store
    db = store.db
    character = store.character()["id"]
    try:
        with db:
            comment = db.execute("INSERT INTO comments(platform,video_id,comment_id,content) VALUES('bilibili','BV1','22','问题')").lastrowid
            draft = db.execute("INSERT INTO drafts(comment_id,text,status,character_id,character_version,account_id,updated_at) "
                               "VALUES(?,'完整回复','pending_review',?,1,'acct',1)", (comment, character)).lastrowid
            register_draft(db, "comments", draft, autonomous=True)
            db.execute("INSERT INTO browsing_intents(id,account_id,character_id,character_version,source_key,kind,status,text,target,"
                       "created_at,updated_at,auto_authorized) VALUES('browse','acct',?,1,?,'reply_public','pending_review','完整回复','{}',1,1,1)",
                       (character, canonical_intent("bilibili", "BV1", "22", character)))
            assert register_draft(db, "browsing", "browse", autonomous=True)
            assert db.execute("SELECT auto_authorized FROM browsing_intents WHERE id='browse'").fetchone()[0] == 0
            for recipient, source in (("a", 1), ("b", 2)):
                identity = db.execute("INSERT INTO dm_drafts(platform,platform_user_id,source_kind,source_id,character_id,character_version,"
                    "status,text,account_id,updated_at) VALUES('bilibili',?,'message',?,?,1,'pending_review','完整回复','acct',1)",
                    (recipient, source, character)).lastrowid
                assert not register_draft(db, "messages", identity, autonomous=True)
                assert not retire_draft(db, "messages", identity, reason="duplicate", replacement=("comments", draft))
        assert store.one("SELECT status FROM browsing_intents WHERE id='browse'")["status"] == "archived"
        assert {row["status"] for row in store.all("SELECT status FROM dm_drafts")} == {"pending_review"}
    finally:
        store.close()


async def test_expiry_requires_owner_enable_and_protected_queue_survives(settings):
    app = create_app(settings)
    store = app.state.store
    db = store.db
    history = app.state.runtime.history_storage
    character = store.character()["id"]
    try:
        with db:
            first = _insert_dynamic(db, character, "repeated")
            register_draft(db, "dynamics", first, autonomous=True)
            second = _insert_dynamic(db, character, "repeated")
            assert register_draft(db, "dynamics", second, autonomous=True)
            third = _insert_dynamic(db, character, "new text")
            register_draft(db, "dynamics", third, autonomous=True)
            protect_draft(db, "dynamics", third)
            db.execute("UPDATE operation_draft_dispositions SET retired_at=? WHERE draft_id=?", (time.time() - 8 * 86400, second))
            # A later queue entry makes an otherwise retired draft ineligible, even
            # if an administrator presses the maintenance button.
            db.execute("INSERT INTO operation_send_queue(channel,source_id,account_id,character_id,character_version,"
                       "epoch,direct,ready_at,wake_at) VALUES('dynamics',?,'acct',?,1,1,0,1,1)", (second, character))
        history.is_active = lambda: False
        await history.maintain()
        assert store.one("SELECT content FROM dynamic_posts WHERE id=?", (second,))["content"] == "repeated"
        store.execute("DELETE FROM operation_send_queue WHERE channel='dynamics' AND source_id=?", (second,))
        await history.maintain()
        assert store.one("SELECT storage FROM operation_draft_dispositions WHERE draft_id=?", (second,))["storage"] == "packed"
        await history.maintain()
        assert store.one("SELECT storage FROM operation_draft_dispositions WHERE draft_id=?", (second,))["storage"] == "packed"
        session = b"owner"
        request = HistoryRequest(domain="retired_drafts", action="enable_prune", retention_days=7)
        plan = await history.preview(request, session)
        assert "7 天" in plan.description
        await history.apply(HistoryConfirmation(token=plan.token, confirm=True), session)
        await history.maintain()
        assert store.one("SELECT storage FROM operation_draft_dispositions WHERE draft_id=?", (second,))["storage"] == "pruned"
        assert store.one("SELECT content FROM dynamic_posts WHERE id=?", (third,))["content"] == "new text"
        assert store.one("SELECT COUNT(*) AS n FROM operation_draft_archives")["n"] == 0
    finally:
        store.close()


def test_public_dynamic_and_comment_share_atomic_claim_but_new_question_can_continue(store):
    operations = OperationsControl(store)
    character = store.character()
    scope = {"account": "acct", "character": character["id"]}
    body = "重复的公开观点"
    def claim(intent, channel, resource, decision=""):
        return operations.reserve("acct", character, intent, channel, admission_hook=lambda token: reserve_expression(
            store, token, **scope, resource=resource, text=body, decision=decision))
    token = claim("comment", "comments", "BV1")
    with pytest.raises(ValueError, match="正在提交"):
        claim("dynamic", "dynamics", "dynamic")
    operations.finish(token, "published", receipt={"rpid": "123"})
    assert public_history(store, **scope, resource="dynamic", across_resources=True)[0]["body"] == body
    with pytest.raises(ValueError, match="其他公开场合"):
        claim("dynamic", "dynamics", "dynamic")
    answer = Interaction(store).decide(**scope, channel="comment", resource="BV2", thread="2", actor="99", event="q",
                                      text="请问这是什么意思？", reply=body, signals={"question": True})
    assert claim("new-question", "comments", "BV2", answer.id)


def test_two_connections_can_only_keep_one_exact_active_draft(settings):
    app = create_app(settings)
    store = app.state.store
    character = store.character()["id"]
    gate = Barrier(2)

    def insert(_):
        with closing(sqlite3.connect(settings.runtime / "studio.sqlite3", timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            gate.wait(timeout=5)
            db.execute("BEGIN IMMEDIATE")
            post = _insert_dynamic(db, character, "同一个确切的来源与正文")
            return register_draft(db, "dynamics", post, autonomous=True)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(insert, range(2)))
        assert results.count(True) == 1 and results.count(False) == 1
        assert {row["status"] for row in store.all("SELECT status FROM dynamic_posts")} == {"pending_review", "duplicate"}
    finally:
        store.close()
