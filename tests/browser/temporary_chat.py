"""Verify temporary dialogue in the real workbench against an isolated Studio."""

from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_schedule_studio


def _check(origin, token):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", args=["--disable-background-networking"])
        try:
            context = browser.new_context(service_workers="block")
            requests = []

            def gate(route):
                req = route.request
                if not req.url.startswith(origin + "/"):
                    route.abort()
                elif req.url.endswith("/api/v1/agent/chat") and req.method == "POST":
                    requests.append(req.post_data_json)
                    route.continue_(headers={**req.headers, "authorization": "Bearer " + token})
                elif req.method != "GET":
                    route.abort()
                elif "/api/" in req.url:
                    route.continue_(headers={**req.headers, "authorization": "Bearer " + token})
                else:
                    route.continue_()

            context.route("**/*", gate)
            context.route_web_socket("**/*", lambda _: None)
            page = context.new_page()
            page.goto(origin + "/#chat")
            dialog = page.locator("#temporary-chat")

            def open_dialog():
                page.locator("#operator-chat-more-toggle").click()
                page.locator("#temporary-chat-open").click()
                expect(dialog).to_be_visible()

            open_dialog()
            for index in range(6):
                text = f"临时话题 {index}"
                dialog.get_by_label("临时消息").fill(text)
                dialog.get_by_role("button", name="发送").click()
                expect(dialog.get_by_role("log").get_by_text(text, exact=True)).to_be_visible()
            assert requests[-1]["window"][0]["content"] == "临时话题 0"
            assert len(requests[-1]["window"]) == 10
            dialog.get_by_role("button", name="结束临时对话").click()
            open_dialog()
            expect(dialog.get_by_role("log")).to_be_empty()
        finally:
            browser.close()


def test_temporary_chat_sends_full_window_then_forgets_it(settings, monkeypatch):
    def verify(runtime):
        assert not runtime.store.one("SELECT 1 FROM operator_chat_turns")

    run_schedule_studio(settings, monkeypatch, _check, verify=verify)
