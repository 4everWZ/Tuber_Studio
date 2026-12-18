"""Only observations supported by the current connection and provider may describe an upgrade."""

import asyncio
import json
from types import SimpleNamespace

import httpx
from fastapi.testclient import TestClient

from tests.support.fake_bilibili import ControlledPlatform
from tuber_studio.agent.observations.registry import ObservationPluginRegistry, observe_capabilities
from tuber_studio.agent.observations.system_evolution import SystemEvolutionPlugin
from tuber_studio.app import create_app
from tuber_studio.app.plugin_wiring import _runtime_snapshot
from tuber_studio.core.observations import ObservationContext, OwnerExperience
from tuber_studio.core.plugins import PluginHub
from tuber_studio.persona.memory.observations import ObservationLedger


def _provider(name, **state):
    return SimpleNamespace(config={"model": name}, **state)


def _runtime():
    settings = SimpleNamespace(data={"omni": {"model": "original", "responses_model": "text-original"}})
    return SimpleNamespace(
        settings=settings, llm=_provider("original"), chat_llm=_provider("text-original"),
        connection_probe=asyncio.get_running_loop().create_future(),
    )


def _observe(runtime, ledger):
    return SystemEvolutionPlugin(
        ledger=ledger, settings=runtime.settings, runtime_snapshot_provider=lambda: _runtime_snapshot(runtime)
    )


async def test_model_configuration_probe_generation_and_restore_have_separate_evidence(store):
    runtime = _runtime()
    ctx = ObservationContext(character_id="whale", account_id="acct")
    ledger = ObservationLedger(store)
    plugin = _observe(runtime, ledger)
    assert await plugin.collect(ctx) == []
    private = "https://example.com/operator-only/internal"
    runtime.settings.data["omni"]["model"] = private
    runtime.llm = _provider(private)
    changed, = await plugin.collect(ctx)
    assert changed.evidence["configuration"] == "changed" and changed.scope == "public"
    assert "reachable" not in changed.evidence and "generated" not in changed.evidence
    assert "顺畅" not in changed.plain_fact
    assert not runtime.connection_probe.done()
    runtime.connection_probe.set_result({"available": False, "error": "private-error"})
    failed, = await plugin.collect(ctx)
    assert failed.scope == "owner" and failed.evidence["reachable"] is False
    assert "试用" not in failed.title
    runtime.connection_probe = asyncio.get_running_loop().create_future()
    runtime.connection_probe.set_result({"available": True, "context_tokens": 123456})
    ready, = await plugin.collect(ctx)
    assert ready.evidence["reachable"] is True and "generated" not in ready.evidence
    assert ready.scope == "owner"

    runtime.llm.last_finish_reason = "length"
    runtime.llm.last_content_characters = 12
    runtime.llm.last_content = "private-output"
    runtime.llm.last_usage = {"prompt_tokens": 17}
    assert await plugin.collect(ctx) == []
    runtime.llm.last_finish_reason = "stop"
    generated, = await plugin.collect(ctx)
    assert generated.evidence["generated"] is True and generated.scope == "owner"
    assert "生成返回" in generated.plain_fact and "接话" not in generated.plain_fact
    assert await plugin.collect(ctx) == []

    # A fresh plugin must recognize a return to the prior setting without inheriting trial results.
    runtime = _runtime()
    plugin = _observe(runtime, ledger)
    restored, = await plugin.collect(ctx)
    assert restored.evidence["configuration"] == "restored" and restored.scope == "owner"
    assert "generated" not in restored.evidence and "reachable" not in restored.evidence
    runtime.settings.data["omni"]["model"] = private
    runtime.llm = _provider(private)
    again, = await plugin.collect(ctx)
    assert again.evidence["configuration"] == "restored"
    for item in [changed, failed, ready, generated, restored, again]:
        assert ledger.record(item)["inserted"]
    stored = json.dumps([ledger.get_evolution_snapshot("whale:acct"), store.all("SELECT * FROM observation_items")])
    for forbidden in ("operator-only", "original", "private-error", "private-output", "context_tokens"):
        assert forbidden not in stored


async def test_text_model_cannot_borrow_a_foreground_probe_or_a_stale_provider(store):
    runtime = _runtime()
    ledger = ObservationLedger(store)
    ledger.save_evolution_snapshot("whale:acct", {"model_display_name": "original"})
    ctx = ObservationContext(character_id="whale", account_id="acct")
    plugin = _observe(runtime, ledger)
    await plugin.collect(ctx)
    assert "model_display_name" not in ledger.get_evolution_snapshot("whale:acct")
    runtime.connection_probe.set_result({"available": True})
    runtime.settings.data["omni"]["responses_model"] = "text-replacement"
    completed = {"last_finish_reason": "stop", "last_usage": {"prompt_tokens": 1}, "last_content_characters": 10}
    runtime.chat_llm = _provider("text-original", **completed)
    changed, = await plugin.collect(ctx)
    assert changed.evidence["lane"] == "text"
    assert "reachable" not in changed.evidence and "generated" not in changed.evidence
    runtime.operation_llm = _provider("text-replacement", **completed)
    trial, = await plugin.collect(ctx)
    assert trial.scope == "owner" and trial.evidence["generated"] is True
    assert trial.evidence["lane"] == "text"
    assert await plugin.collect(ObservationContext(character_id="other", account_id="acct")) == []
    assert await plugin.collect(ObservationContext(character_id="whale", account_id="other")) == []


