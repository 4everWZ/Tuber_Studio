"""One public reply policy and window for all authors, including the bound owner."""

import json
import time

import pytest

from tests.support.fake_bilibili import BV
from tests.support.operations_helpers import browsing as browsing
from tuber_studio.core.errors import SendLimitReached
from tuber_studio.core.store import editable_character
from tuber_studio.operations.dispatch import send_automatic
from tuber_studio.operations.kernel.control import OperationsControl
from tuber_studio.operations.kernel.models import ResponseDecision

KEY = "reply_auto_publish"


async def prepare(
    browsing,
    monkeypatch,
    *,
    author="300",
    mentioned="100",
    kind="mention",
    action="reply_public",
    enabled=True,
    preview=False,
    dynamic=False,
    root="501",
):
    browsing.store.replace_character(
        editable_character(browsing.runtime.character)
        | {
            "bilibili_owner": {"uid": "300", "name": "搭档", "alt_uids": ["301"]},
        }
    )
    await browsing.configure(
        {
            KEY: enabled,
            "mentions_enabled": True,
            "mention_reply_enabled": True,
            "inbox_enabled": True,
            "reply_enabled": True,
            "max_replies_per_video": 0,
        }
    )
    await browsing.preflight()
    char = browsing.runtime.character
    control = browsing.operations.configure({"enabled": True}, account_id="100", character=char)
    row, _ = browsing.repo.create_round(
        "100",
        char,
        browsing.effective() | {"interaction_only": True},
        control["epoch"],
        preview,
        source_pipeline="inbox",
    )
    resource = "dynamic" if dynamic else "video"
    target = {
        "resource_type": resource,
        "oid": "42",
        "type": 17 if dynamic else 1,
        "root": root,
        "parent": "502",
    }
    target.update({"dynamic_id": "42"} if dynamic else {"bvid": BV})
    event = target | {"account_id": "100", "kind": kind, "sender_uid": author, "comment_id": "502"}
    text = "@小鱼 为什么鸡蛋浮起来了？"
    item = {
        "comment_id": "502",
        "thread_id": root,
        "platform_user_id": author,
        "display_name": "搭档",
        "content": text,
        "mentions": [{"uid": mentioned}] if mentioned else [],
    }

    async def read(_event):
        return {
            "account_id": "100",
            "resource_type": resource,
            "public_text": "盐水实验记录" if dynamic else "",
            "target": target.copy(),
            "source": {"comment_id": "502", "author_uid": author, "text": text},
            "items": [item.copy()],
        }

    async def respond(*args, **kwargs):
        if action == "skip":
            return ResponseDecision(action="skip", reason="no_interest")
        return ResponseDecision(
            action=action,
            reason="specific_detail",
            text="加盐后水的密度变大了。",
            evidence_ids=["public:502"],
        )

    monkeypatch.setattr(browsing.adapter, "read_public_thread", read)
    monkeypatch.setattr(browsing.decisions, "_response", respond)
    await browsing._event({"id": "notice", "kind": kind, "payload": json.dumps(event)}, row, {})
    return row, event


def queued(browsing):
    return browsing.store.one("SELECT * FROM operation_send_items WHERE channel='browsing'")


@pytest.mark.parametrize(("kind", "dynamic"), [("mention", False), ("reply", False), ("own_comment", True)])
@pytest.mark.parametrize("author", ["300", "301", "400"])
async def test_same_reply_permission_for_every_author(browsing, monkeypatch, kind, dynamic, author):
    await prepare(browsing, monkeypatch, kind=kind, dynamic=dynamic, author=author)
    (intent,) = browsing.intents()
    assert intent["auto_authorized"] and "owner_mention_reply" not in intent["target"]
    job = queued(browsing)
    assert job["direct"] and not browsing.sends._owner_reply(job)
    assert await send_automatic(browsing, job)
    assert await send_automatic(browsing, job)
    ((target, _),) = browsing.adapter.sent
    assert target["recipient"] == author and target["parent"] == "502"
    assert browsing.intents()[0]["status"] == "published"


@pytest.mark.parametrize("author", ["300", "400"])
@pytest.mark.parametrize("case", [{"enabled": False}, {"preview": True}])
async def test_review_is_uniform_and_old_drafts_are_not_released(browsing, monkeypatch, author, case):
    await prepare(browsing, monkeypatch, author=author, **case)
    await browsing.configure({KEY: True})
    (intent,) = browsing.intents()
    assert intent["status"] == "pending_review" and not intent["auto_authorized"]
    assert not queued(browsing) and not browsing.adapter.sent


async def test_top_level_mention_responds_only_under_the_original(browsing, monkeypatch):
    await prepare(browsing, monkeypatch, root="502")
    assert await send_automatic(browsing, queued(browsing))
    ((target, _),) = browsing.adapter.sent
    assert target["root"] == target["parent"] == "502"
    assert not browsing.base_policy()["top_level_auto_publish"]


async def test_owner_may_be_ignored(browsing, monkeypatch):
    await prepare(browsing, monkeypatch, action="skip")
    assert not browsing.intents() and not queued(browsing) and not browsing.adapter.sent


