"""Verify the status and action shown for a rejected send versus a generation failure."""
import time

from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_browser_studio
from tests.support.fake_comment_assignment import Channel, bind_studio
from tuber_studio.core.errors import PlatformReadError


def seed_failures(state, adapter, monkeypatch):
    bind_studio(state, adapter, monkeypatch)
    now = time.time()
    char = state.runtime.character
    state.messages.ingest({
        "account_id": adapter.account, "platform_user_id": "900", "message_id": "system-one",
        "text": "隔离通知", "timestamp": now, "source_kind": "system",
    })
    for i, (body, error) in enumerate([("", "读取超时"), ("保留的图文原稿", "平台拒绝本次发送"),
                                        ("待核实读取权限", None)]):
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
        if not error:
            state.store.execute("UPDATE dm_drafts SET status='pending_review' WHERE id=?", (draft,))
            state.store.execute(
                "INSERT INTO operation_send_queue(channel,source_id,account_id,character_id,character_version,"
                "epoch,direct,ready_at,wake_at) VALUES('messages',?,?,?,?,0,1,?,?)",
                (str(draft), adapter.account, char["id"], char["version"], now, now),
            )
            item = state.store.one("SELECT * FROM operation_send_items WHERE channel='messages' AND source_id=?",
                                   (str(draft),))
            state.browsing.sends.faults.interrupt(item, PlatformReadError.restricted(403))
        elif body:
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
            expect(drafts).to_have_count(2)
            counts = page.locator('[aria-label="按渠道与来源统计"]')
            expect(counts).to_contain_text("系统通知 1 条")
            expect(counts).to_contain_text("用户私信 3 条")
            page.locator('select[data-users]').select_option("bilibili|900")
            expect(page.get_by_role("button", name="不可回复")).to_be_disabled()
            expect(page.get_by_text("隔离通知", exact=True)).to_be_visible()
            page.locator('select[data-users]').select_option("")
            expect(drafts).to_have_count(2)
            page.get_by_text("私信故障信", exact=True).click()
            letters = page.get_by_role("region", name="故障信记录")
            expect(letters).to_contain_text("HTTP 403")
            expect(letters).not_to_contain_text("隔离测试来信")
            expect(letters.get_by_role("link", name="打开原稿")).to_have_attribute("href", "#messages/drafts/3")
            drafts.filter(has_text="402").click()
            fault = page.locator('[data-delivery-fault="blocked"]')
            expect(fault).to_contain_text("HTTP 403")
            expect(page.locator("[data-text]")).to_have_value("待核实读取权限")
            page.reload()
            drafts.filter(has_text="402").click()
            expect(fault).to_contain_text("账号和读取权限")
            drafts.filter(has_text="生成失败").click()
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
