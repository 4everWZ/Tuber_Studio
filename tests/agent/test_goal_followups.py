import asyncio
from datetime import datetime
from itertools import count
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from tuber_studio.agent.goals import followups as goal_followups
from tuber_studio.agent.goals.followups import FollowupGrant, GoalFollowups
from tuber_studio.agent.tasks.identity import TaskIdentity
from tuber_studio.agent.tasks.runtime import TaskRuntime, Tool
from tuber_studio.app.routes.agent_tasks import register_task_routes
from tuber_studio.core.models import StrictModel
from tuber_studio.core.store import Store
from tuber_studio.infra.web_client import fetch as web_fetch


def stamp(value):
    return datetime.fromisoformat(value).timestamp()


def runtime(store):
    return TaskRuntime(store, TaskIdentity(store, lambda: "whale", lambda: [
        store.get("account", ""), "whale", 1, None,
    ]), None)


def root(tasks):
    identity = str(uuid4())
    task = tasks.create(identity, "私聊原话，不属于周期授权")
    tasks.workspace.promote(task)
    tasks._save(task, status="cancelled")
    return identity


def schedule(tasks, **overrides):
    return FollowupGrant.model_validate({"epoch": tasks.scope()[-1], "cadence": "daily", "local_time": "09:00",
                                         "timezone": "Asia/Taipei", "pages": ["https://example.org/news"]} | overrides)


async def test_restart_coalesces_to_latest_slot_and_stores_private_receipts(tmp_path, monkeypatch):
    path = tmp_path / "followups.db"
    store = Store(path, [])
    tasks = runtime(store)
    identity = root(tasks)
    service = GoalFollowups(tasks)
    start = stamp("2026-11-18T09:00:00+08:00")
    assert service.configure(identity, schedule(tasks), start)["next_due"] == start + 86400
    await service.tick(start)
    store.close()
    store = Store(path, [])
    tasks = runtime(store)
    service = GoalFollowups(tasks)
    requests = []

    async def fetch(page, *, exact_source):
        assert exact_source
        requests.append(page)
        return {"url": page, "excerpt": "来源正文"}

    monkeypatch.setattr(goal_followups, "fetch_excerpt", fetch)
    missed = start + 4 * 86400 + 60
    await service.tick(missed)
    await service.tick(missed)
    child, = [run for run in tasks.workspace.runs(identity) if run["id"] != identity]
    task = tasks.current(child["id"])
    assert task["due"] == missed - 60 and task["status"] == "completed"
    assert requests == ["https://example.org/news"]
    assert "来源正文" in tasks.workspace.latest(task["id"])["body"]
    assert "私聊原话" not in str(task)
    assert service.get(identity)["next_due"] == start + 5 * 86400
    service.disable(identity)
    service.configure(identity, schedule(tasks), missed - 120)
    await service.tick(missed)
    assert len(requests) == 1
    store.close()


@pytest.mark.parametrize("invalidate", ["disable", "close", "epoch", "replace"])
async def test_inflight_revocation_discards_result_and_never_reads_next_source(store, monkeypatch, invalidate):
    tasks = runtime(store)
    identity = root(tasks)
    service = GoalFollowups(tasks)
    started, finish = asyncio.Event(), asyncio.Event()
    requests = []

    async def status(request, args):
        assert request.goal == "" and request.receipts == () and request.approval is None
        requests.append("live_status")
        started.set()
        await finish.wait()
        return {"state": "stopped"}

    async def forbidden(*args, **kwargs):
        pytest.fail("已停用的授权不得再读取其他来源")

    tasks.register("live_status", Tool("status", StrictModel, status))
    monkeypatch.setattr(goal_followups, "fetch_excerpt", forbidden)
    start = stamp("2026-11-18T08:59:00+08:00")
    service.configure(identity, schedule(tasks, states=["live_status"]), start)
    reading = asyncio.create_task(service.tick(start + 60))
    await asyncio.wait_for(started.wait(), 2)
    if invalidate == "close":
        tasks.workspace.close(identity, tasks.executable)
    elif invalidate == "disable":
        service.disable(identity)
    elif invalidate == "epoch":
        store.set("account", "new")
        tasks.scope()
        store.set("account", "")
    else:
        service.configure(identity, schedule(tasks, states=["live_status"], pages=[], local_time="12:00"), start + 61)
    finish.set()
    await reading
    await service.tick(start + 62)
    assert requests == ["live_status"] and len(tasks.workspace.runs(identity)) == 1
    assert service.get(identity)["enabled"] == (invalidate == "replace")


