import json
import time

import pytest

from tests.support.operations_helpers import browsing as browsing
from tuber_studio.infra.platforms.bilibili.browsing import PlatformReadError
from tuber_studio.operations.kernel.quotas import DailyReplyLimitReached


@pytest.mark.parametrize(
    "message,code",
    [
        ("本次互动的依据无法在原评或已读片段中核实，保留原稿与诊断", "unverified_evidence"),
        ("1 validation error for ResponseDecision\ntext\n  invalid [input_value='private-candidate']", "invalid_structure"),
    ],
)
async def test_invalid_notification_exposes_only_a_safe_generation_diagnostic(browsing, monkeypatch, message, code):
    from tuber_studio.operations.inbox.activity_feed import messages_center_view
    from tuber_studio.operations.kernel.generation import GenerationInvalid

    character = browsing.runtime.character
    row, _ = browsing.repo.create_round("100", character, browsing.policy(), 0, True)
    browsing.store.execute(
        "INSERT INTO browsing_events VALUES('source','100','reply','502',?,'received','{}',NULL,?)",
        (time.time(), time.time()),
    )
    coordinator = browsing.runtime.continuations
    saved = coordinator.begin(
        "generation.browsing", "synthetic-invalid", {
            "task": "generation", "schema": "ResponseDecision", "account_id": "100",
            "character": {"id": character["id"], "version": character["version"]},
        }, {"kind": "validation_error", "message": message},
        original_output="private-candidate",
    )
    coordinator._state(saved["id"], "invalid")

    async def invalid(*args):
        raise GenerationInvalid(coordinator.dto("generation.browsing", "synthetic-invalid"))

    monkeypatch.setattr(browsing, "_event", invalid)
    await browsing._process_events(row, {"failures": 0})
    browsing.account = "100"
    inbox, = browsing.inbox()["items"]
    feed, = messages_center_view(browsing, kind="reply")["items"]
    for item in (inbox, feed):
        assert item["status"] == "invalid"
        assert item["generation_diagnostic"]["code"] == code
        assert "private-candidate" not in json.dumps(item, ensure_ascii=False)
    assert inbox["generation_diagnostic"] == feed["generation_diagnostic"]
    audit = coordinator.get(saved["id"])
    assert audit["feedback"]["message"] == message and audit["original_output"] == "private-candidate"
    assert not browsing.adapter.sent

    # A misbound copied reference must never expose another event's diagnosis.
    event_error = browsing.store.one("SELECT error FROM browsing_events WHERE id='source'")["error"]
    browsing.store.execute(
        "INSERT INTO browsing_events VALUES('other','100','reply','503',?,'invalid','{}',?,?)",
        (time.time(), event_error, time.time()),
    )
    other = next(item for item in browsing.inbox()["items"] if item["id"] == "other")
    assert "generation_diagnostic" not in other


@pytest.mark.parametrize("failure_kind", ["network", "daily_reply_limit"])
async def test_notification_retry_keeps_source_and_waits_until_eligible(browsing, monkeypatch, failure_kind):
    config = browsing.policy() | {"reply_enabled": True}
    row, _ = browsing.repo.create_round("100", browsing.runtime.character, config, 0, True)
    browsing.store.execute(
        "INSERT INTO browsing_events VALUES('source','100','reply','502',?,'received','{}',NULL,?)",
        (time.time(), time.time()),
    )
    calls = []
    wake_at = time.time() + 3600

    async def unavailable(*args):
        calls.append(1)
        if failure_kind == "daily_reply_limit":
            raise DailyReplyLimitReached({"next_at": wake_at, "day": "2026-11-07"})
        raise PlatformReadError("network", "网络暂时断开")

    monkeypatch.setattr(browsing, "_event", unavailable)
    metrics = {"failures": 0}
    await browsing._process_events(row, metrics)
    saved = browsing.store.one("SELECT * FROM browsing_events WHERE id='source'")
    assert saved["status"] == "received"
    details = json.loads(saved["error"])
    assert details["next_at"] > time.time() and details["occurrences"] == 1
    browsing.repo.recover()
    assert browsing.store.one("SELECT status FROM browsing_events WHERE id='source'")["status"] == "received"
    await browsing._process_events(row, metrics)
    assert len(calls) == 1
    assert metrics["failures"] == 0
    browsing.account = "100"
    view = browsing.inbox()["items"][0]
    assert view["error"] == details["message"] and view["next_at"] == details["next_at"]


async def test_direct_public_replies_claim_oldest_discussions_first(browsing, monkeypatch):
    row, _ = browsing.repo.create_round("100", browsing.runtime.character, browsing.policy(), 0, True)
    for identity, timestamp in (("old", 1), ("middle", 2), ("new", 3)):
        browsing.store.execute(
            "INSERT INTO browsing_events VALUES(?,'100','reply',?,?,'received','{}',NULL,?)",
            (identity, identity, timestamp, timestamp),
        )
    handled = []

    async def reply(event, *args):
        handled.append(event["id"])
        browsing.store.execute("UPDATE browsing_events SET status='drafted' WHERE id=?", (event["id"],))

    monkeypatch.setattr(browsing, "_event", reply)
    await browsing._process_events(row, {"failures": 0})
    assert handled == ["old", "middle", "new"]
    browsing.store.execute(
        "INSERT INTO browsing_events VALUES('newer','100','reply','newer',4,'received','{}',NULL,4)"
    )
    await browsing._process_events(row, {"failures": 0})
    assert handled == ["old", "middle", "new", "newer"]


async def test_notifications_keep_each_discussion_in_source_order_without_blocking_new_other_threads(browsing, monkeypatch):
    row, _ = browsing.repo.create_round("100", browsing.runtime.character, browsing.policy(), 0, True)
    for identity, timestamp, root in (("older-floor", 100, "501"), ("newer-floor", 200, "501"), ("new-other", 300, "601")):
        browsing.store.execute("INSERT INTO browsing_events VALUES(?,'100','reply',?,?,'received',?,NULL,?)", (
            identity, identity, timestamp,
            json.dumps({"resource_type": "video", "oid": "42", "root": root, "comment_id": identity}), timestamp,
        ))
    handled = []

    async def reply(event, *args):
        handled.append(event["id"])
        browsing.store.execute("UPDATE browsing_events SET status='drafted' WHERE id=?", (event["id"],))

    monkeypatch.setattr(browsing, "_event", reply)
    await browsing._process_events(row, {"failures": 0})
    assert handled == ["older-floor", "new-other"]
    await browsing._process_events(row, {"failures": 0})
    assert handled == ["older-floor", "new-other", "newer-floor"]


async def test_deferred_discussion_head_is_not_overtaken_by_a_newer_message_in_the_same_thread(browsing, monkeypatch):
    row, _ = browsing.repo.create_round("100", browsing.runtime.character, browsing.policy(), 0, True)
    for identity, timestamp, root, error in (
        ("wait", 100, "501", json.dumps({"next_at": time.time() + 60})),
        ("follow-up", 200, "501", None), ("other", 300, "601", None),
    ):
        browsing.store.execute("INSERT INTO browsing_events VALUES(?,'100','reply',?,?,'received',?,?,?)", (
            identity, identity, timestamp,
            json.dumps({"resource_type": "video", "oid": "42", "root": root}), error, timestamp,
        ))
    handled = []

    async def reply(event, *args):
        handled.append(event["id"])
        browsing.store.execute("UPDATE browsing_events SET status='drafted' WHERE id=?", (event["id"],))

    monkeypatch.setattr(browsing, "_event", reply)
    await browsing._process_events(row, {"failures": 0})
    assert handled == ["other"]