@pytest.mark.parametrize("change", ["permission", "window", "risk"])
async def test_recheck_immediately_before_submit(browsing, monkeypatch, change):
    await prepare(browsing, monkeypatch)
    job = queued(browsing)

    async def interrupt():
        if change == "permission":
            await browsing.configure({KEY: False})
        elif change == "window":
            monkeypatch.setattr(browsing.operations, "autonomous_window_open", lambda **kw: False)
        else:
            browsing.sends.record_visibility_outcome("100", "self_only", intent_id="a")
            browsing.sends.record_visibility_outcome("100", "not_visible", intent_id="b")

    browsing.adapter.before_submit = interrupt
    with pytest.raises(SendLimitReached if change == "risk" else ValueError):
        await send_automatic(browsing, job)
    assert not browsing.adapter.sent
    assert browsing.store.one("SELECT status FROM browsing_intents")["status"] == "pending_review"


async def test_removed_exception_cannot_authorize_an_old_draft_on_upgrade(browsing, monkeypatch):
    await prepare(browsing, monkeypatch)
    job = queued(browsing)
    browsing.store.execute(
        "UPDATE browsing_intents SET target=json_set(target,'$.owner_mention_reply','100')"
    )
    saved = browsing.base_policy() | {KEY: False}
    browsing.store.set(
        "browsing_policy", saved | {"owner_mention_auto_publish": True, "auto_downgrade_on_error": True}
    )
    OperationsControl(browsing.store)
    assert browsing.store.get("browsing_policy") == saved
    await browsing.configure({KEY: True})
    assert await send_automatic(browsing, job)
    (intent,) = browsing.intents()
    assert intent["status"] == "pending_review" and not intent["auto_authorized"]
    assert not browsing.adapter.sent
    for old in ("owner_mention_auto_publish", "auto_downgrade_on_error"):
        with pytest.raises(ValueError):
            await browsing.configure({old: True})


async def test_closed_window_waits_to_read_even_owner_mentions_and_keeps_dm_polling(browsing, monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(browsing.operations, "autonomous_window_open", lambda **kw: False)
    row, event = await prepare(browsing, monkeypatch)
    assert not browsing.intents()
    runner = browsing.inbox_runner
    private, public, activity = AsyncMock(return_value={}), AsyncMock(), AsyncMock(return_value={})
    monkeypatch.setattr(runner.dm_bridge, "sync_once", private)
    monkeypatch.setattr(runner.activity_feed, "sync_once", activity)
    monkeypatch.setattr(browsing, "sync_notifications", public)
    read = AsyncMock(wraps=browsing.adapter.read_public_thread)
    monkeypatch.setattr(browsing.adapter, "read_public_thread", read)
    await runner.poll_notifications_once()
    await runner.process_interactions_once()
    notice = {"id": "notice", "kind": "mention", "payload": json.dumps(event)}
    await browsing._event(notice, row, {})
    assert not browsing.inbox_status()["processing_allowed"]
    notifications = AsyncMock()
    monkeypatch.setattr(browsing.adapter, "notifications", notifications, raising=False)
    await browsing.preflight(for_automation=True)
    notifications.assert_not_awaited()
    assert (await browsing.run(automatic=True, interaction_only=True))["status"] == "deferred"
    private.assert_awaited_once()
    public.assert_not_awaited()
    activity.assert_not_awaited()
    read.assert_not_awaited()
    monkeypatch.setattr(browsing.operations, "autonomous_window_open", lambda **kw: True)
    await runner.poll_notifications_once()
    public.assert_awaited_once()
    activity.assert_awaited_once()
    await browsing._event(notice, row, {})
    assert await send_automatic(browsing, queued(browsing))
    assert len(browsing.adapter.sent) == 1


@pytest.mark.parametrize("revoke", [True, False])
async def test_cooldown_survives_restart_and_does_not_restore_revoked_permission(
    browsing, monkeypatch, revoke
):
    await prepare(browsing, monkeypatch, author="400", kind="reply")
    await browsing.configure({"top_level_auto_publish": True})
    before = browsing.store.get("browsing_policy")
    job = queued(browsing)
    now = time.time()
    browsing.sends.record_visibility_outcome("100", "self_only", intent_id="a", now=now)
    risk = browsing.sends.record_visibility_outcome("100", "not_visible", intent_id="b", now=now + 1)
    restarted = OperationsControl(browsing.store)
    assert restarted.comments_cooldown_until("100") == risk["cooldown_until"]
    assert browsing.store.get("browsing_policy") == before
    assert not restarted.comments_cooldown_until("101")
    with pytest.raises(SendLimitReached):
        await send_automatic(browsing, job)
    assert not browsing.adapter.sent
    if revoke:
        await browsing.configure({KEY: False})
    monkeypatch.setattr(time, "time", lambda: risk["cooldown_until"] + 1)
    assert not browsing.sends.visibility_risk_status("100")["active"]
    assert await send_automatic(browsing, job)
    assert len(browsing.adapter.sent) == int(not revoke)
    assert browsing.base_policy()[KEY] is not revoke
    assert browsing.base_policy()["top_level_auto_publish"]


async def test_poll_crossing_cutoff_keeps_private_bridge_alive(browsing, monkeypatch):
    from unittest.mock import AsyncMock

    from tuber_studio.core.activity import ActivityYield

    await prepare(browsing, monkeypatch, action="skip")
    runner = browsing.inbox_runner
    private = AsyncMock(return_value={})
    monkeypatch.setattr(runner.dm_bridge, "sync_once", private)

    async def cutoff(*args):
        monkeypatch.setattr(browsing.operations, "autonomous_window_open", lambda **kw: False)
        raise ActivityYield("窗口结束")

    monkeypatch.setattr("tuber_studio.operations.inbox.comment_events.run_interactions", cutoff)
    await runner.poll_notifications_once()
    private.assert_awaited_once()
    assert (await runner.activity_feed.sync_once())["reason"] == "outside_window"
