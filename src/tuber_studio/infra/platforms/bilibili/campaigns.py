"""Bilibili invitations are hints. Only reviewed channel code can supply a participation route."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

from ....core.campaigns import CampaignOffer, CampaignReceipt
from ....core.models import content_hash


@dataclass(frozen=True)
class BrowserAction:
    """A reviewed, account-bound page. No arbitrary link, selector, script or form from a notice."""

    url: str
    terms: str
    button: str
    session: Callable
    receipt: Callable

    async def run(self, offer, before_send):
        url = urlsplit(self.url)
        if (url.scheme != "https" or url.netloc != "www.bilibili.com" or url.query or url.fragment
                or not self.terms or not self.button):
            raise ValueError("活动入口未经核准")
        # The adapter supplies a fresh, account-bound browser context with the activity's
        # request allowlist. It closes the context on every exit, including cancellation.
        async with self.session(offer.account_id) as page:
            await page.goto(self.url)
            terms = page.get_by_text(self.terms, exact=True)
            button = page.get_by_role("button", name=self.button, exact=True)
            if page.url != self.url or not await terms.is_visible() or not await button.is_visible():
                raise ValueError("入口、条款或操作已经变化")
            if await page.locator('input[type="checkbox"],input[type="password"],iframe').count():
                raise ValueError("活动页面出现额外授权或登录要求")
            before_send()
            await button.click(timeout=5000)
            return await self.receipt(page, offer)


@dataclass(frozen=True)
class CampaignRoute:
    """A channel release supplies this only after checking the exact campaign terms and endpoints."""

    offer: CampaignOffer
    readback: Callable
    api: Callable | None = None
    browser: BrowserAction | None = None

    def projected(self):
        transport = "api" if self.api else "browser" if self.browser else "unavailable"
        return self.offer.model_copy(update={"transport": transport})


class BilibiliCampaigns:
    def configure_campaigns(self, adapter_provider, notice_provider):
        self.adapter_provider = adapter_provider
        self.campaign_notices = notice_provider
        self.meta.capabilities.append("platform_campaigns")

    async def _routes(self, account_id):
        adapter = self.adapter_provider()
        catalog = getattr(adapter, "verified_campaigns", None)
        if not callable(catalog):
            return {}
        if str(await adapter.self_uid()) != account_id:
            raise ValueError("活动账号已变化")
        routes = await catalog(account_id)
        if not all(isinstance(r, CampaignRoute) and r.offer.account_id == account_id for r in routes):
            raise ValueError("活动清单与当前账号不符")
        result = {r.offer.key: r for r in routes}
        if len(result) != len(routes):
            raise ValueError("活动清单存在重复标识")
        return result

    async def campaign_offers(self, account_id):
        routes = await self._routes(account_id)
        offers = [route.projected() for route in routes.values()]
        for notice in self.campaign_notices(account_id):
            title = str(notice["title"] or "")
            if not any(word in title for word in ("年度报告", "年度总结", "活动邀请", "参与活动")):
                continue
            key = "notice_" + content_hash([notice["source_key"]])
            if key in routes:
                continue
            # A private title and link never become instructions or a public topic.
            offers.append(CampaignOffer(
                key=key, revision="unverified", account_id=account_id,
                title="年度报告邀请" if "年度" in title else "平台活动邀请",
                expires_at=None,
            ))
        return offers

    async def participate(self, offer, *, before_send):
        route = (await self._routes(offer.account_id)).get(offer.key)
        if (not route or route.projected() != offer or not offer.authorized or offer.access != "free"
                or not offer.expires_at or offer.expires_at <= time.time()):
            raise ValueError("活动已失效或未获准参与")
        if route.api:
            before_send()
            return await route.api(offer)
        if route.browser:
            return await route.browser.run(offer, before_send)
        raise ValueError("当前无已核实的参与入口")

    async def reconcile_campaign(self, offer):
        route = (await self._routes(offer.account_id)).get(offer.key)
        if not route or route.offer.revision != offer.revision:
            return CampaignReceipt(status="uncertain")
        return await route.readback(offer)
