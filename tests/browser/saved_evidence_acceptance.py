"""Memory expiry and correction through the real workbench, without platform access."""

from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_schedule_studio


def _check(origin, token):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", args=["--disable-background-networking"])
        try:
            context = browser.new_context(service_workers="block")

            def gate(route):
                request = route.request
                if not request.url.startswith(origin + "/"):
                    return route.abort()
                if request.method != "GET" and "/api/v1/persona/memories/" not in request.url:
                    return route.abort()
                if "/api/" in request.url:
                    return route.continue_(headers={**request.headers, "authorization": "Bearer " + token})
                return route.continue_()

            context.route("**/*", gate)
            context.route_web_socket("**/*", lambda _: None)
            page = context.new_page()
            page.set_default_timeout(7000)
            page.goto(origin + "/#personalization/manage-memories")
            dialog = page.locator("#manage-memories-dialog")
            panel = dialog.locator("details").filter(has_text="为什么记得 · 号主保存").first
            panel.locator("summary").click()
            panel.get_by_label("停止引用").fill("2021-01-01T00:00")
            panel.get_by_label("保护，不自动替换").check()
            panel.get_by_role("button", name="保存有效期与保护").click()
            expect(panel.locator("summary")).to_contain_text("已过期")
            page.reload()
            page.goto(origin + "/#personalization/manage-memories")
            expect(panel.locator("summary")).to_contain_text("已保护")
            expect(panel.locator("summary")).to_contain_text("已过期")
        finally:
            browser.close()


def test_manual_expiry_through_workbench(settings, monkeypatch):
    async def prepare(runtime):
        runtime.unified_memory.add_memory("周末再去散步", character_id=runtime.character["id"])

    def verify(runtime):
        memory = runtime.unified_memory
        assert not memory.for_prompt("owner", character_id=runtime.character["id"])
        assert memory.list_memories()[0]["pinned"]

    run_schedule_studio(settings, monkeypatch, _check, prepare=prepare, verify=verify)
