"""Verify the status and action shown for a rejected send versus a generation failure."""
import time

from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_browser_studio
from tests.support.fake_comment_assignment import Channel, bind_studio


def seed_failures(state, adapter, monkeypatch):
    bind_studio(state, adapter, monkeypatch)
    now = time.time()
    char = state.runtime.character
    for i, (body, error) in enumerate([("", "读取超时"), ("保留的图文原稿", "平台拒绝本次发送")]):
        uid = str(400 + i)
        source, _ = state.messages.ingest({
            "account_id": adapter.account, "platform_user_id": uid, "message_id": str(100 + i),
            "text": "隔离测试来信", "timestamp": now,
        })
        draft = state.store.execute(
            "INSERT INTO dm_drafts(platform,platform_user_id,source_kind,source_id,character_id,character_version,"
            "status,text,error,answer_check,account_id,created_at,updated_at) "
            "VALUES('bilibili',?,'message',?,?,?,'failed',?,?,'{}',?,?,?)",
            (uid, source, char["id"], char["version"], body, error, adapter.account, now, now),
        ).lastrowid
        if body:
            state.store.execute(
                "INSERT INTO dm_attempts(draft_id,platform_user_id,started_at,status,error) VALUES(?,?,?,'failed',?)",
                (draft, uid, now, error),
            )


def verify_failure_routes(origin, token):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", args=["--disable-background-networking"])
        try:
            context = browser.new_context()
            context.route("**/*", lambda route: (
                route.continue_() if route.request.url.startswith(origin + "/") else route.abort()
            ))
            page = context.new_page()
            page.goto(origin + "/#messages")
            page.locator("#token").fill(token)
            page.locator("#login-form button").click()
            page.locator("#workspace-sidebar").wait_for()
            page.evaluate("location.hash='#messages'")
            drafts = page.locator("[data-drafts] button")
            expect(drafts).to_have_count(1)
            expect(drafts).to_contain_text("生成失败")
            drafts.click()
            expect(page.locator("[data-retry]")).to_be_visible()
            page.locator('input[name="message-draft-view"][value="history"]').check()
            expect(drafts).to_have_count(1)
            expect(drafts).to_contain_text("发送失败")
            drafts.click()
            expect(page.locator("[data-draft-status]")).to_contain_text("平台拒绝本次发送")
            expect(page.locator("[data-send-failed]")).to_contain_text("不会自动重发")
            expect(page.locator("[data-text]")).to_have_value("保留的图文原稿")
            expect(page.locator("[data-retry], [data-send]")).to_have_count(0)
        finally:
            browser.close()


def test_rejected_send_is_not_a_retryable_generation(settings, monkeypatch):
    adapter = Channel()
    run_browser_studio(settings, monkeypatch, adapter, verify_failure_routes, bind=seed_failures)
    assert not adapter.sent
