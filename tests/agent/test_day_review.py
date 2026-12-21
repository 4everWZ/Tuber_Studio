"""Scope, privacy and recovery tests for an operating-day closeout."""
from contextlib import asynccontextmanager
from types import SimpleNamespace

from tuber_studio.agent import day_review
from tuber_studio.agent.observations.registry import ObservationPluginRegistry
from tuber_studio.agent.observations.system_evolution import SystemEvolutionPlugin
from tuber_studio.core.observations import ObservationContext
from tuber_studio.operations.channels.dynamics.dedup import filter_auto_dynamic_sources
from tuber_studio.operations.channels.dynamics.observation_sources import public_observation_sources
from tuber_studio.persona.memory.day_review import DayReviews, Reflection
from tuber_studio.persona.memory.observations import ObservationLedger, save_observation_policy


async def test_reflection_resume_and_revoke(store, monkeypatch):
    pref = {"enabled": True, "revision": 1}
    memory = SimpleNamespace(private_owner="studio", preference=lambda _: pref)
    reviews = DayReviews(store, memory)
    role = {"id": "oc", "version": 1, "name": "示例"}
    scope = ["100", "oc", 1]
    calls = []

    async def generate(*args, **kwargs):
        calls.append(args[2])
        return Reflection(thought="夜里终于挑好了一盏灯。", feeling="开心", next_idea="明天再看看")

    async def consider(character, model, *, verify):
        verify()
        calls.append("home")

    runtime = SimpleNamespace(
        world_state=SimpleNamespace(reviews=reviews), tasks=SimpleNamespace(identity=lambda: scope),
        character=role, operations=SimpleNamespace(policy=lambda: {"emergency": False}, accepting_work=True,
                                   autonomous_window_open=lambda: True),
        home=SimpleNamespace(consider=consider),
    )
    monkeypatch.setattr(day_review, "generate_owner_command", generate)
    period = dict(account_id="100", character_id="oc", character_version=1,
                  start_at=1704034800, end_at=1704038400, timezone="Asia/Taipei")
    with store.db:
        reviews.register(period)
        reviews.register(period)
    assert reviews.pending()[0]["day"] == "2023-12-31"
    worker = day_review.DayReviewWorker(runtime, lambda row: {"pending_replies": 1})
    worker.wake()
    worker.wake()
    await worker.worker
    assert len(calls) == 2 and calls[-1] == "home"
    assert not reviews.pending()
    assert not reviews.view("other", role) and not reviews.view("100", role | {"id": "other"})
    assert reviews.view("100", role)[0].reflection.feeling == "开心"
    with store.db:
        reviews.register(period)
        daytime = period | {"start_at": period["end_at"] + 1, "end_at": period["end_at"] + 3600}
        reviews.register(daytime)
        reviews.register(daytime | {"end_at": daytime["end_at"] + 60})
    worker.wake()
    await worker.worker
    with store.db:
        reviews.register(daytime | {"end_at": daytime["end_at"] + 7200})
    assert len(calls) == 4 and len(reviews.view("100", role)) == 2
    assert calls[2]["activity"]["earlier_intention"] == {"day": "2023-12-31", "idea": "明天再看看"}
    assert not reviews.pending()
    pref.update(enabled=False, revision=2)
    assert not reviews.view("100", role)
    pref.update(enabled=True, revision=3)
    assert not reviews.view("100", role)
    with store.db:
        reviews.register(period | {"end_at": period["end_at"] + 90000})
    pref.update(enabled=False, revision=4)
    worker.wake()
    await worker.worker
    assert not reviews.pending() and len(calls) == 4


