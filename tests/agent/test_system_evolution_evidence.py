"""Only observations supported by the current connection and provider may describe an upgrade."""

import asyncio
import json
from types import SimpleNamespace

from tuber_studio.agent.observations.system_evolution import SystemEvolutionPlugin
from tuber_studio.app.plugin_wiring import _runtime_snapshot
from tuber_studio.core.observations import ObservationContext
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
