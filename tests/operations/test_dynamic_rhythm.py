"""Role-level cadence, deferred choices, and public interest evidence without platform I/O."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.support.builders import public_memory
from tests.support.builders import service as service
from tests.support.operations_helpers import browsing as browsing
from tuber_studio.core.errors import SendLimitReached
from tuber_studio.core.store import Store
from tuber_studio.core.video_creation import Creator
from tuber_studio.operations.channels.dynamics.inspiration import balanced
from tuber_studio.operations.channels.dynamics.rhythm import rhythm
from tuber_studio.operations.kernel.control import OperationsControl
from tuber_studio.persona.interests import InterestAction


def test_role_cadence_uses_unique_receipts_and_distinct_attempts(service):
    now = time.time()
    char = service._character()["id"]

    def record(character, version, account, status, remote, token, ago):
        service.store.execute(
            "INSERT INTO dynamic_posts(character_id,character_version,account_id,status,receipt,send_payload,"
            "attempted_at,published_at) VALUES(?,?,?,?,?,?,?,?)",
            (character, version, account, status, json.dumps({"dynamic_id": remote}), json.dumps({"token": token}),
             now - ago, now - ago if status == "published" else None),
        )

    record(char, 1, "previous", "published", "12", "a", 51)
    record(char, 2, "next", "published", "12", "b", 51)
    record(char, 2, "next", "publish_uncertain", None, "b", 51)
    record(char, 2, "next", "publish_failed", None, "c", 40)
    record(char, 2, "next", "publish_uncertain", None, "d", 39)
    record(char, 2, "next", "published", "13", "expired", 86400)
    record("other", 2, "next", "published", "14", "e", 35)
    record(None, 2, "next", "published", "15", "f", 35)
    result = rhythm(service.store, char, service.policy(), now=now)
    assert result["delivered_24h"] == result["delivered_hour"] == 1
    assert result["attempts_24h"] == 3
    assert result["last_delivery"] == now - 51 and result["reconsider_at"] > now
    assert rhythm(service.store, "other", service.policy(), now=now)["attempts_24h"] == 1


def test_opening_reuse_uses_delivered_captions_and_never_exposes_their_words(service):
    now, char = time.time(), service._character()["id"]
    first = "刚刷到一个水母视频，光线让我想起灯塔。"
    second = "刚刷到一个书评，想把这个故事推荐出去。"
    unique = "今天打算在 Jetson 上折腾一下新东西。"
    for actor, status, account, remote, caption in (
        (char, "published", "first", "12", first),
        (char, "published", "second", "12", first),  # same receipt across copies
        (char, "published", "second", "13", second),
        (char, "published", "second", "14", unique),
        (char, "publish_uncertain", "second", None, first),
        (char, "pending_review", "second", None, second),
        ("other", "published", "second", "15", first),
    ):
        service.store.execute(
            "INSERT INTO dynamic_posts(character_id,character_version,account_id,content,status,receipt,published_at,attempted_at) "
            "VALUES(?,1,?,?,?,?,?,?)", (actor, account, caption, status, json.dumps({"dynamic_id": remote}),
                                     now - 50 if status == "published" else None, now - 50),
        )
    state = rhythm(service.store, char, service.policy(), now=now, include_style=True)
    assert state["opening_reuse"] == {"sample": 3, "repeated": 1}
    assert all(phrase not in json.dumps(state, ensure_ascii=False) for phrase in ("刚刷到", "Jetson", "灯塔"))


def test_role_last_slot_across_connections(service, settings):
    char = service._character()
    gate = threading.Barrier(2)
    limits = {"max_posts_per_day": 1, "min_post_interval_seconds": 0}

    def claim(account):
        store = Store(settings.runtime / "test.sqlite3", [])
        control = OperationsControl(store)

        def admission(token):
            assert store.db.in_transaction
            state = rhythm(store, char["id"], limits)
            if state["blocked_reason"]:
                raise SendLimitReached(state["blocked_reason"], state["reconsider_at"])

        try:
            gate.wait(timeout=5)
            control.reserve(account, char, "intent-" + account, "dynamics", admission_hook=admission)
            return True
        except SendLimitReached:
            return False
        finally:
            store.close()

    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(claim, ["first", "second"])) == 1


async def test_due_idea_evaluated_once_not_sent_and_manual_immune(service):
    public_memory(service)
    service.account.display_account_id = lambda: "injected-test-account"
    await service.set_policy({"enabled": True, "auto_publish": False})
    decision = await service.evaluate()
    post = decision["post_id"]
    assert service.defer_autonomous(post, SendLimitReached("夜间等待", time.time() - 1))
    assert not service.defer_autonomous(post, SendLimitReached("重复事件", time.time() - 1))
    service.runtime.operation_llm.output = json.dumps({
        "action": "wait", "reason": "已经过时", "content": "", "source_ids": [], "next_evaluation_seconds": 90,
    })
    new = await service.evaluate()
    assert new["action"] == "wait" and not new["post_id"]
    assert service._post(post)["reconsidered_by"] == new["id"]
    assert (await service.evaluate())["status"] == "skipped" and not service.sent
    service.runtime.operation_llm.output = None
    manual = await service.evaluate(manual=True)
    assert not service.defer_autonomous(manual["post_id"], SendLimitReached("限额", time.time()))


def test_diverse_pool_has_space_for_videos_and_life():
    comments = [{"id": f"comment:{i}", "type": "public_comment", "observed_at": 100 + i,
                 "reference": {"resource": "video-1", "thread_id": "one"}} for i in range(40)]
    other = [{"id": "video:two", "type": "watched_video", "observed_at": 30},
             {"id": "life", "type": "fictional_life_event", "observed_at": 10}]
    choices = balanced(comments + other, limit=3)
    assert choices == [comments[-1], *other]


async def test_interest_versions_scope_recall_and_withdrawal(service):
    memory = public_memory(service)
    source = f"memory:{memory}"
    service.account.display_account_id = lambda: "injected-test-account"
    await service.set_policy({"enabled": True, "auto_publish": False})
    service.runtime.operation_llm.output = json.dumps({
        "action": "collect", "reason": "以后试试新做法", "content": "", "source_ids": [source],
        "next_evaluation_seconds": 120,
    })
    decision = await service.evaluate()
    assert decision["action"] == "collect" and not decision["post_id"]
    item = next(item for item in service.interest_list() if item["source_id"] == source)
    assert item["state"] == "following"
    change = InterestAction(action="shelve", expected_version=1, operation_id="shelve")
    for _ in range(2):
        after = service.interest_action(item["id"], change)
        assert next(i for i in after if i["id"] == item["id"])["version"] == 2
    with pytest.raises(ValueError, match="已变化"):
        service.interest_action(item["id"], change.model_copy(update={"operation_id": "new"}))
    service.interest_action(item["id"], InterestAction(action="resume", expected_version=2, operation_id="resume"))
    char = service._character()
    assert service.public_interest_materials(Creator(service._source_account(), char["id"], char["version"])) == []
    service.mark_memory(memory, False)
    assert all(row["id"] != item["id"] for row in service.interest_list())
    assert not service.sent


async def test_restore_old_wait_does_not_send_or_reauthorize_approved_drafts(browsing):
    dynamics = browsing.dynamics
    char = dynamics._character()
    now = time.time()
    for index, (status, approval) in enumerate([("pending_review", None), ("approved", "bound")], 1):
        dynamics.store.execute(
            "INSERT INTO dynamic_posts(id,account_id,character_id,character_version,status,manual,created_at,updated_at) "
            "VALUES(?,'100',?,?,?,0,?,?)", (index, char["id"], char["version"], status, now, now),
        )
        dynamics.store.execute(
            "INSERT INTO operation_send_queue VALUES('dynamics',?,'100',?,?,1,0,?,?,'限额')",
            (str(index), char["id"], char["version"], now, now + 1800),
        )
        dynamics.store.execute("INSERT INTO operation_send_details VALUES('dynamics',?,?,'wait')", (str(index), approval))
    for _ in range(2):
        dynamics._restore_waiting(dynamics.store)
        assert dynamics.store.all("SELECT status FROM dynamic_posts ORDER BY id") == [
            {"status": "deferred"}, {"status": "approved"},
        ]
        assert dynamics.store.all("SELECT source_id FROM operation_send_queue") == [{"source_id": "2"}]


def test_saved_topics_leave_room_for_new_discoveries_and_shelved_sources_stay_out(service, monkeypatch):
    saved = [{"id": f"memory:{i}", "type": "public_memory", "text": f"旧兴趣{i}"} for i in range(8)]
    fresh = {"id": "new", "type": "public_memory", "text": "新发现"}
    paused = {"id": "paused", "type": "public_memory", "text": "已搁置"}
    rows = [{"source_id": item["id"], "state": "saved"} for item in saved]
    rows.append({"source_id": "paused", "state": "shelved"})
    monkeypatch.setattr(service, "_interest_rows", lambda: rows)
    monkeypatch.setattr(service, "_sources", lambda **_: [*saved, fresh, paused])
    result = service._candidate_pool([], False)
    assert len(result) == 8 and fresh in result and paused not in result
