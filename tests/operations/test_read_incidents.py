"""Recover read pressure without blocking unrelated work or multiplying automatic DM pulls."""

import asyncio

import pytest

from tests.support.operations_helpers import browsing as browsing
from tuber_studio.core.errors import PlatformReadError, SendLimitReached
from tuber_studio.operations.kernel.read_gate import PlatformReadGate


def test_restriction_cooldown_saturates_before_float_overflow():
    gate = PlatformReadGate()
    for i in range(1500):
        state = gate.record_restriction(PlatformReadError.restricted(412), account_id="100", now=1000 + i)
    assert state["strikes"] == 1500 and state["cooldown_seconds"] == 900
    gate.record_success(pipeline="discovery", account_id="100", now=state["until"] + 1)
    assert gate.record_restriction(PlatformReadError.restricted(429), account_id="100")["strikes"] == 1


async def test_failed_inbox_endpoint_waits_without_starving_other_sources_or_reconciliation(monkeypatch):
    gate = PlatformReadGate()
    now = [1200]
    monkeypatch.setattr("time.time", lambda: now[0])
    calls = []

    async def restricted():
        calls.append(True)
        raise PlatformReadError.restricted(412)

    async def independent():
        return "available"

    async def local_pause():
        raise SendLimitReached("已有间隔", now[0] + 1)

    with pytest.raises(PlatformReadError):
        await gate.read(restricted, pipeline="inbox", account_id="100")
    for _ in range(5):
        with pytest.raises(SendLimitReached):
            await gate.read(restricted, pipeline="inbox", account_id="100")
    with pytest.raises(SendLimitReached):
        await gate.read(local_pause, pipeline="inbox", account_id="100")
    assert len(calls) == 1 and gate.discovery_backoff("100")["strikes"] == 1
    assert await gate.read(independent, pipeline="inbox", account_id="100") == "available"
    with pytest.raises(PlatformReadError):
        await gate.read(restricted, pipeline="inbox", account_id="200")
    with pytest.raises(PlatformReadError):
        await gate.read(restricted, pipeline="inbox", account_id="100", reconciliation=True)
    now[0] += 901
    with pytest.raises(PlatformReadError):
        await gate.read(restricted, pipeline="inbox", account_id="100")
    assert len(calls) == 4


async def test_rechecking_same_binding_does_not_invalidate_active_turn(browsing, monkeypatch):
    await browsing.set_enabled(True)
    entered, release = asyncio.Event(), asyncio.Event()
    row = dict(preview=False, account_id=browsing.account, character_id=browsing.runtime.character["id"],
               character_version=browsing.runtime.character["version"], epoch=browsing.operations.policy()["epoch"],
               config={"interaction_only": True})

    async def pause():
        entered.set()
        await release.wait()

    monkeypatch.setattr(browsing, "check_browsing_model", pause)
    task = asyncio.create_task(browsing.preflight(for_automation=True))
    try:
        await entered.wait()
        browsing._check_round(row)
        browsing.bilibili_account.credentials["csrf"] = "changed"
        with pytest.raises(ValueError, match="凭证"):
            browsing._check_round(row)
    finally:
        release.set()
        await task
    assert browsing.ready_signature is None and browsing.blockers


async def test_message_poller_owns_automatic_reads_while_running(browsing, monkeypatch):
    svc = browsing.messages
    await browsing.set_enabled(True)
    await svc.configure({"enabled": True, "auto_poll": True})
    calls = []

    async def sync(*, automatic):
        calls.append(automatic)
        return {"imported": 0}

    monkeypatch.setattr(svc, "sync", sync)
    await svc.open()
    try:
        await asyncio.sleep(0)
        await browsing.inbox_runner.dm_bridge.sync_once()
        await browsing.inbox_runner.dm_bridge.sync_once()
        assert calls == [True]
    finally:
        await svc.close()
