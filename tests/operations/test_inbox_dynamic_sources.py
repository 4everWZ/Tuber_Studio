"""Offline real entry points for owned dynamic comments."""

import asyncio
import json
import time
from collections import defaultdict

import pytest

from tests.support.operations_helpers import browsing as browsing
from tuber_studio.core.store import dump
from tuber_studio.operations.inbox.comment_events import event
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
