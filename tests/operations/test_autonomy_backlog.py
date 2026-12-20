import asyncio
import json
import time

import httpx

from tests.support.operations_helpers import (
    BV,
    comment,
    enable_comment_choices,
    finished,
    incoming,
    wait_for_sends,
)
from tests.support.operations_helpers import browsing as browsing
from tuber_studio.core.errors import PublishUncertain
from tuber_studio.infra.platforms.bilibili.browsing import BrowsingAdapter
from tuber_studio.operations.channels.comments.workbench import (
    prepare_queue_selection,
    review_queue_selection,
)
from tuber_studio.operations.discovery.comments import admit_comment_page, resume_comment_page
from tuber_studio.operations.kernel.models import ResponseDecision
from tuber_studio.operations.kernel.telemetry import inventory


async def approved_replies(browsing, count, monkeypatch):
    await browsing.configure({"max_per_hour": 3, "max_per_day": 0, "max_replies_per_video": 0,
                              "recipient_cooldown_seconds": 0, "reply_enabled": True})
    await browsing.messages.configure({"enabled": True, "auto_poll": True})
    await browsing.set_enabled(True)
    browsing.bilibili_account.credentials = {"sessdata": "fixture", "csrf": "fixture"}
    monkeypatch.setattr(browsing.bilibili_account, "display_account_id", lambda: "100")

    async def thread(target):
        parent = target["parent"]
        return {"target": target, "source": {"comment_id": parent, "author_uid": "300", "text": f"原评 {parent}"},
                "items": []}

    monkeypatch.setattr(browsing.adapter, "read_video_thread", thread, raising=False)
    row = await finished(browsing, automatic=True, interaction_only=True)
    drafts = []
    for parent in map(str, range(601, 601 + count)):
        item = browsing.publication._intent(
            row, "reply_public", {"type": 1, "oid": "42", "bvid": BV, "root": parent, "parent": parent,
                                  "recipient": "300", "source_text": f"原评 {parent}"},
            ResponseDecision(action="reply_public", reason="specific_detail", text=f"小鱼读完第 {parent} 楼啦。"), [], [],
        )
        saved = browsing.review(item["id"], "approve")
        drafts.append({"channel": "browsing", "id": item["id"], "updated_at": saved["updated_at"], "expected_image": None})
    return drafts


async def test_approved_batch_uses_existing_ledger_and_resumes_fifo(browsing, monkeypatch):
    drafts = await approved_replies(browsing, 10, monkeypatch)
    selection = prepare_queue_selection(browsing.store, {"items": drafts})
    preview = await review_queue_selection(browsing, selection, "preview")
    assert [item["status"] for item in preview["items"]] == ["ready"] * 10
    assert not browsing.adapter.sent
    queued = await review_queue_selection(browsing, selection, "queue")
    assert [item["status"] for item in queued["items"]] == ["send_queued"] * 10
    await wait_for_sends(browsing)
    assert [target["parent"] for target, _ in browsing.adapter.sent] == ["601", "602", "603"]
    assert browsing.store.one("SELECT COUNT(*) n FROM operation_send_queue WHERE wake_at>?", (time.time(),))["n"] == 7
    assert (await browsing.run(automatic=True, video_only=True))["status"] == "deferred"
    message = incoming(browsing.messages, account_id="100")
    browsing.messages._queue_newest_messages("100")
    assert browsing.store.one("SELECT source_id FROM dm_drafts") == {"source_id": message}

    await browsing.stop()
    await browsing.set_enabled(True)
    browsing.store.execute("UPDATE account_writes SET started_at=started_at-3601")
    browsing.store.execute("UPDATE operation_send_queue SET wake_at=0")
    assert browsing.backlog_status()["catching_up"]
    browsing.sends.changed.set()
    await wait_for_sends(browsing)
    assert [target["parent"] for target, _ in browsing.adapter.sent] == [str(parent) for parent in range(601, 607)]
    for last in (610, 611):
        browsing.store.execute("UPDATE account_writes SET started_at=started_at-3601")
        browsing.store.execute("UPDATE operation_send_queue SET wake_at=0")
        browsing.sends.changed.set()
        await wait_for_sends(browsing)
        assert [target["parent"] for target, _ in browsing.adapter.sent] == [str(parent) for parent in range(601, last)]
    assert not browsing.store.one("SELECT 1 FROM operation_send_queue")