def test_local_weekly_time_skips_nonexistent_slot_and_does_not_repeat_fold(store):
    tasks = runtime(store)
    weekly = schedule(tasks, cadence="weekly", weekday=6, timezone="America/New_York", local_time="02:30")
    assert weekly.slot(stamp("2026-03-07T12:00:00-05:00"), future=True) == stamp("2026-03-15T02:30:00-04:00")
    folded = schedule(tasks, cadence="weekly", weekday=6, timezone="America/New_York", local_time="01:30")
    assert folded.slot(stamp("2026-11-01T01:35:00-05:00"), future=False) == stamp("2026-11-01T01:30:00-04:00")
    assert folded.slot(stamp("2026-11-01T01:35:00-04:00"), future=True) == stamp("2026-11-08T01:30:00-05:00")


async def test_only_explicit_authenticated_grant_can_start_a_followup(store):
    tasks = runtime(store)
    identity = root(tasks)
    app = FastAPI()
    authorized = False

    def admin():
        if not authorized:
            raise HTTPException(401)

    register_task_routes(app, tasks, admin)
    path = f"/api/v1/agent/tasks/{identity}/goal/followup"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        grant = schedule(tasks).model_dump()
        assert (await client.put(path, json=grant)).status_code == 401
        authorized = True
        assert (await client.get(path)).json()["schedule"] is None
        for invalid in ({"states": ["live_handoff"]}, {"states": ["game_action"]}, {"shell": "not-a-tool"},
                        {"local_time": ""}, {"weekday": 2}, {"timezone": "missing"}, {"pages": []}):
            assert (await client.put(path, json=grant | invalid)).status_code == 422
        assert (await client.put(path, json=grant)).json()["enabled"]
        store.set("account", "other")
        assert (await client.put(path, json=grant)).status_code == 409
        assert not (await client.get(path)).json()["enabled"]
        assert not (await client.delete(path)).json()["enabled"]


async def test_existing_worker_ticks_without_consulting_chat_or_planner(store):
    tasks = runtime(store)
    identity = root(tasks)
    done = asyncio.Event()

    async def game(request, args):
        assert request.goal == "" and not request.receipts
        done.set()
        return {"simulated": True, "state": {"summary": "游戏进行中"}}

    tasks.register("game_status", Tool("模拟状态", StrictModel, game))
    register_task_routes(FastAPI(), tasks, lambda: None)
    tasks.followups.configure(identity, schedule(tasks, pages=[], states=["game_status"]), 0)
    tasks.start()
    try:
        await asyncio.wait_for(done.wait(), 3)
        child, = [run for run in tasks.workspace.runs(identity) if run["id"] != identity]
        assert child["status"] == "completed"
        assert "游戏进行中" in tasks.workspace.latest(child["id"])["body"]
    finally:
        await tasks.close()


