"""Real task scheduling and durable parent/child accounting, without external writes."""

import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import httpx
import pytest

from tuber_studio.agent.tasks.delegation import visible_steps
from tuber_studio.agent.tasks.runtime import TaskRuntime, Tool
from tuber_studio.agent.tasks.subagents import ChildSpec
from tuber_studio.app import create_app
from tuber_studio.core.meter import (
    GenerationBudgetExceeded,
    GenerationMeter,
    reserve_generation,
    settle_generation,
)
from tuber_studio.core.models import StrictModel
from tuber_studio.core.store import Store
from tuber_studio.infra.inference.api_providers import APIProvider
from tuber_studio.infra.inference.http_api import InferenceQueueBusy
from tuber_studio.infra.inference.responses_provider import FunctionCall, ResponseTurn
from tuber_studio.infra.web_client.fetch import WebFetchRequest

PARENT = {"model_calls": 8, "input_tokens": 1000, "output_tokens": 600}
CHILD = {"model_calls": 2, "input_tokens": 200, "output_tokens": 100}
URL = "https://example.com/paper"


def runtime(store, scope):
    task_runtime = TaskRuntime(store, lambda: scope, None)

    async def page(request, args):
        assert args.web_fetch == URL and URL in request.goal
        return {"url": URL, "title": "Original source", "excerpt": "Verified detail of the public source."}

    async def forbidden(request, args):
        pytest.fail("child called a tool outside its grant")

    task_runtime.register("web_page", Tool("Public page", WebFetchRequest, page, reusable=True, parallel_read=True,
                                           public_subagent_read=True))
    task_runtime.register("article_workspace", Tool("Private draft editor", StrictModel, forbidden))
    return task_runtime


def root(task_runtime, budget=PARENT):
    return task_runtime.create(str(uuid4()), "核对公开资料 " + URL, subagent_budget=budget,
                               delegation={"profile": "general_research", "read_tools": ["web_page"]})


def spec(budget=CHILD):
    return ChildSpec(goal="独立核对来源", budget=budget, read_tools=["web_page"])


def test_atomic_parent_allocation_and_idempotent_replay(tmp_path):
    path = tmp_path / "subagents.sqlite3"
    stores = [Store(path, []), Store(path, [])]
    tasks = [runtime(store, ["principal"]) for store in stores]
    parent = root(tasks[0], {"model_calls": 3, "input_tokens": 300, "output_tokens": 150})
    gate = Barrier(2)
    requests = [str(uuid4()), str(uuid4())]

    def attempt(index):
        snapshot = tasks[index].current(parent["id"])
        gate.wait(timeout=10)
        try:
            return tasks[index].subagents.create_batch(snapshot, [spec()], step_id=requests[index], manual=True)
        except (ValueError, GenerationBudgetExceeded):
            return None

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, range(2)))
        winner = next(index for index, value in enumerate(results) if value)
        assert sum(value is not None for value in results) == 1
        fresh = tasks[winner].current(parent["id"])
        budget = tasks[winner].subagents.snapshot(fresh)
        assert budget["reserved"] == CHILD and budget["available"]["model_calls"] == 1
        assert tasks[winner].subagents.create_batch(fresh, [spec()], step_id=requests[winner], manual=True) == results[winner]
        with pytest.raises((ValueError, GenerationBudgetExceeded)):
            tasks[0].subagents.create_batch(tasks[0].current(parent["id"]), [spec()], step_id=str(uuid4()))
        child = tasks[0].current(results[winner][0])
        with pytest.raises(PermissionError, match="嵌套"):
            tasks[0].subagents.create_batch(child, [spec()], step_id=str(uuid4()))
        assert not tasks[0].subagents.allows_tool(child, "article_workspace")
    finally:
        for store in stores:
            store.close()


