"""An owner mention can authorize one public reply, never a different source."""

import json

import pytest

from tests.support.fake_bilibili import BV
from tests.support.operations_helpers import browsing as browsing
from tuber_studio.core.control_plane import ControlOp
from tuber_studio.core.store import editable_character
from tuber_studio.operations.control_specs import OperationsControlProvider
from tuber_studio.operations.dispatch import send_automatic
from tuber_studio.operations.kernel.models import ResponseDecision

KEY = "owner_mention_auto_publish"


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
            "reply_auto_publish": False,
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
    return item


def queued(browsing):
    return browsing.store.one("SELECT * FROM operation_send_items WHERE channel='browsing'")


@pytest.mark.parametrize(("kind", "dynamic"), [("mention", False), ("reply", False), ("own_comment", True)])
async def test_only_bound_owner_native_mention_can_send_outside_window(browsing, monkeypatch, kind, dynamic):
    monkeypatch.setattr(browsing.operations, "autonomous_window_open", lambda **kw: False)
    await prepare(browsing, monkeypatch, kind=kind, dynamic=dynamic)
    (intent,) = browsing.intents()
    assert intent["auto_authorized"] and not browsing.policy()["reply_auto_publish"]
    job = queued(browsing)
    assert job["direct"] and browsing.sends._owner_reply(job)
    assert await send_automatic(browsing, job)
    assert await send_automatic(browsing, job)
    ((target, _),) = browsing.adapter.sent
    assert target["recipient"] == "300" and target["parent"] == "502"
    assert browsing.intents()[0]["status"] == "published"


@pytest.mark.parametrize(
    "case",
    [
        {"author": "400"},
        {"author": "301"},
        {"mentioned": None},
        {"mentioned": "101"},
        {"kind": "reply", "mentioned": None},
        {"enabled": False},
        {"preview": True},
    ],
)
async def test_other_sources_stay_in_review(browsing, monkeypatch, case):
    await prepare(browsing, monkeypatch, **case)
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


@pytest.mark.parametrize("change", ["mention", "permission", "author", "binding"])
async def test_recheck_before_submit(browsing, monkeypatch, change):
    item = await prepare(browsing, monkeypatch)
    job = queued(browsing)
    if change == "mention":
        item["mentions"] = [{"uid": "999"}]
    elif change == "author":
        item["platform_user_id"] = "400"
    elif change == "binding":
        browsing.store.replace_character(
            editable_character(browsing.runtime.character)
            | {
                "bilibili_owner": {"uid": "400", "name": "搭档"},
            }
        )
    else:

        async def revoke():
            await browsing.configure({KEY: False})

        browsing.adapter.before_submit = revoke
    if change == "binding":
        await send_automatic(browsing, job)
    else:
        with pytest.raises(ValueError):
            await send_automatic(browsing, job)
    assert not browsing.adapter.sent
    assert browsing.store.one("SELECT status FROM browsing_intents")["status"] == "pending_review"


async def test_reenabling_permission_never_releases_old_draft(browsing, monkeypatch):
    await prepare(browsing, monkeypatch)
    job = queued(browsing)
    await browsing.configure({KEY: False})
    await browsing.configure({KEY: True})
    assert await send_automatic(browsing, job)
    (intent,) = browsing.intents()
    assert intent["status"] == "pending_review" and not intent["auto_authorized"]
    assert not browsing.adapter.sent


async def test_persistent_only_explicit_control(browsing):
    provider = OperationsControlProvider()
    key = "browsing." + KEY
    assert provider.read_value(browsing, key) is False
    with pytest.raises(ValueError):
        await browsing.configure({KEY: True}, scope="session")
    with pytest.raises(ValueError):
        await provider.apply_op(
            browsing, ControlOp(domain="operations", target=key, value=True), scope="persistent"
        )
    await browsing.configure({KEY: True}, scope="persistent")
    assert provider.read_value(browsing, key, scope="persistent") is True
    assert not browsing.base_policy()["reply_auto_publish"]