async def test_attention_compares_last_periodic_receipts_for_this_goal(store, monkeypatch):
    tasks = runtime(store)
    service = GoalFollowups(tasks)
    identity, other_goal = root(tasks), root(tasks)
    day = 86400
    now = stamp("2026-11-18T09:00:00+08:00")
    excerpt = "第一版"
    pages = ["https://example.org/one", "https://example.org/two"]
    checks = count()

    async def read(page, *, exact_source):
        if not excerpt:
            raise ValueError("读取失败")
        return {"url": page, "excerpt": excerpt, "checked_at": next(checks)}

    async def activity(request, args):
        return {"date": str(next(checks)), "events": []}

    tasks.register("today_activity", Tool("今日运营", StrictModel, activity))
    monkeypatch.setattr(goal_followups, "fetch_excerpt", read)
    grant = schedule(tasks, states=["today_activity"], pages=pages)
    service.configure(identity, grant, now - 1)
    await service.tick(now)
    baseline = next(run["id"] for run in tasks.workspace.runs(identity) if run["id"] != identity)
    store.execute("UPDATE agent_tasks SET source_key=NULL WHERE id=?", (baseline,))
    service.configure(other_goal, grant, now)
    excerpt = "另一个目标的观测"
    await service.tick(now + day)
    await service.tick(now + day)
    service.disable(other_goal)
    other_ids = {run["id"] for run in tasks.workspace.runs(other_goal)}
    assert not other_ids.intersection(row["task_id"] for row in store.all("SELECT task_id FROM creative_attention"))
    manual = tasks.create(str(uuid4()), "周期跟进 · 手动交办", creative_goal_id=identity)
    assert tasks._save(manual, status="cancelled")
    service.configure(identity, schedule(tasks, states=["today_activity"], pages=list(reversed(pages))), now + day + 1)
    for offset, excerpt in enumerate(["另一个目标的观测", "", "", "已恢复", "已恢复"], start=2):
        await service.tick(now + offset * day)
    attention = store.all("""
        SELECT due,status FROM agent_tasks JOIN creative_attention ON task_id=id
        WHERE creative_goal_id=? ORDER BY due
    """, (identity,))
    assert attention == [{"due": now + day, "status": "completed"},
                         {"due": now + 3 * day, "status": "failed"},
                         {"due": now + 5 * day, "status": "completed"}]


async def test_failed_attention_write_rolls_back_receipt_delivery_and_cursor(store, monkeypatch):
    tasks = runtime(store)
    service = GoalFollowups(tasks)
    identity = root(tasks)
    start = stamp("2026-11-18T09:00:00+08:00")
    excerpt = "初始观测"

    async def read(page, *, exact_source):
        return {"url": page, "excerpt": excerpt}

    monkeypatch.setattr(goal_followups, "fetch_excerpt", read)
    service.configure(identity, schedule(tasks), start - 1)
    await service.tick(start)
    due = service.get(identity)["next_due"]
    excerpt = "有变化"
    with monkeypatch.context() as patch:
        def reject(db, task_id, updated):
            assert db.in_transaction
            raise RuntimeError("attention fixture")

        patch.setattr(tasks.workspace, "notify", reject)
        with pytest.raises(RuntimeError, match="attention fixture"):
            await service.tick(due)
    assert service.get(identity)["next_due"] == due and len(tasks.workspace.runs(identity)) == 2
    assert len(store.all("SELECT task_id FROM creative_editions")) == 1
    await service.tick(due)
    await service.tick(due)
    assert len(store.all("SELECT task_id FROM creative_attention")) == 1


async def test_exact_page_does_not_read_substitutions_or_redirect_targets(monkeypatch):
    urls = []
    client = httpx.AsyncClient

    def redirected(request):
        urls.append((request.headers["host"], request.url.path))
        return httpx.Response(302, headers={"location": "https://example.org/unapproved"})

    async def public(url):
        return url.host, "93.184.215.14"

    monkeypatch.setattr(web_fetch, "public_https_address", public)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **options: client(transport=httpx.MockTransport(redirected), **options))
    with pytest.raises(ValueError, match="重定向"):
        await web_fetch.fetch_excerpt("https://github.com/example/repo", exact_source=True)
    assert urls == [("github.com", "/example/repo")]