async def test_day_review_waits_for_window_and_resumes_only_unfinished_home(store, monkeypatch):
    memory = SimpleNamespace(private_owner="studio", preference=lambda _: {"enabled": True, "revision": 1})
    reviews = DayReviews(store, memory)
    period = dict(account_id="100", character_id="oc", character_version=1,
                  start_at=1704034800, end_at=1704038400, timezone="Asia/Taipei")
    with store.db:
        reviews.register(period)
    role = {"id": "oc", "version": 1, "name": "示例"}
    window = {"open": False}
    operations = SimpleNamespace(policy=lambda: {"emergency": False}, accepting_work=False,
                                 autonomous_window_open=lambda: window["open"])
    calls = []

    async def generate(*args, **kwargs):
        kwargs["verify"]()
        if args[2].get("activity"):
            calls.append("review")
            window["open"] = False
        else:
            calls.append("home")
        return Reflection(thought="有一盏灯。", feeling="开心", next_idea="")

    async def consider(character, model, *, verify):
        await model("布置房间", {"item": "lamp"}, Reflection)
        verify()

    runtime = SimpleNamespace(world_state=SimpleNamespace(reviews=reviews),
                              tasks=SimpleNamespace(identity=lambda: ("100", "oc", 1)),
                              character=role, operations=operations,
                              home=SimpleNamespace(consider=consider))
    monkeypatch.setattr(day_review, "generate_owner_command", generate)
    worker = day_review.DayReviewWorker(runtime, lambda row: {"pending_replies": 0})
    worker.wake()
    window["open"] = True
    worker.wake()
    assert worker.worker is None and not calls and reviews.pending()
    operations.accepting_work = True
    worker.wake()
    await worker.worker
    assert calls == ["review"] and not reviews.pending()
    assert reviews.view("100", role)[0].status == "ready" and reviews.pending_home()
    worker.wake()
    assert worker.worker.done() and calls == ["review"]

    # Recreating the worker after a service restart retains the pending home choice.
    worker = day_review.DayReviewWorker(runtime, lambda row: {"pending_replies": 0})
    window["open"] = True
    worker.wake()
    await worker.worker
    worker.wake()
    assert calls == ["review", "home"] and not reviews.pending_home()


async def test_day_review_checks_window_again_after_generation_slot_wait(store):
    memory = SimpleNamespace(private_owner="studio", preference=lambda _: {"enabled": True, "revision": 1})
    reviews = DayReviews(store, memory)
    with store.db:
        reviews.register(dict(account_id="100", character_id="oc", character_version=1,
                             start_at=1704034800, end_at=1704038400, timezone="Asia/Taipei"))
    window = {"open": True}
    operations = SimpleNamespace(policy=lambda: {"emergency": False}, accepting_work=True,
                                 autonomous_window_open=lambda: window["open"])

    @asynccontextmanager
    async def generation_slot(_priority):
        window["open"] = False
        yield

    async def unexpected(*args, **kwargs):
        raise AssertionError("closed window reached the model")

    runtime = SimpleNamespace(world_state=SimpleNamespace(reviews=reviews),
                              tasks=SimpleNamespace(identity=lambda: ("100", "oc", 1)),
                              character={"id": "oc", "version": 1, "name": "示例"},
                              operations=operations, offline_generation=generation_slot,
                              operation_llm=SimpleNamespace(generate_json=unexpected))
    worker = day_review.DayReviewWorker(runtime, lambda row: {"pending_replies": 0})
    worker.wake()
    await worker.worker
    assert reviews.pending() and not reviews.pending_home()


async def test_upgrades_need_authorized_public_evidence(store):
    ledger = ObservationLedger(store)
    registry = ObservationPluginRegistry(store=store)
    plugins = SimpleNamespace(get_registry=lambda _: registry)
    raw = {"milestones": []}
    source = SystemEvolutionPlugin(ledger=ledger, runtime_snapshot_provider=lambda: raw)
    registry.register(source)
    context = ObservationContext(character_id="oc", account_id="100")
    assert not await source.collect(context)
    raw["milestones"] = ["milestone_home_room"]
    items = await source.collect(context)
    assert len(items) == 1
    ledger.record_many(items)

    def eligible(account="100"):
        candidates = public_observation_sources(store, character_id="oc", account_id=account, plugins=plugins)
        return filter_auto_dynamic_sources(candidates, consumed_ids=set())

    assert "床边" in eligible()[0]["text"]
    assert not eligible("other")
    save_observation_policy(store, {"system_evolution_enabled": False})
    assert not eligible()
    save_observation_policy(store, {"system_evolution_enabled": True})
    assert eligible()
    ledger.archive(items[0].id)
    assert not eligible()