@pytest.mark.parametrize("manual", [False, True])
async def test_parent_decides_subagent_and_receives_cited_results_and_actual_usage(tmp_path, manual):
    store = Store(tmp_path / "worker.sqlite3", [])
    tasks = runtime(store, ["principal"])
    parent = root(tasks)
    if manual:
        tasks.subagents.create_batch(parent, [spec()], step_id=str(uuid4()), manual=True)
    seen_parent_result = []
    child_requests = []

    async def respond(*, input, tools, **options):
        reservation = reserve_generation(60, 30, conservative_input=True)
        settle_generation(reservation, {"prompt_tokens": 40, "completion_tokens": 12})
        names = {tool["name"] for tool in tools}
        if "submit_subagent_result" in names:
            assert "article_workspace" not in names and "spawn_subagents" not in names
            child_requests.append(input)
            packet = json.loads(input[-1]["content"])
            if not packet["evidence"]:
                return ResponseTurn("child-one", (FunctionCall("web", "web_page", {"web_fetch": URL}),), "", {})
            return ResponseTurn("child-two", (FunctionCall("finish", "submit_subagent_result", {
                "summary": "核验到公开资料中的细节", "sources": list(packet["evidence"]),
                "conflicting_sources": [], "unresolved": ["其他版本尚未查证"],
            }),), "", {})
        serialized = json.dumps(input, ensure_ascii=False)
        if "其他版本尚未查证" in serialized:
            assert "Verified detail of the public source." in serialized
            seen_parent_result.append(input)
            return ResponseTurn("parent-finish", (FunctionCall("ask", "ask_owner", {"question": "是否继续核对其他版本？"}),), "", {})
        assert "spawn_subagents" in names
        return ResponseTurn("parent-start", (FunctionCall("spawn", "spawn_subagents", {"children": [spec().model_dump()]}),), "", {})

    released = []
    tasks.responses_client = lambda: respond
    tasks.subagents.release_context = lambda identity, scope, revision: released.append((identity, revision))
    tasks.start()
    try:
        async with asyncio.timeout(8):
            while tasks.current(parent["id"])["status"] not in {"needs_input", "failed", "completed"}:
                await asyncio.sleep(0.02)
        current = tasks.current(parent["id"])
        assert current["status"] == "needs_input", current
        assert len(child_requests) == 2 and len(seen_parent_result) == 1
        budget = tasks.subagents.snapshot(current)
        assert budget["reserved"] == {"model_calls": 0, "input_tokens": 0, "output_tokens": 0}
        calls = 3 if manual else 4
        assert budget["used"] == {"model_calls": calls, "input_tokens": calls * 40, "output_tokens": calls * 12}
        child, = budget["children"]
        assert child["status"] == "completed" and child["released"]
        assert released == [(child["id"], 1)]
        assert not store.one("SELECT 1 FROM creative_editions WHERE task_id=?", (child["id"],))
        assert not store.one("SELECT 1 FROM creative_attention WHERE task_id=?", (child["id"],))
        assert tasks.activity()[0]["id"] == parent["id"]
        assert tasks.subagents.parent_receipts(current)[0]["subagent_id"] == child["id"]
        request = store.one("SELECT * FROM agent_subagent_model_requests WHERE subject=?", (child["id"],))
        tasks.subagents.settle_request((child["id"], 1), request["id"], 2, 2)
        assert tasks.subagents.snapshot(current)["used"] == budget["used"]
        tasks.tools.pop("web_page")
        projected = [step for step in visible_steps(tasks, current) if step["tool"] == "spawn_subagents"]
        assert projected[0]["result"]["children"][0]["status"] == "unavailable"
        assert tasks.subagents.parent_receipts(current) == []
        assert current["steps"][0]["result"]["children"][0]["result"]["summary"]
    finally:
        await tasks.close()
        store.close()


async def test_pause_resume_late_settlement_and_reopen_retains_revisions(tmp_path):
    path = tmp_path / "recovery.sqlite3"
    store = Store(path, [])
    tasks = runtime(store, ["principal"])
    parent = root(tasks)
    child, = tasks.subagents.create_batch(parent, [spec()], step_id=str(uuid4()), manual=True)
    reservation = tasks.subagents.reserve_budget((child, 1), model_calls=1, input_tokens=60, output_tokens=50)
    paused = await tasks.control(parent["id"], 1, "pause")
    assert paused["status"] == "paused" and tasks.current(child)["status"] == "paused"
    await tasks.control(parent["id"], 1, "resume")
    assert tasks.current(child)["status"] == "queued"
    store.close()

    store = Store(path, [])
    restarted = runtime(store, ["principal"])
    try:
        assert restarted.subagents.snapshot(restarted.current(parent["id"]))["reserved"]["output_tokens"] == 50
        changed = await restarted.control(parent["id"], 1, "steer", "改用新的事实核验")
        assert changed["revision"] == 2
        assert restarted.current(child)["status"] == "cancelled"
        assert restarted.subagents.child(child)["released"] == 1
        with pytest.raises((ValueError, PermissionError)):
            restarted.subagents.reserve_budget((child, 1), model_calls=1, input_tokens=1, output_tokens=1)
        restarted.subagents.settle_request((child, 1), reservation, 30, 15)
        restarted.subagents.settle_request((child, 1), reservation, 30, 15)
        assert json.loads(restarted.subagents.child(child)["spent"]) == {"model_calls": 1, "input_tokens": 30, "output_tokens": 15}
        assert restarted.subagents.parent_receipts(changed) == [] and restarted.subagents.snapshot(changed) is None
    finally:
        store.close()