async def test_goal_followup_routes_task_report_to_origin_session_and_respects_rollback(store, monkeypatch):
    from tuber_studio.agent.goals.models import GoalCreate
    from tuber_studio.agent.goals.store import AlwaysOnGoalStore
    from tuber_studio.agent.heartbeat.owner_contact import (
        ContactChannelTarget,
        ContactDeliveryOutcome,
        OwnerContactService,
    )

    class _DummyRuntime:
        def __init__(self, st, tks):
            self.store = st
            self.tasks = tks
            self.character = {"id": "whale", "name": "Aqua", "version": 1}

    class _Bridge:
        def __init__(self):
            self.sent = []

        def query_owner_targets(self, *, account_id, character_id, owner_id):
            del account_id, character_id, owner_id
            return [
                ContactChannelTarget(channel="chat", platform="chat", session_id="chat-origin-1", owner_binding="chat_admin", available=True),
                ContactChannelTarget(channel="qq", platform="qq", session_id="qq-dm-1", owner_binding="qq-bind-1", available=True, preferred=True),
            ]

        def preferred_channel(self, *, account_id, character_id, owner_id):
            del account_id, character_id, owner_id
            return "qq"

        async def dispatch_contact(self, request, target):
            self.sent.append((target.channel, request.target_session_id, request.kind))
            return ContactDeliveryOutcome(status="delivered", external_message_id="ext-1", provider_receipt="rcpt-1")

        async def recheck_receipt(self, receipt, target):
            del target
            return ContactDeliveryOutcome(status=receipt.status)

    tasks = runtime(store)
    dummy_rt = _DummyRuntime(store, tasks)
    bridge = _Bridge()
    contact = OwnerContactService(dummy_rt, store, channel_bridge=bridge)
    contact.set_preferred_channel("qq")
    tasks.owner_contact = contact

    identity = root(tasks)
    service = GoalFollowups(tasks)
    start = stamp("2026-11-18T09:00:00+08:00")
    excerpt = "原始动态内容"

    async def read(page, *, exact_source):
        assert exact_source
        return {"url": page, "excerpt": excerpt}

    monkeypatch.setattr(goal_followups, "fetch_excerpt", read)
    service.configure(
        identity,
        schedule(tasks, origin_channel="chat", origin_session_id="chat-origin-1", owner_binding="chat_admin"),
        start - 1,
    )
    await service.tick(start)

    # Task report routes back to original chat session, NOT preferred QQ!
    reqs = contact.contact_store.list_requests(kind="task_report")
    assert len(reqs) == 1
    assert reqs[0].routing_mode == "origin_session"
    assert reqs[0].target_channel == "chat"
    assert reqs[0].target_session_id == "chat-origin-1"

    await contact.dispatch_request(reqs[0].id, now=start + 10)
    # Normal daily share goes to preferred QQ!
    await contact.send_daily_share(
        share_source="experience", reason="分享", summary="平时主动分享走QQ", dedup_key="qq-share-1", now=start + 20,
    )
    assert bridge.sent == [
        ("chat", "chat-origin-1", "task_report"),
        ("qq", "qq-dm-1", "daily_share"),
    ]

    # Rollback safety: if workspace.notify fails, ZERO new owner_contact_requests are persisted.
    due = service.get(identity)["next_due"]
    excerpt = "变化后的内容"
    with monkeypatch.context() as patch:
        def reject(db, task_id, updated):
            del db, task_id, updated
            raise RuntimeError("rollback-check")

        patch.setattr(tasks.workspace, "notify", reject)
        with pytest.raises(RuntimeError, match="rollback-check"):
            await service.tick(due)
    assert len(contact.contact_store.list_requests(kind="task_report")) == 1

    # AlwaysOnGoalStore commitment link & task origin projection.
    goal_store = AlwaysOnGoalStore(store)
    goal = goal_store.create_goal(
        GoalCreate(
            account_id="", character_id="whale", title="跟进周报进度",
            metadata={"origin_channel": "chat", "origin_session_id": "chat-origin-1", "commitment_id": "comm-42"},
        ),
        now=start,
    )
    origin = goal_store.goal_task_origin(goal)
    assert origin["origin_channel"] == "chat" and origin["origin_session_id"] == "chat-origin-1"
    linked = goal_store.list_goals_by_commitment("comm-42", account_id="", character_id="whale")
    assert [g.id for g in linked] == [goal.id]


