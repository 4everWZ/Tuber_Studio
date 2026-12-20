"""Real Inbox paths, synthetic platform responses and controlled cooldown deadlines."""

import asyncio
import json
import time

import pytest

from tests.support.operations_helpers import browsing as browsing
from tuber_studio.core.errors import PlatformReadError, SendLimitReached
from tuber_studio.infra.platforms.bilibili.browsing import BrowsingAdapter
from tuber_studio.operations.inbox.comment_events import run_interactions


def event(identity, timestamp):
    return {"event_id": identity, "timestamp": timestamp, "account_id": "100", "kind": "mention",
            "resource_type": "video", "sender_uid": "7", "comment_id": identity, "source_text": "通知"}


def page(items=(), cursor=None):
    return {"account_id": "100", "items": list(items), "cursor": cursor, "has_more": cursor is not None}


@pytest.fixture
def now(monkeypatch):
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    return clock


async def test_repeated_dynamic_comment_pressure_does_not_renew_discovery_pause(browsing, monkeypatch, now):
    browsing.account = "100"
    calls, notifications = [], []

    class Adapter(BrowsingAdapter):
        def __init__(self):
            pass

        async def _get(self, path, params):
            calls.append((path, params["oid"]))
            await asyncio.sleep(0)
            raise PlatformReadError.restricted(412)

    async def dynamics(account):
        return [{"oid": str(800 + i), "type": 11, "dynamic_id": str(900 + i)} for i in range(3)]

    async def notify(kind, cursor):
        notifications.append(kind)
        return page()

    monkeypatch.setattr(browsing.adapter, "own_dynamics", dynamics, raising=False)
    monkeypatch.setattr(browsing.adapter, "fetch_dynamic_comments", Adapter().fetch_dynamic_comments, raising=False)
    monkeypatch.setattr(browsing.adapter, "notifications", notify)
    browsing.ready_signature = browsing.credential_signature()
    scope = {"account_id": "100", "character_id": browsing.runtime.character["id"],
             "character_version": browsing.runtime.character["version"], "preview": True,
             "config": {"reply_enabled": True, "mentions_enabled": True,
                                             "replies_enabled": True, "max_pages": 2}}

    async def poll():
        await run_interactions(browsing, scope, {"failures": 0})

    gate = browsing.read_gate
    await asyncio.gather(poll(), poll())
    assert calls == [("/x/v2/reply", "800")]
    assert not gate.allows("discovery", account_id="100") and gate.allows("discovery", account_id="200")
    assert set(notifications) == {"reply", "mention"}
    assert gate.status("100")["inbox_last_restricted"]["operation"].endswith(".fetch_dynamic_comments")
    for count, delay in enumerate((120, 240, 480, 900, 900), 2):
        now[0] = gate.status("100")["inbox_last_restricted"]["until"] + 0.1
        await poll()
        assert len(calls) == count
        assert gate.allows("discovery", account_id="100")
        assert gate.status("100")["inbox_last_restricted"]["until"] == pytest.approx(now[0] + delay, abs=0.01)
        await poll()
        assert len(calls) == count

    async def restricted():
        raise PlatformReadError.restricted(429)

    with pytest.raises(PlatformReadError):
        await browsing._read(restricted, pipeline="discovery")
    assert not gate.allows("discovery", account_id="100")


async def test_notification_feeds_preserve_partial_cursor_while_other_kind_advances(browsing, monkeypatch, now):
    browsing.account = "100"
    calls = []
    config = {"mentions_enabled": True, "replies_enabled": True, "max_pages": 2}
    start = int(now[0])
    inbox = browsing.notifications
    failed = True

    async def feed(kind, cursor):
        calls.append((kind, cursor))
        if kind == "mention" and cursor:
            if failed:
                raise PlatformReadError.restricted(412)
            return page([event("tail", start + 2)])
        if kind == "mention" and len(calls) > 2:
            return page([event("head", start + 1)], "saved-page")
        return page()

    monkeypatch.setattr(browsing.adapter, "notifications", feed)

    async def sync():
        return await inbox.sync("100", config, start, start)

    await sync()
    await sync()
    previous = inbox._row("100", "mention")
    assert json.loads(previous["cursor"])["page_cursor"] == "saved-page"
    with pytest.raises(PlatformReadError):
        await sync()
    assert inbox.last["feeds"]["reply"]["complete"]
    with pytest.raises(SendLimitReached):
        await sync()
    assert calls.count(("reply", None)) == 4 and calls.count(("mention", "saved-page")) == 1
    assert inbox._row("100", "mention") == previous
    assert browsing.store.one("SELECT COUNT(*) n FROM browsing_notification_buffer")["n"] == 1
    failed = False
    now[0] += 61
    assert (await sync())["released"] == 2
    assert calls.count(("mention", "saved-page")) == 2
    assert not browsing.store.all("SELECT * FROM browsing_notification_buffer")


async def test_failed_like_feed_keeps_unread_edge_and_system_feed_independent(browsing, monkeypatch, now):
    browsing.account = "100"
    calls = []

    async def unread():
        return {"like": 1, "sys_msg": 1}

    async def feed(kind):
        calls.append(kind)
        if kind == "like" and calls.count("like") == 1:
            raise PlatformReadError.restricted(412)
        return page()

    monkeypatch.setattr(browsing.adapter, "unread_counts", unread, raising=False)
    monkeypatch.setattr(browsing.adapter, "notifications", feed)
    collector = browsing.inbox_runner.activity_feed
    await collector.sync_once()
    await collector.sync_once()
    assert calls == ["like", "system"]
    assert browsing.read_gate.discovery_backoff("100")
    now[0] += 61
    await collector.sync_once()
    assert calls == ["like", "system", "like"]


async def test_restricted_requests_still_use_the_shared_one_page_budget(browsing, monkeypatch):
    browsing.account = "100"
    calls = []

    async def feed(kind, cursor):
        calls.append(kind)
        if kind == "mention":
            raise PlatformReadError.restricted(429)
        return page()

    monkeypatch.setattr(browsing.adapter, "notifications", feed)
    config = {"mentions_enabled": True, "replies_enabled": True, "max_pages": 1}
    with pytest.raises(PlatformReadError):
        await browsing.notifications.sync("100", config, 1, 1)
    assert calls == ["mention"]
    await browsing.notifications.sync("100", config, 1, 1)
    assert calls == ["mention", "reply"]


async def test_activity_read_uses_verified_account_while_automation_is_off(browsing, monkeypatch):
    browsing.account = ""
    profile = ["100"]
    calls = []

    async def unread():
        calls.append(profile[0])
        raise PlatformReadError.restricted(412)

    monkeypatch.setattr(browsing.bilibili_account, "display_account_id", lambda: profile[0])
    monkeypatch.setattr(browsing.adapter, "unread_counts", unread, raising=False)
    collector = browsing.inbox_runner.activity_feed
    await collector.sync_once()
    await collector.sync_once()
    profile[0] = "200"
    await collector.sync_once()
    assert calls == ["100", "200"]
    assert browsing.read_gate.discovery_backoff("100") and browsing.read_gate.discovery_backoff("200")
    assert browsing.read_gate.discovery_backoff("") is None
