"""Offline round trips for a private room, autonomous decisions and scoped renders."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from tests.support.fake_bilibili import ControlledPlatform
from tuber_studio.app import create_app
from tuber_studio.core.resource_plugins import ResourceDesign
from tuber_studio.persona.home.ledger import HomeConflict
from tuber_studio.persona.home.models import HomeAction

ROOT = "/api/v1/persona/home"


def login(client, settings):
    client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()


def body(room, kind, target="lamp", **fields):
    return dict(character_id=room["character_id"], expected_revision=room["revision"],
                scope_token=room["scope_token"], operation_id=uuid4().hex, kind=kind, target=target, **fields)


def action(home, *args, **kwargs):
    return HomeAction(**body(home.view().model_dump(), *args, **kwargs))


def test_authenticated_scene_revocation_deltas_and_restart(settings):
    app = create_app(settings, adapter=ControlledPlatform())
    with TestClient(app) as client:
        assert client.get(ROOT).status_code == 401
        assert client.get(ROOT + "/scenes/live").status_code == 401
        login(client, settings)

        def room():
            return client.get(ROOT).raise_for_status().json()

        def post(data):
            return client.post(ROOT + "/actions", json=data).raise_for_status().json()

        gift = body(room(), "gift", story="私有纪念故事", slot="bedside")
        receipt = post(gift)
        item_id = receipt["item_id"]
        assert post(gift) == receipt
        assert client.post(ROOT + "/actions", json=gift | {"story": "改了"}).status_code == 409
        assert client.post(ROOT + "/actions", json=gift | {"operation_id": "other"}).status_code == 409
        assert client.get(f"{ROOT}/items/{item_id}").json()["story"] == gift["story"]
        assert len(room()["items"]) == 4
        post(body(room(), "place", item_id, slot="bedside"))
        assert client.get(ROOT + "/scenes/live").json()["items"] == []
        post(body(room(), "grant", item_id, grants=[{"purpose": "live"}, {"purpose": "video", "story": True}]))
        live = client.get(ROOT + "/scenes/live")
        assert live.headers["cache-control"] == "no-store"
        assert len(live.json()["items"]) == 1 and "私有" not in live.text and "号主" not in live.text
        assert "私有" in client.get(ROOT + "/scenes/video").text
        assert client.get(ROOT + "/scenes/dynamic").json()["items"] == []
        assert client.post(ROOT + "/scenes/verify", json=live.json()).status_code == 200
        post(body(room(), "grant", item_id))
        assert client.post(ROOT + "/scenes/verify", json=live.json()).status_code == 409
        post(body(room(), "undo", str(room()["undo_revision"])))
        assert client.get(f"{ROOT}/items/{item_id}").json()["slot"] == ""
        assert not client.get(f"{ROOT}/items/{item_id}").json()["grants"]
        for _ in range(12):
            post(body(room(), "light"))
        expected = room()
        assert app.state.store.one("SELECT revision FROM home_snapshots")["revision"] == 16
        client.cookies.clear()
        client.cookies.set("tuber_overlay", settings.overlay_token)
        assert client.get(ROOT + "/scenes/live").status_code == 200
        assert client.get(ROOT + "/scenes/video").status_code == 401
        assert client.post(ROOT + "/actions", json=gift).status_code == 401
    with TestClient(create_app(settings, adapter=ControlledPlatform())) as client:
        login(client, settings)
        loaded = client.get(ROOT).json()
        assert loaded["revision"] == expected["revision"] and loaded["items"] == expected["items"]


async def test_life_and_owner_resource_share_constraints_and_private_memory(settings, monkeypatch):
    app = create_app(settings, adapter=ControlledPlatform())
    rt = app.state.runtime
    home = rt.home
    calls = []

    async def choose(_, materials, *args, **kwargs):
        calls.append(materials)
        return {"slot": "bedside", "remember": True}

    def verify():
        return None

    try:
        view = home.view()
        cid = view.character_id
        assert await home.consider(rt.character, choose, verify=verify) is None
        home.execute(action(home, "suggest", slot="tea"), verify=verify)
        receipt = await home.consider(rt.character, choose, verify=verify)
        assert len(calls) == 1 and "床头柜" in receipt.summary
        assert home.view().items[0].slot == "bedside"
        assert rt.store.one("SELECT scope FROM memories WHERE source='home'")["scope"] == "owner"
        proposal = await rt.resources.design(
            "home_layout", cid, ResourceDesign(
                goal="固定台灯", fields=["lamp"], exact={"lamp": "窗台"}, request_id="room",
                expected_revision=str(receipt.revision),
            ), model=None, verify=verify,
        )
        assert home.view().revision == receipt.revision
        assert (await rt.resources.confirm(proposal.id, verify=verify)).status == "applied"
        assert home.view().items[0].slot == "window" and home.view().items[0].locked_until == 0
        with pytest.raises(HomeConflict):
            await home.consider(rt.character, choose, verify=verify, action=action(home, "consider"))
        assert len(calls) == 1
        home.execute(action(home, "unlock"), verify=verify)
        with pytest.raises(HomeConflict):
            home.execute(action(home, "place", slot="desk"), verify=verify)
        home.execute(action(home, "lock", slot="window", duration_minutes=1), verify=verify)
        from types import SimpleNamespace

        from tuber_studio.persona.home import service
        with monkeypatch.context() as patch:
            patch.setattr(service, "time", SimpleNamespace(time=lambda: 2100000000))
            assert home.view().items[0].locked_until is None

        async def revoked(*args, **kwargs):
            rt.plugins.set_enabled("resource", "home_layout", False)
            rt.plugins.set_enabled("resource", "home_layout", True)
            return {"slot": "tea"}

        with pytest.raises(HomeConflict):
            await home.consider(rt.character, revoked, verify=verify, action=action(home, "consider", "plant"))
        old = action(home, "light")
        other = rt.store.save_character(rt.store.character() | {"id": "home_test_second"})
        rt.store.activate(other["id"])
        assert home.view().revision == 0
        assert not home.public_scene(other["id"], "live").items
        with pytest.raises(HomeConflict):
            home.execute(old, verify=verify)
        rt.store.activate(cid)
        with pytest.raises(HomeConflict):
            home.execute(old, verify=verify)
        assert home.view().items[0].lit
        home.execute(action(home, "grant", grants=[{"purpose": "live"}]), verify=verify)
        scene = home.public_scene(cid, "live")
        assert scene.available
        registry = rt.plugins.get_registry("resource")
        plugin = registry.get("home_layout")
        with monkeypatch.context() as patch:
            patch.setattr(plugin, "asset", lambda _: 1 / 0)
            assert not home.public_scene(cid, "live").available
            assert next(h.status for h in registry.list_health() if h.plugin_id == plugin.meta.id) == "degraded"
        rt.plugins.set_enabled("resource", "home_layout", False)
        assert home.view().items and not home.public_scene(cid, "live").available
        with pytest.raises(HomeConflict):
            home.verify_scene(scene)
        home.execute(action(home, "grant"), verify=verify)
        assert not home.view().items[0].grants
    finally:
        app.state.store.close()
