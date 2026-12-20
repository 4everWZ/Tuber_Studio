"""Durable business wakeups and owner reminder suppression have independent outcomes."""

import asyncio

from tuber_studio.agent.heartbeat import AgentEventBus, HeartbeatEvent, HeartbeatService
from tuber_studio.agent.heartbeat.state import HeartbeatStateStore


async def test_event_scope_revision_partial_failure_restart_and_bounded_history(runtime):
    state = HeartbeatStateStore(runtime.store)
    owner = ["oc", "a"]
    stable, retry = [], []
    unavailable = True

    def make_bus():
        bus = AgentEventBus(state_store=state, scope_getter=lambda: tuple(owner), max_history=10)
        bus.subscribe("*", good, consumer_id="stable")
        bus.subscribe("custom", flaky, consumer_id="retry")
        return bus

    async def good(event):
        stable.append((owner[1], event.payload["seq"]))
        await asyncio.sleep(0)

    async def flaky(event):
        if unavailable:
            raise RuntimeError()
        retry.append((owner[1], event.payload["seq"]))

    first = HeartbeatEvent(kind="custom", source="fixture", event_id="same", dedup_key="topic",
                           title="signal", payload={"seq": 1})
    second = first.model_copy(update={"payload": {"seq": 2}})
    bus = make_bus()
    assert (await bus.publish(first)).handler_errors == ["RuntimeError"]
    assert (await bus.publish(second)).reason == "cooldown"
    owner[1] = "b"
    assert (await bus.publish(first)).accepted
    assert len(bus.recent_events()) == 1
    assert stable == [("a", 1), ("a", 2), ("b", 1)]
    unavailable = False
    bus = make_bus()
    await bus.retry_pending()
    assert retry == [("b", 1)]
    owner[1] = "a"
    await bus.retry_pending()
    assert retry == [("b", 1), ("a", 1), ("a", 2)]
    await asyncio.gather(bus.publish(first), bus.publish(first))
    assert len(stable) == len(retry) == 3
    assert runtime.store.one("SELECT COUNT(*) AS n FROM agent_event_deliveries WHERE event IS NOT NULL")["n"] == 0
    for i in range(50):
        await bus.publish(first.model_copy(update={"dedup_key": str(i)}))
    assert bus.stats()["tracked_keys"] == bus.stats()["history_count"] == 10
    await bus.publish(first)
    assert len(stable) == len(retry) == 53


async def test_activity_route_awaits_async_subscribers_after_commit(runtime):
    service = HeartbeatService(runtime, runtime.store)
    seen = []

    async def consumer(event):
        await asyncio.sleep(0)
        seen.append(event.payload["source_key"])

    service.bus.subscribe("activity_pulse", consumer)
    await service.emit_activity_pulse({"kind": "like", "source_key": "like:1"})
    assert seen == ["like:1"]