async def test_changed_draft_isolated_and_unknown_result_reconciles_without_resubmit(browsing, monkeypatch):
    drafts = await approved_replies(browsing, 2, monkeypatch)
    browsing.review(drafts[0]["id"], "edit", "这条改过了，等确认。")
    submissions, visible = [], asyncio.Event()

    async def submit(target, text, *, before_send):
        before_send()
        submissions.append((target["parent"], text))
        raise PublishUncertain("平台处理了，连接中断")

    async def reconcile(target, **options):
        return {"status": "visible", "receipt": {"rpid": "900", "code": 0}} if visible.is_set() else {"status": "not_found"}

    monkeypatch.setattr(browsing.adapter, "publish_resource_reply", submit)
    monkeypatch.setattr(browsing.adapter, "reconcile_publication", reconcile, raising=False)
    queued = await review_queue_selection(browsing, prepare_queue_selection(browsing.store, {"items": drafts}), "queue")
    assert [item["status"] for item in queued["items"]] == ["failed", "send_queued"]
    await wait_for_sends(browsing)
    assert browsing.store.one("SELECT status FROM browsing_intents WHERE id=?", (drafts[1]["id"],))["status"] == "publish_uncertain"
    visible.set()
    browsing.store.execute("UPDATE operation_send_queue SET wake_at=0")
    browsing.sends.changed.set()
    await wait_for_sends(browsing)
    assert submissions == [("602", "小鱼读完第 602 楼啦。")]
    assert browsing.store.one("SELECT status FROM browsing_intents WHERE id=?", (drafts[1]["id"],))["status"] == "published"


async def test_page_handoff_leaves_waiting_floors_and_resumes_same_read(browsing, monkeypatch):
    await enable_comment_choices(browsing, monkeypatch)
    browsing.store.set("operation_background_heads_per_minute", 0.4)
    row = await finished(browsing, automatic=True, interaction_only=True)
    rows = [comment(str(identity), str(identity)) for identity in range(601, 605)]
    with browsing.store.db:
        assert not admit_comment_page(browsing, row, None, {"bvid": BV, "aid": "42"}, rows)
    browsing.store.execute("UPDATE browsing_events SET error=?", (json.dumps({"next_at": time.time() + 600}),))
    status = browsing.backlog_status()
    assert status["total_heads"] == 2 and status["ready_heads"] == 0 and status["discovery_paused"]
    assert not resume_comment_page(browsing, row)
    browsing.store.execute("UPDATE browsing_events SET status='drafted'")
    assert resume_comment_page(browsing, row)
    assert browsing.store.one("SELECT COUNT(*) n FROM browsing_events")["n"] == 4
    assert not browsing.store.one("SELECT 1 FROM browsing_comment_page_handoffs")


async def test_dynamic_like_requires_readback_and_does_not_consume_comment_hour(browsing, monkeypatch):
    await approved_replies(browsing, 0, monkeypatch)
    await browsing.configure({"max_per_hour": 1, "dynamic_like_enabled": True, "dynamic_like_auto_publish": True})
    assert browsing.operations.accepting_work
    row = await finished(browsing, automatic=True, interaction_only=True)
    sent = []
    liked = False
    original = "这条已读取动态里的新发现。"

    async def receive(request):
        nonlocal liked
        assert request.method == "POST" and request.url.path == "/x/dynamic/feed/dyn/thumb"
        assert request.url.params["csrf"] == "fixture-token"
        assert json.loads(request.content) == {"dyn_id_str": "81000", "up": 1}
        sent.append(request.url.path)
        liked = True
        return httpx.Response(200, json={"code": 0})

    async def read(identifier):
        return {"dynamic_id": identifier, "author_uid": "300", "text": original, "liked": liked}

    adapter = BrowsingAdapter({"sessdata": "fixture", "csrf": "fixture-token"})
    await adapter.client.aclose()
    adapter.client = httpx.AsyncClient(base_url="https://api.bilibili.com", transport=httpx.MockTransport(receive))
    try:
        monkeypatch.setattr(browsing.adapter, "like_dynamic", adapter.like_dynamic, raising=False)
        monkeypatch.setattr(browsing.adapter, "read_dynamic_like", read, raising=False)
        candidate = browsing.publication._intent(row, "dynamic_like", {"type": 17, "dynamic_id": "81000", "oid": "81000",
            "resource_type": "dynamic", "root": "0", "parent": "0", "source_text": original, "recipient": "300"},
            ResponseDecision(action="like_dynamic", reason="light_interaction", evidence_ids=["dynamic:81000"],
                             interaction={"appreciation": "这篇动态内容值得认可", "appreciation_quote": original}), [], ["dynamic:81000"])
        browsing.queue_publication(candidate["id"])
        await wait_for_sends(browsing)
        assert sent == ["/x/dynamic/feed/dyn/thumb"] and liked
        assert browsing.store.one("SELECT channel,resolved_status FROM operation_write_attempts") == {
            "channel": "dynamic_likes", "resolved_status": "published",
        }
        assert browsing.comment_window_due() is None
    finally:
        await adapter.close()


def test_inventory_uses_interaction_age_and_preserves_source(browsing):
    now = time.time()
    data = json.dumps({"character_id": "whale", "bvid": BV, "root": "601"})
    for identity, ago, payload in (("recent", 2, data), ("merged", 3, data),
                                   ("parked", 4 * 86400, data.replace("601", "602")),
                                   ("archive", 8 * 86400, data.replace("601", "603"))):
        browsing.store.execute("INSERT INTO browsing_events VALUES(?,'100','comment_visit',?,?, 'received',?,NULL,?)",
                               (identity, identity, now - ago, payload, now))
    previews = inventory(browsing.store.db, now=now)["visits"]
    assert previews == {"retain": 1, "revisit_merged": 1, "revisit_parked": 1, "archived": 1}
    assert browsing.store.one("SELECT COUNT(*) n FROM browsing_events WHERE status='received'")["n"] == 4
    assert inventory(browsing.store.db, now=now, apply=True)["visits"] == previews
    assert inventory(browsing.store.db, now=now, apply=True)["visits"] == {"retain": 1}
    assert browsing.store.one("SELECT payload FROM browsing_events WHERE id='merged'")["payload"] == data