async def test_provider_transitions_project_only_active_epoch_evidence_and_isolate_reads(store):
    runtime = _runtime()
    who = {"character_id": "whale", "account_id": "100"}
    runtime.account = SimpleNamespace(display_account_id=lambda: "100")
    runtime.character = {"id": who["character_id"]}
    runtime.plugins = PluginHub()
    registry = ObservationPluginRegistry(store=store)
    runtime.plugins.register_registry("observation", registry)
    ledger = ObservationLedger(store)
    plugin = _observe(runtime, ledger)
    registry.register(plugin)

    def facts(**kwargs):
        return registry.owner_experiences(**(who | kwargs))

    observe_capabilities(runtime)
    assert facts() == []
    obsolete = runtime.connection_probe
    runtime.settings.data["omni"]["model"] = "private-next"
    runtime.llm = _provider("private-next")
    runtime.connection_probe = asyncio.get_running_loop().create_future()
    observe_capabilities(runtime)
    obsolete.set_result({"available": True})
    await asyncio.sleep(0)
    changed, = facts()
    assert changed["kind"] == "configuration" and "前台推理" in changed["fact"]
    assert "只确认了设置变化" in changed["fact"] and "速度未知" in changed["fact"]
    assert "private-next" not in str(changed) and "改善" not in str(changed)
    assert facts(character_id="other") == facts(account_id="other") == facts(account_id="") == []
    runtime.connection_probe.set_result({"available": False, "error": "private-error"})
    await asyncio.sleep(0)
    failed, original = facts()
    assert original["source_id"] == changed["source_id"] and "只确认" not in original["fact"]
    assert failed["kind"] == "probe" and "当前这套" in failed["fact"] and "没通过" in failed["fact"]
    assert "还没有成功生成" in failed["fact"]
    assert "private-" not in str(failed)
    runtime.llm.last_finish_reason = "stop"
    runtime.llm.last_content_characters = 42
    runtime.llm.last_usage = {"prompt_tokens": 37}
    registry.capture_capabilities(**who)
    trial, *past = facts()
    assert all("还没有成功生成" not in item["fact"] for item in past)
    assert "还没有拿同一道题" in trial["fact"]
    assert trial["kind"] == "trial" and "生成返回" in trial["fact"]
    assert len(ledger.query_public(**who)) == 1
    assert "private-" not in json.dumps(ledger.query_owner(**who))
    assert ledger.archive(trial["source_id"])
    assert "还没有成功生成" in facts()[0]["fact"]
    runtime.settings.data["omni"]["model"] = "original"
    runtime.llm = _provider("original")
    runtime.connection_probe = asyncio.get_running_loop().create_future()
    observe_capabilities(runtime)
    rollback, = facts()
    assert rollback["kind"] == "rollback" and "切回" in rollback["fact"]
    assert "刚撤回的那套没通过" in rollback["fact"] and "没有写谁决定" in rollback["fact"]
    assert ledger.archive(rollback["source_id"])
    assert facts() == []
    runtime.connection_probe.cancel()

    class FaultySource:
        meta = plugin.meta.model_copy(update={"id": "faulty_source", "capabilities": ["owner_experiences"]})

        def owner_experiences(self, ctx):
            raise RuntimeError("unavailable")

    class OtherSource:
        meta = plugin.meta.model_copy(update={"id": "other_source", "capabilities": ["owner_experiences"]})

        def owner_experiences(self, ctx):
            return [OwnerExperience(source_id=str(n), occurred_at=n, kind="trial", fact=f"完成了第 {n} 次。")
                    for n in range(20)]

    registry.register(FaultySource())
    registry.register(OtherSource())
    assert [item["source_id"] for item in facts(now=15)] == [str(n) for n in range(15, 7, -1)]
    assert next(h for h in registry.list_health() if h.plugin_id == "faulty_source").status == "degraded"
    store.set("persona_observation_policy", {"enabled": False})
    assert facts() == []


def test_verified_after_startup_provider_save_recheck_and_same_model_relocation(settings, monkeypatch):
    async def models(client, request, **kwargs):
        assert request.method == "GET" and request.url.path.endswith("/models")
        return httpx.Response(
            200, request=request, json={"data": [{"id": "private-model", "max_model_len": 8192}]},
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", models)
    platform = ControlledPlatform()
    app = create_app(settings, adapter=platform)
    runtime = app.state.runtime
    who = {"character_id": "whale", "account_id": platform.account}
    registry = runtime.plugins.get_registry("observation")
    url = "/api/v1/system/settings/providers"
    with TestClient(app, headers={"Authorization": f"Bearer {settings.admin_token}"}) as client:
        client.portal.call(runtime.account.account_id)
        assert registry.owner_experiences(**who) == []
        body = {
            "omni": {"base_url": "https://first.example/v1", "model": "private-model"},
            "credentials": {"omni": "unit-key"},
        }
        client.put(url, json=body).raise_for_status()
        client.portal.call(runtime.check_foreground_connection)
        recorded = registry.owner_experiences(**who)
        assert {item["kind"] for item in recorded} == {"probe", "configuration"}
        assert any("通过了" in item["fact"] for item in recorded)
        assert "private-model" not in str(recorded) and "unit-key" not in str(recorded)
        assert "first.example" not in str(runtime.observation_ledger.get_evolution_snapshot("whale:100"))
        body["omni"]["base_url"] = "https://second.example/v1"
        client.put(url, json=body).raise_for_status()
        client.portal.call(runtime.check_foreground_connection)
        current = registry.owner_experiences(**who)
        assert any("接入点" in item["fact"] for item in current)
        assert not {item["source_id"] for item in current}.intersection(item["source_id"] for item in recorded)
        assert client.put(url, json={"omni": {"base_url": "invalid"}}).status_code == 400
        assert registry.owner_experiences(**who) == current
        assert not platform.sent
