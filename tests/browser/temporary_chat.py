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
            dialog.get_by_role("button", name="结束临时对话").click()
            page.goto(origin + "/#overview")
            page.locator("#compact-video-id").fill("resource")
            page.locator("#compact-thread-id").fill("thread")
            page.locator("#inspect-context-status").click()
            details = page.locator("#context-details")
            expect(details).to_contain_text("剩余容量的 40%")
            expect(details).to_contain_text("压缩历史 100 tokens / 320 tokens")
            expect(details).to_contain_text("摘要覆盖 1 项")
        finally:
            browser.close()


def test_temporary_chat_sends_full_window_then_forgets_it(settings, monkeypatch):
    async def prepare(runtime):
        class Provider:
            config = {"context_source": "model_card", "context_tokens": 1000, "operations_max_tokens": 100}

            async def count_tokens(self, messages):
                return 200 if "回放原评" in str(messages) else 100

            async def summarize(self, messages, **kwargs):
                return "回放原评"

        manager = runtime.operation_context
        manager.provider = Provider()
        scope = 'comments:["","bilibili","resource","thread"]'
        manager.record_source(scope, runtime.character, {"event_id": "1", "text": "回放原评"}, "comment_draft")
        await manager._compact(manager.existing(scope, runtime.character),
                               [{"role": "system", "content": "测试"}], [], output_tokens=100)

    def verify(runtime):
        assert not runtime.store.one("SELECT 1 FROM operator_chat_turns")

    run_schedule_studio(settings, monkeypatch, _check, verify=verify, prepare=prepare)