async def test_goal_followup_external_report_privacy_and_authorization_gates(store, monkeypatch):
    from tuber_studio.agent.heartbeat.owner_contact import (
        ContactChannelTarget,
        ContactDeliveryOutcome,
        OwnerContactService,
    )
    from tuber_studio.agent.heartbeat.policy import HeartbeatPolicy

    class _PolicyHost:
        def __init__(self, enabled: bool = True):
            self.enabled = enabled

        def policy(self):
            return HeartbeatPolicy(proactive_contact_enabled=self.enabled, quiet_hours_start="", quiet_hours_end="")

    class _DummyRuntime:
        def __init__(self, st, tks, hb):
            self.store = st
            self.tasks = tks
            self.heartbeat = hb
            self.character = {"id": "whale", "name": "Aqua", "version": 1}

    class _Bridge:
        def __init__(self):
            self.targets = [
                ContactChannelTarget(channel="chat", platform="chat", session_id="chat-1", owner_binding="chat_admin", available=True),
                ContactChannelTarget(channel="qq", platform="qq", session_id="qq-dm-1", owner_binding="qq-valid-bind", available=True),
            ]
            self.sent = []

        def query_owner_targets(self, *, account_id, character_id, owner_id):
            del account_id, character_id, owner_id
            return list(self.targets)

        def preferred_channel(self, *, account_id, character_id, owner_id):
            del account_id, character_id, owner_id
            return "qq"

        async def dispatch_contact(self, request, target):
            self.sent.append((target.channel, request.summary))
            return ContactDeliveryOutcome(status="delivered", external_message_id="ext-1", provider_receipt="rcpt-1")

        async def recheck_receipt(self, receipt, target):
            del target
            return ContactDeliveryOutcome(status=receipt.status)

    tasks = runtime(store)
    hb_host = _PolicyHost(enabled=True)
    dummy_rt = _DummyRuntime(store, tasks, hb_host)
    bridge = _Bridge()
    contact = OwnerContactService(dummy_rt, store, heartbeat=hb_host, channel_bridge=bridge)
    tasks.owner_contact = contact
    service = GoalFollowups(tasks)
    start = stamp("2026-11-18T09:00:00+08:00")

    async def read(page, *, exact_source):
        assert exact_source
        return {"url": page, "excerpt": "绝密私聊原话 SESSDATA=secret-xyz https://private.example/leak"}

    monkeypatch.setattr(goal_followups, "fetch_excerpt", read)

    # 1. Unauthorized external channel (missing or mismatched owner_binding) -> NEVER enqueued / sent.
    g_unauth = root(tasks)
    service.configure(
        g_unauth,
        schedule(tasks, origin_channel="qq", origin_session_id="qq-dm-1", owner_binding=""),
        start - 1,
    )
    await service.tick(start)
    assert contact.contact_store.list_requests(kind="task_report") == []

    g_bad_bind = root(tasks)
    service.configure(
        g_bad_bind,
        schedule(tasks, origin_channel="qq", origin_session_id="qq-dm-1", owner_binding="wrong-bind"),
        start - 1,
    )
    await service.tick(start)
    assert contact.contact_store.list_requests(kind="task_report") == []

    # 2. Authorized external channel -> enqueues ONLY high-level progress summary (zero private leak!).
    g_auth = root(tasks)
    service.configure(
        g_auth,
        schedule(tasks, origin_channel="qq", origin_session_id="qq-dm-1", owner_binding="qq-valid-bind"),
        start - 1,
    )
    await service.tick(start)
    reqs = contact.contact_store.list_requests(kind="task_report")
    assert len(reqs) == 1
    assert reqs[0].target_channel == "qq"
    assert "绝密私聊原话" not in reqs[0].summary
    assert "SESSDATA" not in reqs[0].summary
    assert "private.example" not in reqs[0].summary
    assert "有新进展" in reqs[0].summary

    # 3. Default-off (proactive_contact_enabled=False) -> 0 new task_report requests.
    hb_host.enabled = False
    g_off = root(tasks)
    service.configure(
        g_off,
        schedule(tasks, origin_channel="qq", origin_session_id="qq-dm-1", owner_binding="qq-valid-bind"),
        start - 1,
    )
    await service.tick(start)
    assert len(contact.contact_store.list_requests(kind="task_report")) == 1

    # 4. Chat origin with record_chat_delivery attached -> avoids duplicate Chat task_report.
    hb_host.enabled = True
    chat_deliveries = []
    tasks.record_chat_delivery = lambda db, task, status, steps, created: chat_deliveries.append(task["id"])
    g_chat = root(tasks)
    service.configure(
        g_chat,
        schedule(tasks, origin_channel="chat", origin_session_id="chat-1", owner_binding="chat_admin"),
        start - 1,
    )
    await service.tick(start)
    assert len(chat_deliveries) == 1
    assert len(contact.contact_store.list_requests(kind="task_report")) == 1
