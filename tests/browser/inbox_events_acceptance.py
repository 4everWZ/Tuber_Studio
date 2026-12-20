"""Real isolated Edge roundtrip through the operations overview and Messages Center."""

import time

from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_browser_studio
from tests.support.fake_bilibili import ControlledPlatform
from tuber_studio.core.store import dump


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
            expect(card).to_contain_text("原提交待核对，暂停相关发送")
            expect(card).to_contain_text("收件未运行")
            page.locator("#dashboard-tab-messages-center").click()
            page.locator('[data-msg-kind="reply"]').click()
            expect(page.get_by_text("种子第几天发芽？", exact=True)).to_be_visible()
            expect(page.get_by_text("其他账号来信", exact=True)).to_have_count(0)
            page.locator("#dashboard-tab-overview").click()
            expect(card).to_contain_text("原提交待核对，暂停相关发送")
            page.reload()
            expect(card).to_contain_text("原提交待核对，暂停相关发送")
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

    run_browser_studio(settings, monkeypatch, adapter, check_inbox, bind=bind)
    assert not adapter.sent
