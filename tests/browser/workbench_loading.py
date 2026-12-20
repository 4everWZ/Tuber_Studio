"""After pnpm build, exercise the real route chunks with a local Studio only."""

import os
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_schedule_studio


def check(origin, token):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", args=["--disable-background-networking"])
        try:
            context = browser.new_context(viewport={"width": 1440, "height": 1000}, service_workers="block")
            scripts = []
            errors = []
            pending = []
            rooms = []

            def gate(route):
                req = route.request
                if not req.url.startswith(origin + "/") or req.method != "GET":
                    route.abort()
                    return
                path = urlsplit(req.url).path
                if path.startswith("/static/bundle/") and path.endswith(".js"):
                    name = path.split("/")[-1].rsplit("-", 1)[0]
                    scripts.append(name)
                    if name.startswith("three.module"):
                        pending.append(route)
                        return
                if path == "/api/v1/persona/home":
                    rooms.append(path)
                if path.startswith("/api/"):
                    route.continue_(headers={**req.headers, "authorization": "Bearer " + token})
                else:
                    route.continue_()

            context.route("**/*", gate)
            context.route_web_socket("**/*", lambda _: None)
            page = context.new_page()
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.set_default_timeout(7500)
            page.goto(origin + "/")
            page.locator("#operator-chat-input").wait_for()
            assert not any(name.startswith(("operations", "LiveSettingsPage", "PersonalizationPage",
                                            "ReplayStudio", "RoomCanvas", "three.module")) for name in scripts)
            page.evaluate("window.callDialog = document.getElementById('private-call-dialog')")
            page.goto(origin + "/#personalization")
            panel = page.get_by_role("region", name="互动家园", exact=True)
            expect(page.locator("#memory-enabled")).to_be_enabled()
            assert page.evaluate("window.callDialog && window.callDialog === document.getElementById('private-call-dialog')")
            assert not pending and not rooms
            page.goto(origin + "/#personalization#home")
            plan = panel.get_by_role("group", name="阁楼平面图")
            expect(plan).to_be_visible()
            assert len(pending) == len(rooms) == 1
            plan.get_by_role("button", name="书桌 圆叶盆栽").click()
            expect(panel.get_by_label("摆放位置")).to_have_value("desk")
            if directory := os.environ.get("WORKBENCH_CAPTURE"):
                plan.screenshot(path=str(Path(directory) / "floorplan.png"))
            page.set_viewport_size({"width": 390, "height": 844})
            for button in plan.get_by_role("button").all():
                button.click(trial=True)
            if directory := os.environ.get("WORKBENCH_CAPTURE"):
                plan.screenshot(path=str(Path(directory) / "floorplan-narrow.png"))
            pending.pop().continue_()
            expect(panel.locator("canvas")).to_have_attribute("data-lens", "wide")
            expect(plan).to_have_count(0)
            expect(panel.get_by_label("摆放位置")).to_have_value("desk")
            page.goto(origin + "/#chat")
            page.locator("#operator-chat-input").wait_for()
            assert page.evaluate("window.callDialog === document.getElementById('private-call-dialog')")
            page.goto(origin + "/#personalization#home")
            expect(panel.locator("canvas")).to_have_attribute("data-lens", "wide")
            assert not pending and not errors

            # A cold deep link must work without mounting any unrelated feature.
            scripts.clear()
            rooms.clear()
            page.reload()
            expect(panel.get_by_role("group", name="阁楼平面图")).to_be_visible()
            expect(page.locator("#memory-enabled")).to_be_enabled()
            assert len(pending) == len(rooms) == 1
            assert not any(name.startswith(("chat", "MarkdownText", "operations", "ReplayStudio",
                                            "LiveSettingsPage", "Oc3DAvatarCanvas")) for name in scripts)
            pending.pop().abort()
            expect(panel.get_by_role("alert")).to_contain_text("三维组件未能加载")
            expect(panel.get_by_label("摆放位置")).to_be_enabled()
            assert not errors
        finally:
            browser.close()


def test_workbench_loading(settings, monkeypatch):
    run_schedule_studio(settings, monkeypatch, check)
