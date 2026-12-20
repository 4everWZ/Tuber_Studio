"""Real isolated Edge roundtrip through the operations overview and Messages Center."""

import time
from contextlib import asynccontextmanager

from playwright.async_api import async_playwright
from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_browser_studio
from tests.support.fake_bilibili import ControlledPlatform
from tuber_studio.core.campaigns import CampaignOffer, CampaignReceipt
from tuber_studio.core.store import dump
from tuber_studio.infra.platforms.bilibili.campaigns import BrowserAction


def check_inbox(origin, token):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", args=["--disable-background-networking"])
        try:
            context = browser.new_context()
            context.route("**/*", lambda route: (
                route.continue_() if route.request.url.startswith(origin + "/") else route.abort()
            ))
            page = context.new_page()
            page.goto(origin)
            page.locator("#token").fill(token)
            page.locator("#login-form button").click()
            page.locator("#workspace-sidebar").wait_for()
            page.goto(origin + "/#automation")
            card = page.locator("#pipeline-inbox-card")
            pending = page.locator("[data-reconciliation-pending]")
            expect(pending).to_contain_text("只核对原提交")
            expect(card).not_to_contain_text("相关回复待核对")
            expect(page.get_by_text("待核对冻结", exact=True)).to_have_count(0)
            expect(card).to_contain_text("收件未运行")
            page.locator("#dashboard-tab-messages-center").click()
            page.locator('[data-msg-kind="reply"]').click()
            expect(page.get_by_text("种子第几天发芽？", exact=True)).to_be_visible()
            expect(page.get_by_text("其他账号来信", exact=True)).to_have_count(0)
            diagnostic = page.locator("[data-generation-diagnostic]")
            expect(diagnostic).to_contain_text("互动依据无法在原评论或已读片段中核实")
            expect(page.get_by_text("仅供本地原稿核查", exact=True)).to_have_count(0)
            campaigns = page.get_by_role("region", name="平台活动")
            expect(campaigns).to_contain_text("年度报告邀请")
            expect(campaigns).to_contain_text("尚未核实活动条款和入口")
            expect(campaigns.get_by_role("button")).to_have_count(0)
            page.locator("#dashboard-tab-overview").click()
            expect(pending).to_contain_text("只核对原提交")
            page.reload()
            expect(pending).to_contain_text("只核对原提交")
            page.goto(origin + "/#automation-records")
            page.locator("#automation-diagnostics > summary").click()
            page.get_by_role("tab", name="互动收件箱").click()
            expect(page.locator("[data-generation-diagnostic]")).to_contain_text("互动依据无法在原评论或已读片段中核实")
            expect(page.get_by_text("仅供本地原稿核查", exact=True)).to_have_count(0)
        finally:
            browser.close()


def test_inbox_roundtrip(settings, monkeypatch):
    adapter = ControlledPlatform()

    def bind(state, _adapter, patch):
        patch.setattr(state.runtime.account, "display_account_id", lambda: "100")
        state.store.execute(
            "INSERT INTO dynamic_posts(account_id,character_id,status) VALUES(?,?,'publish_uncertain')",
            ("100", state.runtime.character["id"]),
        )
        for account, text in (("100", "种子第几天发芽？"), ("200", "其他账号来信")):
            payload = {"sender_uid": "300", "resource_type": "dynamic", "source_text": text, "comment_id": "1"}
            state.store.execute(
                "INSERT INTO browsing_events VALUES(?,?,'own_comment','1',?,'received',?,NULL,?)",
                ("own:" + account, account, time.time(), dump(payload), time.time()),
            )

    async def prepare(runtime):
        runtime.browsing.account = "100"
        coordinator = runtime.continuations
        character = runtime.character
        saved = coordinator.begin(
            "generation.browsing", "fixture-invalid", {
                "task": "generation", "schema": "ResponseDecision", "account_id": "100",
                "character": {"id": character["id"], "version": character["version"]},
            }, {"kind": "validation_error", "message": "本次互动的依据无法在原评或已读片段中核实，保留原稿与诊断"},
            original_output="仅供本地原稿核查",
        )
        coordinator._state(saved["id"], "invalid")
        coordinator.bind_source_view(saved["id"], "browsing", "event:own:100", "通知回应生成记录")
        runtime.store.execute(
            "UPDATE browsing_events SET status='invalid',error=? WHERE id='own:100'",
            (dump({"message": "输出无效", "generation_continuation_id": saved["id"]}),),
        )
        await runtime.browsing.inbox_runner.activity_feed._insert_item(
            account_id="100", kind="system_notice", source_key="invite:1", actor_uid="", actor_name="系统",
            actor_tier="system", route="archive_only", title="年度报告", summary="年度报告邀请", uri="",
            target_ref="", urgent=False, payload={}, occurred_at=time.time(),
        )
        await runtime.campaigns.discover(*runtime.campaigns.scope())

    run_browser_studio(settings, monkeypatch, adapter, check_inbox, bind=bind, prepare=prepare)
    assert not adapter.sent

async def test_reviewed_campaign_browser_intercepts_all_requests():
    # There is no real campaign here. A single local HTML response is the only network route.
    url = "https://www.bilibili.com/example-approved-fixture"
    seen = []
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="msedge", args=["--disable-background-networking"])
        try:
            @asynccontextmanager
            async def session(account):
                assert account == "100"
                context = await browser.new_context(service_workers="block")
                try:
                    async def intercept(route):
                        if route.request.url != url:
                            return await route.abort()
                        await route.fulfill(
                            content_type="text/html; charset=utf-8",
                            body='<p>免费</p><button onclick="this.textContent=123">参与</button>',
                        )

                    await context.route("**/*", intercept)
                    yield await context.new_page()
                finally:
                    await context.close()

            async def receipt(page, offer):
                assert await page.get_by_role("button").inner_text() == "123"
                return CampaignReceipt(status="confirmed", receipt_id="isolated")

            offer = CampaignOffer(
                key="wrapped", revision="fixture", account_id="100", title="年度报告",
                authorized=True, access="free", expires_at=time.time() + 100, transport="browser",
            )
            action = BrowserAction(url, "免费", "参与", session, receipt)
            result = await action.run(offer, lambda: seen.append("reserved"))
            assert seen == ["reserved"] and result.receipt_id == "isolated"
        finally:
            await browser.close()
