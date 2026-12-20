"""Exercise the actual pre-submit reads and persistent sender without platform traffic."""
import asyncio
import json
import time

import httpx
import pytest

from tests.support.operations_helpers import browsing as browsing
from tests.support.operations_helpers import dm_finished, incoming
from tuber_studio.infra.platforms.bilibili.messages import BilibiliMessagesAdapter


@pytest.mark.parametrize("status", [503, 403, 200])
async def test_dm_read_failure_is_not_a_silent_review(browsing, monkeypatch, status):
    await browsing.set_enabled(True)
    svc, queue, db = browsing.messages, browsing.sends, browsing.store
    await svc.configure({"enabled": True, "auto_send": True})
    await svc.open()
    await queue.close()
    monkeypatch.setattr(queue, "start", lambda: None)
    source = incoming(svc, account_id="100", platform_user_id="300", text="这件事你还记得吗？")
    identity = svc.enqueue("message", source, automatic=True)
    draft = await dm_finished(svc, identity)
    assert draft["status"] == "pending_review"
    posts = []
    failure = status

    async def transport(request):
        path = request.url.path
        if path.endswith("/nav"):
            data = {"mid": 100, "wbi_img": {"img_url": "a" * 32 + ".png", "sub_url": "b" * 32 + ".png"}}
        elif path.endswith("/fetch_session_msgs"):
            if failure != 200:
                return httpx.Response(failure, text="never include private payload")
            data = {"messages": []}
        else:
            assert path.endswith("/send_msg") and request.method == "POST"
            posts.append(path)
            data = {"msg_key": "456"}
        return httpx.Response(200, json={"code": 0, "data": data})

    credentials = svc.account.credentials = {"sessdata": "test", "csrf": "test"}
    svc.credential_signature = (credentials["sessdata"], credentials["csrf"])
    adapter = BilibiliMessagesAdapter(credentials)
    await adapter.client.aclose()
    adapter.client = httpx.AsyncClient(base_url="https://api.bilibili.com", transport=httpx.MockTransport(transport))
    svc.adapter, svc.injected = adapter, False
    settled = asyncio.Event()
    queue.settled = settled.set

    def pending():
        return db.one("SELECT * FROM operation_send_items WHERE channel='messages' AND source_id=?", (str(identity),))

    try:
        assert pending(), svc._draft_view(draft)
        type(queue).start(queue)
        signal = asyncio.create_task(settled.wait())
        done, _ = await asyncio.wait([signal, queue.worker], timeout=3, return_when=asyncio.FIRST_COMPLETED)
        if queue.worker in done:
            await queue.worker
        assert signal in done, pending()
        if status != 200:
            assert not posts
            item = pending()
            assert item and item["error"]
            assert item["blocked"] == ("wait" if status == 503 else "review")
            assert not db.one("SELECT 1 FROM dm_attempts WHERE draft_id=?", (identity,))
            view = svc._draft_view(db.one("SELECT * FROM dm_drafts WHERE id=?", (identity,)))
            assert "private payload" not in str(view["delivery_fault"])
            assert view["delivery_fault"]["http_status"] == status
            if status == 403:
                return
            await queue.close()
            settled.clear()
            failure = 200
            original = time.time
            offset = item["wake_at"] - original() + 1
            monkeypatch.setattr(time, "time", lambda: original() + offset)
            type(queue).start(queue)
            await asyncio.wait_for(settled.wait(), 3)
        assert len(posts) == 1
        assert not pending()
        saved = db.one("SELECT * FROM dm_drafts WHERE id=?", (identity,))
        assert saved["status"] == "published" and saved["text"] == draft["text"]
        if status == 503:
            assert svc._draft_view(saved)["delivery_fault"]["state"] == "resolved"
    finally:
        await queue.close()
        await svc.close()


