"""Replay real gift admission, action receipts and state transitions without platform writes."""
from __future__ import annotations

import asyncio

import pytest

from tuber_studio.core.live_plugins import (
    GiftCatalogConfig,
    GiftSemanticRule,
    PluginActionSpec,
    PluginManifest,
)
from tuber_studio.core.models import Event
from tuber_studio.live.facade import live_facade
from tuber_studio.live.plugins.builtin_capabilities import AmbientChatPlugin


class FixtureAction(AmbientChatPlugin):
    manifest = PluginManifest(id="fixture_effect", name="测试互动效果", category="capability",
                              exclusive_slots=["none"], default_enabled=True, can_rotate=False,
                              actions=[PluginActionSpec(action="perform", label="执行")])

    def __init__(self):
        self.mode = "success"
        self.calls = 0
        self.effects = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def execute_action(self, host, action, params=None):
        self.calls += 1
        if params and params.get("gift_name"):
            claimed = host.store.one("SELECT id,status FROM events WHERE session_id=? ORDER BY id DESC LIMIT 1", (host.session_id,))
            assert claimed and claimed["status"] == "processing_gift"
        if self.mode == "slow":
            self.started.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled.set()
                raise
        if self.mode == "noop":
            return {"changed": False, "summary": "未改变"}
        if self.mode == "failure":
            return {"status": "failed", "error": "测试动作失败"}
        self.effects += 1
        return {"changed": True, "status": "applied", "summary": "测试互动完成"}


def gift(ident):
    return Event(type="gift", platform="mock", room_id="room", event_id=ident,
                 display_name="观众", metadata={"gift_name": "互动礼物", "price": 10})


def context(store, result):
    return store.event(result["id"])["payload"]["metadata"]["gift_context"]


@pytest.mark.asyncio
async def test_gift_action_once_fail_noop_and_state_scope(runtime, store):
    plugin = FixtureAction()
    runtime.live.plugin_registry.register(plugin)
    facade = live_facade(runtime)
    facade.save_gift_catalog(GiftCatalogConfig(rules=[GiftSemanticRule(
        id="fixture", gift_names=["互动礼物"], meaning="观众参与互动", effect_kind="plugin_action",
        target_plugin_id=plugin.manifest.id, action="perform",
    )]), scope="persistent")
    await runtime.control("start")
    async with runtime.generation_lock:
        accepted = await runtime.submit(gift("gift-ok"))
        actual = context(store, accepted)
        assert actual["executed"] and actual["effect_result"]["_receipt_id"] and plugin.effects == 1
        again = await runtime.submit(gift("gift-ok"))
        assert again["status"] == "duplicate" and plugin.effects == 1
        plugin.mode = "noop"
        no_change = context(store, await runtime.submit(gift("gift-noop")))
        assert not no_change["executed"] and "_receipt_id" not in no_change["effect_result"]
        plugin.mode = "failure"
        failed = context(store, await runtime.submit(gift("gift-failed")))
        assert not failed["executed"] and failed["effect_result"]["error"] == "测试动作失败"
        assert "_receipt_id" not in failed["effect_result"]
        await runtime.control("pause")
        before = plugin.calls
        paused = context(store, await runtime.submit(gift("gift-paused")))
        assert not paused["executed"] and plugin.calls == before
        assert runtime.live.presence.gift_leaderboard()["total_events"] >= 1
    await runtime.control("resume")
    plugin.mode = "slow"
    pending = asyncio.create_task(runtime.submit(gift("gift-pending")))
    await asyncio.wait_for(plugin.started.wait(), timeout=3)
    old_session = runtime.live.session_id
    await runtime.control("stop")
    await runtime.control("start")
    assert runtime.live.session_id != old_session
    aborted = await asyncio.wait_for(pending, timeout=3)
    assert plugin.cancelled.is_set() and plugin.effects == 1
    assert not context(store, aborted)["executed"]
    assert context(store, aborted)["effect_result"]["status"] == "unconfirmed"
    assert (await runtime.submit(gift("gift-pending")))["status"] == "duplicate"
    # A genuine new-domain action in the new session can use the same request ID;
    # the registry idempotency cache cannot leak the old session's result.
    plugin.mode = "success"
    receipt1 = await facade.execute_plugin_action(plugin.manifest.id, "perform", request_id="same-request")
    receipt2 = await facade.execute_plugin_action(plugin.manifest.id, "perform", request_id="same-request")
    assert receipt1 == receipt2 and plugin.effects == 2
    await runtime.control("stop")
    await runtime.control("start")
    receipt3 = await facade.execute_plugin_action(plugin.manifest.id, "perform", request_id="same-request")
    assert receipt3["_receipt_id"] != receipt2["_receipt_id"] and plugin.effects == 3
