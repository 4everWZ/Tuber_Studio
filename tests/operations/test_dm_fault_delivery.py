"""Exercise the actual pre-submit reads and persistent sender without platform traffic."""
import asyncio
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
        type(queue).start(queue)
        await asyncio.wait_for(settled.wait(), 3)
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