async def test_budget_and_subagents_api_preserves_manual_schedule_and_revokes_child_tools(settings):
    app = create_app(settings)
    tasks = app.state.runtime.tasks
    identity = str(uuid4())
    run_at = time.time() + 3600
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://studio.test",
                                     headers={"Authorization": "Bearer " + settings.admin_token}) as client:
            path = "/api/v1/agent/tasks/" + identity
            created = (await client.post("/api/v1/agent/tasks", json={"request_id": identity,
                "goal": "核对公开资料 " + URL, "run_at": run_at, "subagent_budget": PARENT})).raise_for_status().json()
            assert created["subagent_budget"]["caps"] == PARENT
            body = {"revision": 1, "request_id": str(uuid4()), "child": spec().model_dump()}
            parent = (await client.post(path + "/subagents", json=body)).raise_for_status().json()
            child, = parent["subagent_budget"]["children"]
            child_path = "/api/v1/agent/tasks/" + child["id"]
            assert child["status"] == "scheduled" and parent["status"] == "scheduled"
            assert tasks.current(child["id"])["due"] == run_at
            replay = (await client.post(path + "/subagents", json=body)).raise_for_status().json()
            assert replay["subagent_budget"]["children"] == parent["subagent_budget"]["children"]
            denied = await client.post(child_path + "/subagent-budget", json={"revision": 1, "budget": CHILD})
            assert denied.status_code == 409
            denied = await client.put(child_path + "/goal")
            assert denied.status_code == 409
            denied = await client.put(child_path + "/browser", json={"revision": 1, "version": 0, "sources": [URL]})
            assert denied.status_code in {404, 409}
            (await client.patch(path, json={"revision": 1, "action": "pause"})).raise_for_status()
            assert tasks.current(child["id"])["status"] == "paused"
            (await client.patch(path, json={"revision": 1, "action": "resume"})).raise_for_status()
            assert tasks.current(child["id"])["status"] == "scheduled" and tasks.current(child["id"])["due"] == run_at
            cancelled = (await client.patch(path, json={"revision": 1, "action": "cancel"})).raise_for_status().json()
            assert cancelled["earlier_subagents"][0]["status"] == "cancelled"
            assert cancelled["earlier_subagents"][0]["released"]
            child_detail = (await client.get(child_path)).raise_for_status().json()
            assert child_detail["parent_task"] == {"id": identity, "revision": 1}
    finally:
        app.state.store.close()


async def test_unadmitted_http_attempt_releases_family_charge_and_source_revocation_is_durable(settings, tmp_path):
    store = Store(tmp_path / "family.sqlite3", [])
    scope = ["principal"]
    tasks = runtime(store, scope)
    parent = root(tasks, PARENT | {"input_tokens": 300000})
    child_limit = CHILD | {"input_tokens": 150000}
    child, = tasks.subagents.create_batch(parent, [spec(child_limit)], step_id=str(uuid4()), manual=True)
    config = settings.data["omni"] | {"max_tokens": 64, "structured_output": "json_schema"}
    provider = APIProvider(config)
    await provider.client.aclose()
    requests = []

    def respond(request):
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "omni-default", "max_model_len": 131072}]})
        if request.url.path.endswith("/prompt_tokens"):
            return httpx.Response(200, json={"count": 4})
        requests.append(request)
        return httpx.Response(429, json={"error": {"code": "gateway_busy"}}, headers={"Retry-After": "999"})

    provider.client = httpx.AsyncClient(base_url="http://model/v1/", transport=httpx.MockTransport(respond))
    try:
        with GenerationMeter(tasks.subagents, (child, 1)), pytest.raises(InferenceQueueBusy):
            await provider.generate_json([{"role": "user", "content": "核对"}], {"type": "object"}, max_tokens=32)
        budget = tasks.subagents.snapshot(tasks.current(parent["id"]))
        assert len(requests) == 1 and budget["used"]["model_calls"] == 0
        assert budget["reserved"] == child_limit and budget["unconfirmed_usage"]["requests"] == 0
        scope[:] = ["another-principal"]
        tasks.subagents.invalidate_revoked(scope)
        scope[:] = ["principal"]
        assert tasks.current(child)["status"] == "cancelled" and tasks.subagents.child(child)["released"]
        assert tasks.subagents.snapshot(tasks.current(parent["id"]))["reserved"]["model_calls"] == 0
    finally:
        await provider.close()
        store.close()
