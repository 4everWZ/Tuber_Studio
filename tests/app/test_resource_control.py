"""Owner scope, replay safety and private outcome projection through real service wiring."""

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from tests.support.fake_bilibili import ControlledPlatform
from tuber_studio.agent.control.resources import ResourceConflict
from tuber_studio.app import create_app
from tuber_studio.core.plugins import PluginMeta
from tuber_studio.core.resource_plugins import ResourceDesign

ROOT = "/api/v1/control/resources"
PATH = "speaking_style"
CHANGE = "先说自己的看法，再决定是否举例。"


def app_for(settings):
    return create_app(settings, adapter=ControlledPlatform())


def login(client, settings):
    client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()


def edit(revision, **extra):
    return dict(request_id=uuid4().hex, expected_revision=revision, goal="收起客套话",
                fields=[PATH], exact={PATH: CHANGE}) | extra


def test_pending_survives_restart_confirmation_is_idempotent_and_private(settings):
    with TestClient(app_for(settings)) as client:
        assert client.get(ROOT).status_code == 401
        login(client, settings)
        cap = client.get(ROOT).json()[0]
        path = f"{ROOT}/{cap['id']}/{cap['resource_id']}"
        state = client.get(path)
        assert state.headers["cache-control"] == "no-store"
        revision = state.json()["snapshot"]["revision"]
        payload = edit(revision)
        result = client.post(path + "/design", json=payload).raise_for_status().json()
        assert client.post(path + "/design", json=payload).json() == result
        assert client.post(path + "/design", json=payload | {"goal": "目标变化"}).status_code == 400
        assert client.post(path + "/design", json=edit("old")).status_code == 409
        ref = f"{ROOT}/proposals/{result['id']}"
        assert result["status"] == "pending"
        assert not client.get(path).json()["history"]
    app = app_for(settings)
    with TestClient(app) as client:
        assert client.post(ref + "/confirm").status_code == 401
        login(client, settings)
        rt = app.state.runtime
        applied = client.post(ref + "/confirm").raise_for_status().json()
        assert applied["status"] == "applied"
        assert client.post(ref + "/confirm").json() == applied
        assert len(client.get(path).json()["history"]) == 1
        audit = rt.resources.audit.get_batch(applied["batch_id"])
        assert audit["max_risk_tier"] == "T1" and audit["request_id"] == result["id"]
        assert CHANGE not in str(audit) and payload["goal"] not in str(audit)
        account = rt.tasks.identity.binding()[0]
        char = rt.character
        world = rt.world_state
        private = world.owner_context(char, account)
        assert payload["goal"] in private.context and "尚无号主效果反馈" in private.context
        feedback = "短句有用，但举例还偏多"
        client.post(ref + "/feedback", json={"text": feedback}).raise_for_status()
        assert feedback in world.owner_context(char, account).context
        assert feedback not in world.owner_context(char, "other").context
        assert feedback not in world.owner_context(char, account, temporary=True).context
        assert feedback not in str(world.social_context(char, account, "qq", "1", channel="group"))
        with pytest.raises(ValueError):
            world.validate_owner(private.audit, char)
        rt.daily_memory.set_preference(rt.tasks.identity.binding()[:3], False)
        assert feedback not in world.owner_context(char, account).context
        assert client.get(ref + "/detail").json()["feedback"] == feedback


@pytest.fixture
def authority(settings):
    app = app_for(settings)
    service = app.state.runtime.resources
    cap = service.catalog()[0]
    target = cap.id, cap.resource_id
    revision = service.state(*target).snapshot.revision
    try:
        yield service, target, revision
    finally:
        app.state.store.close()


def allow():
    pass


async def submit(service, target, revision, **extra):
    return await service.design(*target, ResourceDesign(**edit(revision, **extra)), verify=allow, model=None)


@pytest.mark.parametrize("domain", ["skill", "resource", "account", "character", "config"])
async def test_revoke_and_restore_does_not_revive_a_grant(authority, domain):
    svc, target, revision = authority
    item = await submit(*authority)
    rt = svc.runtime
    plugin = svc.command_id if domain == "skill" else target[0]
    if domain in ("account", "character"):
        key = "active_character" if domain == "character" else "browsing_discovery_account"
        original = rt.store.get(key)
        rt.store.set(key, "other" if domain == "character" else {"account_id": "alternate"})
        rt.store.set(key, original)
    elif domain == "config":
        for config in ({"example": True}, {}):
            rt.plugins.set_config("resource", plugin, config)
    else:
        rt.plugins.set_enabled(domain, plugin, False)
        rt.plugins.set_enabled(domain, plugin, True)
    assert (await svc.confirm(item.id, verify=allow)).status == "conflict"
    assert svc.state(*target).snapshot.revision == revision


