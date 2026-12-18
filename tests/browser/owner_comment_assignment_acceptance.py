"""Follow a delegated comment through the real chat stream and a history reload, offline."""

from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_browser_studio
from tests.support.fake_comment_assignment import Channel, bind_studio, order


def chat_roundtrip(origin, token):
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
            box = page.locator("#operator-chat-input")
            for message, result in (
                (order().message.replace("发条评论", "写条评论"), "仅起草，未发送"),
                (order().message, "已回读确认提及"),
            ):
                box.fill(message)
                page.locator("#operator-chat-send").click()
                expect(page.locator("body")).to_contain_text(result)
            page.reload()
            expect(page.locator("body")).to_contain_text("已回读确认提及")
            expect(page.locator("body")).to_contain_text("鸡蛋浮上来了！ @号主")
            expect(page.locator("body")).not_to_contain_text("已核实公开可见")
        finally:
            browser.close()


def test_chat_assignment_roundtrip(settings, monkeypatch):
    adapter = Channel()

    def verify(runtime):
        assert len(adapter.sent) == 1 and adapter.sent[0][0]["mentions"][0]["uid"] == "20"

    run_browser_studio(
        settings, monkeypatch, adapter, chat_roundtrip,
        bind=bind_studio, verify=verify,
    )