async def test_backlog_ignores_stale_7d_visits_and_unblocks_when_zero_ready_below_high(browsing, monkeypatch):
    await enable_comment_choices(browsing, monkeypatch)
    now = time.time()
    # 6 deferred heads older than 7 days must not trigger discovery_paused.
    for index in range(6):
        identity = f"stale-{index}"
        data = {"resource_type": "video", "oid": "42", "root": identity, "comment_id": identity, "character_id": "whale"}
        browsing.store.execute(
            "INSERT INTO browsing_events VALUES(?, '100','comment_visit',?,?,'received',?,NULL,?)",
            (identity, identity, now - 8 * 86400, json.dumps(data), now - 8 * 86400),
        )
    status = browsing.backlog_status()
    assert status["total_heads"] == 0 and not status["discovery_paused"]

    # Even with recent deferred heads (ready_heads == 0, total < high=15) and stale persisted paused=True,
    # backlog_status recovers instead of deadlocking Discovery.
    for index in range(6):
        identity = f"deferred-{index}"
        data = {"resource_type": "video", "oid": "42", "root": identity, "comment_id": identity, "character_id": "whale"}
        browsing.store.execute(
            "INSERT INTO browsing_events VALUES(?, '100','comment_visit',?,?,'reply_deferred',?,?,?)",
            (identity, identity, now - 60, json.dumps(data), json.dumps({"next_at": now + 600}), now - 60),
        )
    account, character, version = browsing.operation_scope()
    browsing.store.set(f"operation_discovery_paused:{account}:{character}:{version}:", True)
    recovered = browsing.backlog_status()
    assert recovered["total_heads"] == 6 and recovered["ready_heads"] == 0
    assert not recovered["discovery_paused"]


async def test_backlog_counts_only_claimable_revisits_behind_delayed_and_inbox_heads(browsing, monkeypatch):
    await enable_comment_choices(browsing, monkeypatch)
    row = await finished(browsing, automatic=True, interaction_only=True)
    row["config"]["batch_id"] = "batch"
    now = time.time()

    def add(identity, root, comment_id, age, *, kind="comment_visit", delayed=False):
        payload = {"resource_type": "video", "oid": "42", "root": root,
                   "comment_id": comment_id, "character_id": row["character_id"]}
        browsing.store.execute(
            "INSERT INTO browsing_events VALUES(?,?,?,?,?,'received',?,?,?)",
            (identity, row["account_id"], kind, identity, now - age, json.dumps(payload),
             json.dumps({"next_at": now + 120}) if delayed else None, now - age),
        )

    # A top-level comment and its nested reply share a floor even when root is zero.
    add("first", 0, 601, 900, delayed=True)
    add("later", "601", "602", 800)
    add("waiting", "603", "603", 700)
    add("direct", "603", "604", 30, kind="reply")
    browsing.store.execute("INSERT INTO browsing_batch_comment_events VALUES('batch','first')")
    claimed = []

    async def settle(event, *_):
        claimed.append(event["id"])
        browsing.store.execute("UPDATE browsing_events SET status='skipped' WHERE id=?", (event["id"],))

    monkeypatch.setattr(browsing, "_event", settle)
    status = browsing.backlog_status()
    assert status["total_heads"] == status["waiting_comments"] == 2
    assert status["ready_heads"] == status["oldest_ready_seconds"] == 0
    assert status["oldest_seconds"] >= 900 and not status["discovery_paused"]
    assert await browsing._process_events(row, {}, revisit_only=True) == 0
    assert browsing.repo.batches.pending_comment_events(row) == 0

    add("new", "605", "605", 10)
    fresh = browsing.backlog_status()
    assert fresh["ready_heads"] == 1 and 10 <= fresh["oldest_ready_seconds"] < 120
    assert not fresh["discovery_paused"]
    assert await browsing._process_events(row, {}, revisit_only=True) == 1
    assert await browsing._process_events(row, {}, inbox_only=True) == 1
    assert claimed == ["new", "direct"]
    unblocked = browsing.backlog_status()
    assert unblocked["ready_heads"] == 1 and unblocked["oldest_ready_seconds"] >= 700
    assert unblocked["discovery_paused"]

    browsing.store.execute("UPDATE browsing_events SET error=NULL WHERE id='first'")
    assert browsing.backlog_status()["ready_heads"] == 2
    assert browsing.repo.batches.pending_comment_events(row) == 1
    assert await browsing._process_events(row, {}, batch_only=True) == 1
    assert claimed[-1] == "first"
    assert not browsing.adapter.sent
