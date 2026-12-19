"""Durable fault delivery without a health scan or private conversation access."""
import asyncio
from types import SimpleNamespace

import pytest

from tuber_studio.agent import fault_mail
from tuber_studio.operations.kernel.delivery_faults import DeliveryFaults


def make_runtime(store):
    scope = ["100", "oc", 1, None, "owner", 1]
    heartbeat = SimpleNamespace(
        policy=lambda: SimpleNamespace(enabled=True, surface_to_chat=True),
        _non_urgent_gate_reason=lambda *args, **kwargs: None,
        on_pulse=lambda pulse: None,
    )
    return SimpleNamespace(
        store=store, tasks=SimpleNamespace(identity=lambda: scope.copy()),
        operations=SimpleNamespace(policy=lambda: {"enabled": True, "emergency": False}),
        character={"id": "oc", "name": "测试角色"}, heartbeat=heartbeat,
    ), scope


async def test_mail_crash_recovery_no_repeat_and_isolated_scope(store, monkeypatch):
    runtime, scope = make_runtime(store)
    source = DeliveryFaults(store)
    mailbox = fault_mail.FaultMailbox(runtime, source)
    calls = []
    delivered = []

    async def decide(*args, **kwargs):
        calls.append(args[2])
        return fault_mail.Notice(target="chat", brief="私信收件一直没恢复，帮我看一下好吗？")

    monkeypatch.setattr(fault_mail, "generate_owner_command", decide)
    runtime.heartbeat._persist_pulse = lambda **kw: kw
    runtime.heartbeat.on_pulse = delivered.append
    source.intake(*scope[:2], failed=True)  # crash before notification
    identity = source.pending()[0]["id"]
    mailbox.start()
    await asyncio.gather(*mailbox.tasks.values())
    assert not source.pending() and not calls
    assert mailbox.view(identity)["mail"]["decision"] == "silent"
    for _ in range(4):
        source.intake(*scope[:2], failed=True)
    await asyncio.gather(*mailbox.tasks.values())
    assert len(calls) == len(delivered) == 1
    assert mailbox.view(identity)["mail"]["decision"] == "recorded"
    assert mailbox.recent() == [mailbox.view(identity)] and not mailbox.recent(before=identity)
    assert fault_mail.FaultLetter.model_validate(mailbox.recent()[0]).mail.read_at
    assert not ({"account_id", "character_id"} & mailbox.recent()[0].keys())
    assert set(calls[0]["letter"]) == {"reason", "stage", "state", "occurrences", "wake_at", "duration_seconds"}
    source.intake(*scope[:2], failed=False)
    await asyncio.gather(*mailbox.tasks.values())
    assert mailbox.view(identity)["state"] == "resolved"
    scope[1] = "other"
    assert mailbox.view(identity) is None and not mailbox.recent()
    scope[1], scope[0] = "oc", "other"
    assert mailbox.view(identity) is None
    await mailbox.close()
    mailbox.start()
    assert not mailbox.tasks and len(delivered) == 1
    await mailbox.close()


@pytest.mark.parametrize("change", ["revoked", "unknown", "recovered"])
async def test_one_private_channel_revalidated_at_delivery(store, monkeypatch, change):
    runtime, scope = make_runtime(store)
    source = DeliveryFaults(store)
    mail = fault_mail.FaultMailbox(runtime, source)
    targets = {"demo": ("binding", 1)}
    sent = []

    async def decide(*args, **kwargs):
        if change == "revoked":
            targets.clear()
        if change == "recovered":
            source.intake(*scope[:2], failed=False)
        return fault_mail.Notice(target="direct/demo", brief="收件有点问题。")

    async def send(*args):
        sent.append(args)
        raise TimeoutError

    monkeypatch.setattr(fault_mail, "generate_owner_command", decide)
    runtime.social = SimpleNamespace(notice_targets=lambda c: targets, notify_owner=send)
    mail.start()
    for _ in range(3):
        source.intake(*scope[:2], failed=True)
    await asyncio.gather(*mail.tasks.values())
    assert len(sent) == int(change == "unknown")
    identity = store.one("SELECT id FROM agent_fault_mail")["id"]
    if sent:
        assert mail.view(identity)["mail"]["decision"] == "uncertain"
    mail.receive(identity)
    assert not mail.tasks
    await mail.close()


async def test_startup_resumes_accepted_letter_but_never_claimed_send(store, monkeypatch):
    runtime, scope = make_runtime(store)
    source = DeliveryFaults(store)
    mail = fault_mail.FaultMailbox(runtime, source)
    for _ in range(3):
        source.intake(*scope[:2], failed=True)
    identity = source.pending()[0]["id"]
    monkeypatch.setattr(mail, "_schedule", lambda _: None)
    mail.receive(identity)
    assert not source.pending()
    assert mail.view(identity)["mail"]["read_at"] is None
    called = []

    async def decide(*args, **kwargs):
        called.append(args[2])
        return fault_mail.Notice(target="", brief="")

    monkeypatch.setattr(fault_mail, "generate_owner_command", decide)
    resumed = fault_mail.FaultMailbox(runtime, source)
    resumed.start()
    await asyncio.gather(*resumed.tasks.values())
    assert len(called) == 1
    await resumed.close()
    store.execute("UPDATE agent_fault_mail SET decision='sending',target='chat' WHERE id=?", (identity,))
    resumed.start()
    assert not resumed.tasks
    assert resumed.view(identity)["mail"]["decision"] == "uncertain"
    await resumed.close()
