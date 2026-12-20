"""Offline real entry points for owned dynamic comments."""

import asyncio
import json
import time
from collections import defaultdict

import pytest

from tests.support.operations_helpers import browsing as browsing
from tuber_studio.core.store import dump
from tuber_studio.operations.inbox.activity_feed import messages_center_view
from tuber_studio.operations.inbox.comment_events import collect_own_dynamics, event
from tuber_studio.operations.kernel.models import ResponseDecision

TEXT = "这条动态记录了三粒种子的发芽日期"
TARGET = {"resource_type": "dynamic", "type": 11, "oid": "42", "dynamic_id": "87", "root": "501", "parent": "501"}
SOURCE = {"comment_id": "501", "author_uid": "300", "text": "第三粒是哪天发芽的？", "display_name": "邻居"}
THREAD = {
    "account_id": "100", "resource_type": "dynamic", "resource_author_uid": "100", "public_text": TEXT,
    "target": TARGET, "source": SOURCE, "dynamic_source": None,
    "items": [{"comment_id": "501", "thread_id": "501", "parent_comment_id": None,
               "platform_user_id": "300", "display_name": "邻居", "content": SOURCE["text"], "mentions": []}],
}


def round_for(browsing, preview=True):
    config = browsing.policy() | {"reply_enabled": True, "reply_auto_publish": False, "dynamic_like_enabled": False}
    return browsing.repo.create_round("100", browsing.runtime.character, config, 0, preview)[0]


@pytest.mark.parametrize("native", [True, False])
async def test_public_text_reaches_actual_model_input_without_like_metadata(browsing, monkeypatch, native):
    monkeypatch.setattr(browsing.decisions, "_use_native_multiturn", lambda: native)
    await browsing.preflight()
    model = browsing.runtime.operation_llm
    row = round_for(browsing)
    await browsing.decisions._response(row, None, dict(THREAD), {"public:501"}, "reply_public", defaultdict(int))
    message = json.dumps(model.calls[-1][1], ensure_ascii=False)
    assert TEXT in message and SOURCE["text"] in message
    assert not browsing.adapter.sent


@pytest.mark.parametrize("order", [("reply", "own_comment"), ("own_comment", "reply"), None])
async def test_same_comment_decided_once_even_when_no_draft(browsing, monkeypatch, order):
    row = round_for(browsing, preview=False)
    calls = []

    async def decide(*args):
        calls.append(1)
        await asyncio.sleep(0)
        return ResponseDecision(action="skip", reason="no_interest", explanation="没有新增信息")

    async def read_thread(*args):
        return dict(THREAD)

    monkeypatch.setattr(browsing.decisions, "_response", decide)
    monkeypatch.setattr(browsing, "_check_round", lambda *_: None)
    monkeypatch.setattr(browsing.adapter, "read_public_thread", read_thread)

    async def ingest(kind):
        payload = TARGET | {"kind": kind, "comment_id": "501", "sender_uid": "300", "account_id": "100"}
        browsing.store.execute(
            "INSERT INTO browsing_events VALUES(?,'100',?,'501',?,'received',?,NULL,?)",
            (kind, kind, time.time(), dump(payload), time.time()),
        )
        item = browsing.store.one("SELECT * FROM browsing_events WHERE id=?", (kind,))
        await event(browsing, item, row, {"failures": 0})

    if order:
        for kind in order:
            await ingest(kind)
    else:
        await asyncio.gather(ingest("reply"), ingest("own_comment"))
    assert calls == [1]
    assert [item["status"] for item in browsing.store.all("SELECT status FROM browsing_events")] == ["skipped"] * 2
    assert not browsing.adapter.sent


def test_inbox_and_center_scope_before_pagination_and_no_account(browsing):
    def insert(identity, account, ts, payload, key="501"):
        browsing.store.execute("INSERT INTO browsing_events VALUES(?,?,'own_comment',?,?,'received',?,NULL,?)",
                               (identity, account, key, ts, dump(TARGET | payload), ts))

    insert("mine", "100", 1, {"source_text": TEXT})
    insert("other-role", "100", 2, {"character_id": "other"})
    insert("old-role", "100", 3, {}, dump(["bilibili", "dynamic:42", "501", "other"]))
    for i in range(110):
        insert(f"other-{i}", "200", 10 + i, {})
    browsing.account = "100"
    assert [r["id"] for r in browsing.inbox()["items"]] == ["mine"]
    assert [r["summary"] for r in messages_center_view(browsing, kind="reply")["items"]] == [TEXT]
    browsing.account = "200"
    assert len(browsing.inbox()["items"]) == 100
    assert messages_center_view(browsing)["total"] == 110
    browsing.account = ""
    assert not browsing.inbox()["items"] and not messages_center_view(browsing)["items"]


async def test_older_dynamic_and_non_preview_floor_page_survive_restart_and_read_failure(browsing, monkeypatch):
    await browsing.preflight()
    row = round_for(browsing)
    timestamp = int(time.time())
    seen = []
    fail = True

    async def account_page(account, *, offset):
        assert account == "100"
        ids = (1, 2, 3) if not offset else (4,)
        return {"items": [dict(dynamic_id=str(i), oid=str(i + 10), type=11, resource_type="dynamic") for i in ids],
                "next_offset": "" if offset else "older"}

    async def comment_page(target, *, page, root):
        nonlocal fail
        if target["dynamic_id"] != "4":
            return {"items": [], "next_page": None}
        seen.append((page, root))
        if page == 1:
            return {"items": [], "next_page": 2}
        if root == "" and fail:
            fail = False
            raise TimeoutError("offline")
        item = dict(THREAD["items"][0], created_at=timestamp - 500, reply_count=99)
        if root:
            item.update(comment_id="502", parent_comment_id=root, created_at=timestamp)
        return {"items": [item], "next_page": None}

    monkeypatch.setattr(browsing.adapter, "own_dynamics_page", account_page, raising=False)
    monkeypatch.setattr(browsing.adapter, "own_dynamics", account_page, raising=False)
    monkeypatch.setattr(browsing.adapter, "dynamic_comments_page", comment_page, raising=False)
    metrics = {"failures": 0}
    for _ in range(4):
        await collect_own_dynamics(browsing, row, metrics)
        if metrics["failures"]:
            break
    assert seen == [(1, ""), (2, "")] and metrics["failures"] == 1
    browsing.started_at = timestamp + 90
    browsing.repo.recover()
    for _ in range(10):
        await collect_own_dynamics(browsing, row, metrics)
    assert seen[2] == (2, "")
    assert [page for page, root in seen if root == "501"][:2] == [1, 2]
    item, = browsing.inbox()["items"]
    assert item["payload"]["dynamic_id"] == "4" and item["payload"]["comment_id"] == "502"
    assert item["payload"]["root"] == "501"
    assert not browsing.adapter.sent