async def test_impact_rechecked_and_duplicate_confirmation_only_writes_once(authority, monkeypatch):
    svc, target, revision = authority
    item = await submit(*authority)
    with monkeypatch.context() as patch:
        patch.setattr(svc.runtime.store, "character_operations_bound", lambda _: True)
        assert (await svc.confirm(item.id, verify=allow)).status == "conflict"
    assert svc.state(*target).snapshot.revision == revision
    first = await submit(*authority)
    second = await submit(*authority, exact={PATH: "其他方案"})
    outcomes = await asyncio.gather(*(svc.confirm(p.id, verify=allow) for p in (first, first, second)))
    assert outcomes[0] == outcomes[1] and outcomes[0].batch_id
    assert outcomes[-1].status == "conflict" and len(svc.state(*target).history) == 1


async def test_expired_cancelled_and_stale_owner_never_commit(authority, monkeypatch):
    svc, target, revision = authority
    gone = await submit(*authority)
    svc.cancel(gone.id, verify=allow)
    assert (await svc.confirm(gone.id, verify=allow)).status == "cancelled"
    item = await submit(*authority)
    with monkeypatch.context() as patch:
        patch.setattr("tuber_studio.agent.control.resources.time", SimpleNamespace(time=lambda: item.expires_at))
        assert (await svc.confirm(item.id, verify=allow)).status == "expired"

    def deny():
        raise PermissionError("撤权")

    revoked = await submit(*authority)
    with pytest.raises(PermissionError):
        await svc.confirm(revoked.id, verify=deny)
    with monkeypatch.context() as patch:
        patch.setattr(svc.identity, "principal", "other")
        with pytest.raises(ValueError):
            svc.get(revoked.id)
    assert not svc.state(*target).history


async def test_plugin_outage_and_scope_change_while_model_runs(authority):
    svc, target, revision = authority
    bad = SimpleNamespace(meta=PluginMeta(id="broken", domain="resource", name="故障测试"))
    svc.registry.register(bad)
    assert {cap.id for cap in svc.catalog()} == {target[0], "home_layout"}
    assert any(h.plugin_id == "broken" and h.status == "degraded" for h in svc.registry.list_health())

    async def delayed(_, content, *args, **kwargs):
        assert list(content["current"]) == [PATH]
        assert "owner_address" not in json.dumps(content)
        svc.registry.set_enabled(target[0], False)
        svc.registry.set_enabled(target[0], True)
        return {"rationale": "少用客套", "edits": [{"path": PATH, "value": CHANGE}]}

    with pytest.raises(ResourceConflict):
        await svc.design(*target, ResourceDesign(**edit(revision, exact={})), verify=allow, model=delayed)
    assert not svc.state(*target).proposals


async def test_recover_receipt_after_crash_between_domain_commit_and_ack(authority, monkeypatch):
    svc, target, _ = authority
    item = await submit(*authority)
    with monkeypatch.context() as patch:
        def interrupted(*args, **kwargs):
            raise RuntimeError("interrupted")

        patch.setattr(svc, "_applied", interrupted)
        with pytest.raises(RuntimeError, match="interrupted"):
            await svc.confirm(item.id, verify=allow)
    recovered = await svc.confirm(item.id, verify=allow)
    assert recovered.status == "applied" and svc.audit.get_batch(recovered.batch_id)["request_id"] == item.id
    assert len(svc.state(*target).history) == 1


async def test_failure_after_domain_write_is_reconciled_before_audit(authority, monkeypatch):
    svc, target, _ = authority
    item = await submit(*authority)
    editor = svc.registry.get(target[0])
    original = editor.apply

    async def delayed(*args, **kwargs):
        await original(*args, **kwargs)
        assert svc.get(item.id).status == "pending"
        with pytest.raises(ResourceConflict):
            svc.cancel(item.id, verify=allow)
        raise RuntimeError("refresh offline")

    monkeypatch.setattr(editor, "apply", delayed)
    confirmed = await svc.confirm(item.id, verify=allow)
    assert confirmed.status == "applied"
    assert svc.audit.get_batch(confirmed.batch_id)["status"] == "applied"
    assert len(svc.state(*target).history) == 1
    assert any(h.plugin_id == target[0] and h.status == "degraded" for h in svc.registry.list_health())