async def test_merged_sources_and_older_gap_are_tracked_independently(browsing, monkeypatch):
    await browsing.set_enabled(True)
    svc, db = browsing.messages, browsing.store
    await svc.configure({"enabled": True, "auto_send": False})
    monkeypatch.setattr(svc, "display_account_id", lambda: "100")
    monkeypatch.setattr(svc, "_processing_authorized", lambda: True)
    monkeypatch.setattr(svc, "_inbox_cutoff", lambda _: 0)
    gap, first, last = [incoming(svc, key=str(i), account_id="100") for i in range(3)]
    other = incoming(svc, uid="456", key="other", account_id="100")
    draft = svc.enqueue("message", last, schedule=False)
    db.execute("UPDATE dm_drafts SET status='closed',answer_check=? WHERE id=?",
               (json.dumps({"reply_incoming_ids": [first, last, other]}), draft))
    assert svc.enqueue("message", first, schedule=False) == draft
    assert not svc.conversation(inbox_id=other)["messages"][0]["draft_id"]
    messages = svc.conversation(inbox_id=first)["messages"]
    assert [m["draft_id"] for m in messages] == [None, draft, draft]
    assert not any(m["settlement"] for m in messages)
    original = svc.enqueue
    monkeypatch.setattr(svc, "enqueue", lambda *a, **kw: original(*a, **kw, schedule=False))
    svc._queue_newest_messages("100")
    row = db.one("SELECT * FROM dm_drafts WHERE source_id=? AND source_kind='message'", (gap,))
    source = db.one("SELECT * FROM dm_inbox WHERE id=?", (gap,))
    assert row and not svc._newer_incoming(row, source)
    late = incoming(svc, key="later", account_id="100")
    original("message", late, schedule=False)
    assert svc._newer_incoming(row, source)["id"] == late
    assert svc._merge_incoming(row["id"])
    assert db.one("SELECT status FROM dm_drafts WHERE id=?", (row["id"],))["status"] == "cancelled"


async def test_import_reconciliation_is_not_authority_to_reply_to_history(browsing, monkeypatch):
    await browsing.set_enabled(True)
    svc, db = browsing.messages, browsing.store
    await svc.configure({"enabled": True, "auto_poll": True, "auto_send": True})
    monkeypatch.setattr(svc, "display_account_id", lambda: "100")
    monkeypatch.setattr(svc, "_processing_authorized", lambda: True)
    now = time.time()
    cutoff = now - 80
    db.set(f"message_inbox_cutoff:100:{svc.runtime.character['id']}", cutoff)
    old, interleaved, queued, live = [
        incoming(svc, key=key, account_id="100", uid=uid, timestamp=now - age)
        for key, uid, age in (("imported", "1", 300), ("previous", "2", 90),
                              ("restarting", "3", 200), ("current", "2", 10))
    ]
    for message in (old, interleaved, queued):
        db.execute("INSERT INTO dm_recovered_incoming VALUES(?)", (message,))
    resumed = svc.enqueue("message", queued, automatic=True, continuous=True, schedule=False)
    svc._init_storage(db)
    held = db.one("SELECT * FROM dm_drafts WHERE id=?", (resumed,))
    assert held["status"] == "cancelled" and not held["resume_pending"] and not held["receipt"]
    assert not svc._reply_window(held, svc._source("message", queued, svc.runtime.character)).refs
    # Repeated scans may still claim a genuine message after the original cutoff.
    monkeypatch.setattr(svc, "_schedule", lambda *_: None)
    for _ in range(2):
        svc._queue_newest_messages("100")
    assert not db.one("SELECT id FROM dm_drafts WHERE source_id IN (?,?)", (old, interleaved))
    active = db.one("SELECT * FROM dm_drafts WHERE source_id=?", (live,))
    assert active["status"] == "queued"
    assert list(svc._reply_window(active, svc._source("message", live, svc.runtime.character)).refs.values()) == [live]
    assert not db.one("SELECT 1 FROM dm_attempts")
