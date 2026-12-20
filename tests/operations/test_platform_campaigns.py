"""Verified annual-review fixture only. No platform request, external click or public send."""

import asyncio
import time
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from tests.support.operations_helpers import browsing as browsing
from tuber_studio.agent.heartbeat.bus import HeartbeatEvent
from tuber_studio.agent.heartbeat.observation_hook import collect_and_record_observations
from tuber_studio.core.campaigns import CampaignOffer, CampaignReceipt
from tuber_studio.infra.platforms.bilibili.campaigns import BrowserAction, CampaignRoute
from tuber_studio.operations.campaigns import CampaignDecision
from tuber_studio.operations.inbox.activity_feed import messages_center_view


@pytest.fixture
async def fixture(browsing, monkeypatch):
    runtime = browsing.runtime
    browsing.account = "100"
    browsing.ready_signature = browsing.credential_signature()
    browsing.operations.configure({"enabled": True}, account_id="100", character=runtime.character)
    service = runtime.campaigns
    offer = CampaignOffer(key="wrapped", account_id="100", title="年度报告", revision="v1", access="free",
                          expires_at=time.time() + 500, authorized=True, public_reflection=True)
    seen = []

    async def readback(offer):
        seen.append("readback")
        return CampaignReceipt(status="confirmed", receipt_id="confirmed")

    async def api(offer):
        seen.append("api")
        return CampaignReceipt(status="confirmed", receipt_id="receipt")

    async def decide(offer):
        seen.append("decide")
        return CampaignDecision(participate=True, reason="很感兴趣", reflection="回头看才发现自己喜欢上了做实验。")

    routes = [CampaignRoute(offer, readback, api=api)]

    async def catalog(account):
        return routes

    monkeypatch.setattr(browsing.adapter, "verified_campaigns", catalog, raising=False)
    monkeypatch.setattr(service, "_decide", decide)
    yield service, routes, seen
    assert not browsing.adapter.sent


async def test_owner_observation_then_one_decision_and_review_draft(fixture, browsing):
    service, routes, seen = fixture
    runtime = browsing.runtime
    for _ in range(2):
        result = await collect_and_record_observations(
            runtime, runtime.observation_ledger, character_id=runtime.character["id"], account_id="100",
            skip_plugin_ids={m.id for m in service.observations.list_meta() if m.id != "platform_campaigns"},
        )
        assert not result["errors"] and result["items"][0]["scope"] == "owner"
    row, = service.rows()
    assert row["status"] == "available" and not seen
    await asyncio.gather(service.process(row["id"]), service.process(row["id"]))
    current, = messages_center_view(browsing)["campaigns"]
    assert current["status"] == "confirmed" and seen == ["decide", "api"]
    post = browsing.dynamics._post(current["draft_id"])
    assert post["status"] == "pending_review" and post["manual"]
    assert post["content"] == "回头看才发现自己喜欢上了做实验。"
    assert not any("http" in str(source) for source in post["sources"])
    await service.discover(*service.scope())
    assert service.pending() is None
    browsing.account = "200"
    assert not service.rows()


@pytest.mark.parametrize("change", [
    {"access": "paid"}, {"access": "disclosure"}, {"access": "new_grant"}, {"access": "unverified"},
    {"authorized": False}, {"expires_at": 1}, {"expires_at": None},
])
async def test_no_generation_or_action_without_verified_authority(fixture, change):
    service, routes, seen = fixture
    routes[0] = replace(routes[0], offer=routes[0].offer.model_copy(update=change))
    await service.discover(*service.scope())
    row, = service.rows()
    await service.process(row["id"])
    assert row["status"] == "blocked" and row["reason"] and not seen


async def test_uncertain_never_falls_back_or_resubmits(fixture):
    service, routes, seen = fixture

    async def lost(offer):
        seen.append("sent")
        raise TimeoutError

    routes[0] = replace(routes[0], api=lost)
    await service.discover(*service.scope())
    key = service.rows()[0]["id"]
    await service.process(key)
    await service.process(key)
    assert service.rows()[0]["status"] == "uncertain"
    await service.reconcile(key)
    assert seen == ["decide", "sent", "readback"]
    assert service.rows()[0]["status"] == "confirmed" and not service.rows()[0]["draft_id"]


@pytest.mark.parametrize("broken", [False, True])
async def test_controlled_browser_and_unexpected_terms(fixture, broken):
    service, routes, seen = fixture
    url = "https://www.bilibili.com/example-approved-fixture"

    class Page:
        async def goto(self, value):
            self.url = value

        def get_by_text(self, value, *, exact):
            return self

        def get_by_role(self, role, *, name, exact):
            return self

        async def is_visible(self):
            return True

        def locator(self, selector):
            return self

        async def count(self):
            return int(broken)

        async def click(self, **kwargs):
            seen.append("click")

    @asynccontextmanager
    async def session(account):
        assert account == "100"
        yield Page()

    async def receipt(page, offer):
        return CampaignReceipt(status="confirmed", receipt_id="browser")

    action = BrowserAction(url, "免费", "参与", session, receipt)
    routes[0] = replace(routes[0], api=None, browser=action)
    await service.discover(*service.scope())
    await service.process(service.rows()[0]["id"])
    assert seen == (["decide"] if broken else ["decide", "click"])
    assert service.rows()[0]["status"] == ("failed" if broken else "confirmed")

async def test_stable_event_and_credential_change(fixture, browsing):
    service, routes, seen = fixture
    await service.discover(*service.scope())
    row = service.pending()
    await service.discover(*service.scope())
    assert service.pending()["event_id"] == row["event_id"]
    event = HeartbeatEvent(
        title="平台活动", kind="campaign_ready", source="observation", dedup_key=row["id"],
        event_id=row["event_id"], payload={"campaign_id": row["id"]},
    )
    routes[0] = replace(routes[0], offer=routes[0].offer.model_copy(update={"revision": "v2"}))
    await service.discover(*service.scope())
    assert service.pending()["event_id"] != row["event_id"]
    await service.consume(event)
    assert not seen
    routes[0] = replace(routes[0], offer=routes[0].offer.model_copy(update={"authorized": False}))
    await service.process(row["id"])
    assert seen == ["decide"] and service.rows()[0]["status"] == "blocked"


async def test_account_write_rate_applies_before_participation(fixture, browsing, monkeypatch):
    service, routes, seen = fixture
    ops = browsing.operations
    monkeypatch.setattr(ops, "account_limits", lambda: {"max_per_hour": 1})
    token = ops.reserve("100", browsing.runtime.character, "existing", "dynamics")
    ops.finish(token, "published", receipt={"id": "prior"})
    await service.discover(*service.scope())
    await service.process(service.pending()["id"])
    assert seen == ["decide"] and "频率上限" in service.rows()[0]["reason"]
