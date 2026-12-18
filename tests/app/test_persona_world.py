"""Studio scope, identity selection, observation isolation and authorization across entry points."""

from datetime import UTC, datetime

import httpx

from tests.support.fake_comment_assignment import Channel, bind_studio
from tuber_studio.agent.observations.business_calendar import BusinessCalendarPlugin
from tuber_studio.app import create_app
from tuber_studio.core.plugins import PluginMeta
from tuber_studio.persona.runtime.models import RelationshipState

WORLD = "/api/v1/persona/world-state"
SHARING = "/api/v1/persona/memory-sharing"


async def test_studio_scope_and_invalidated_grant(settings, monkeypatch):
    channel = Channel()
    app = create_app(settings, adapter=channel)
    runtime = app.state.runtime
    await runtime.open()
    bind_studio(app.state, channel, monkeypatch)
    card = runtime.character
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://studio.example") as client:
            for path in (WORLD, SHARING):
                assert (await client.get(path)).status_code == 401
            assert (await client.put(SHARING, json={"revision": "a", "grants": []})).status_code == 401
            client.headers["Authorization"] = "Bearer " + settings.admin_token
            db = runtime.store
            for i in range(18):
                key = db.ensure_user("bilibili", str(1000 + i), "同名")
                db.execute("INSERT INTO account_relations VALUES(?,?,?,?)", (
                    channel.account if i < 17 else "other", card["id"], key,
                    RelationshipState(axes={"friction": i / 100}).model_dump_json(),
                ))
            item = runtime.unified_memory.add_memory("号主给鱼缸贴了小黄花", character_id=card["id"])
            response = (await client.get(WORLD, params={"account_id": "other"})).raise_for_status()
            view = response.json()
            assert response.headers["cache-control"] == "no-store"
            assert view["account_id"] == channel.account
            assert "小黄花" not in response.text and runtime.daily_memory.private_owner not in response.text
            assert view["people"][0]["owner"]
            assert len(view["people"]) == 18
            for person in view["people"]:
                single = runtime.relationships.world_view(
                    card["id"], person["platform"], person["uid"], account_id=channel.account,
                    owner=person["owner"], character=card, private_owner=runtime.daily_memory.private_owner,
                )
                assert person["axes"] == single["axes"] and person["cues"] == single["cues"]
            selected = (await client.get(SHARING)).raise_for_status().json()
            body = {"revision": selected["revision"], "grants": [selected["recipients"][0] | {"memory_id": item["id"]}]}
            assert (await client.put(SHARING, json=body | {"account_id": "other"})).status_code == 422
            saved = (await client.put(SHARING, json=body)).raise_for_status().json()
            assert saved["grants"] == body["grants"]
            assert (await client.put(SHARING, json=body)).status_code == 409

            async def switch():
                channel.account = "101"
                return channel.account

            monkeypatch.setattr(runtime.account, "account_id", switch)
            stale = {"revision": saved["revision"], "grants": []}
            assert (await client.put(SHARING, json=stale)).status_code == 409
            assert not (await client.get(SHARING)).json()["grants"]
            assert "同名" not in (await client.get(WORLD)).text
            assert not channel.sent
    finally:
        await app.state.browsing.close()
        await runtime.close()
        await channel.close()
        runtime.store.close()


async def test_calendar_opportunity_is_local_optional_and_isolated(runtime):
    registry = runtime.plugins.get_registry("observation")
    now = datetime(2026, 12, 21, 17, tzinfo=UTC)
    zone = "Asia/Taipei"

    class BrokenCalendar(BusinessCalendarPlugin):
        meta = PluginMeta(id="invalid_dates", domain="observation", name="过期日历", capabilities=["calendar"])

        def calendar(self, now, timezone):
            raise ValueError("source unavailable")

    registry.register(BrokenCalendar())
    opportunities = registry.calendar(now, zone)
    assert len(opportunities) == 1 and opportunities[0]["title"] == "冬至"
    assert opportunities[0]["date"] == "2026-12-22" and opportunities[0]["timezone"] == zone
    assert opportunities[0]["source"].startswith("https://")
    assert next(h for h in registry.list_health() if h.plugin_id == "invalid_dates").status == "degraded"
    seen = []

    async def decline(material):
        seen.append(material["opportunities"])
        return {"event": "", "next_intent": ""}

    await runtime.fictional_life.advance(
        account_id="a", character=runtime.character, now=now, timezone=zone,
        generator=decline, still_authorized=lambda: True,
    )
    assert seen == [opportunities]
    assert not runtime.fictional_life.snapshot(account_id="a", character_id=runtime.character["id"])["events"]
    registry.set_enabled("business_calendar", False)
    assert registry.calendar(now, zone) == []
