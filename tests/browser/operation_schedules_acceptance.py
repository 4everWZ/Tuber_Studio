"""Exercise the built automation page with an isolated scheduler and offline providers."""

import asyncio
import socket
from datetime import date, timedelta

import uvicorn
from playwright.sync_api import expect, sync_playwright

from tests.support.fake_bilibili import ControlledPlatform
from tuber_studio.app import create_app

SCHEDULES = "/api/v1/operations/automation/schedules"


def check_schedule_form(origin, token):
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
            new_plan = page.get_by_label("新计划到期后")
            expect(new_plan).to_have_value("stop")
            new_plan.select_option("continue")
            page.locator("#schedule-once-date").fill((date.today() + timedelta(days=2)).isoformat())
            page.locator("#schedule-label-input").fill("晚间计划")
            with page.expect_response(lambda res: res.url.endswith(SCHEDULES) and res.request.method == "POST") as created:
                page.locator("#schedule-window-submit").click()
            assert created.value.ok
            scheduled = created.value.json()["schedule"]
            assert scheduled["status"] == "scheduled" and scheduled["stop_on_end"] is False
            row = page.get_by_label("晚间计划到期后")
            summary = page.locator("#op-active-schedule")
            expect(row).to_have_value("continue")
            expect(summary).to_contain_text("继续按基础设置运营")
            page.reload()
            expect(row).to_have_value("continue")
            expect(new_plan).to_have_value("stop")
            with page.expect_response(lambda res: res.url.endswith(f"{SCHEDULES}/{scheduled['id']}")) as saved:
                row.select_option("stop")
            assert saved.value.ok and saved.value.request.post_data_json == {"stop_on_end": True}
            expect(summary).to_contain_text("自动停止")
            page.reload()
            expect(row).to_have_value("stop")

            new_plan.select_option("continue")
            page.locator("#schedule-quick-1h").click()
            banner = page.locator("#active-schedule-banner")
            expect(banner).to_contain_text("继续按基础设置运营")
            expect(summary).to_contain_text("继续按基础设置运营")
            page.reload()
            expect(banner).to_contain_text("继续按基础设置运营")
            expect(row).to_have_value("stop")
            page.locator("#cancel-active-schedule").click()
            expect(banner).to_have_count(0)
            expect(summary).to_contain_text("晚间计划")
            expect(summary).to_contain_text("自动停止")
            context.close()
        finally:
            browser.close()


async def test_schedule_expiry_form_roundtrip(settings, monkeypatch):
    token = "isolated-schedule-browser"
    monkeypatch.setenv("TUBER_ADMIN_TOKEN", token)
    settings.admin_token = token
    settings.data["features"]["live_enabled"] = False
    app = create_app(settings, adapter=ControlledPlatform())
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        running = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            while not server.started:
                if running.done():
                    await running
                await asyncio.sleep(0.02)
            await asyncio.to_thread(check_schedule_form, f"http://127.0.0.1:{listener.getsockname()[1]}", token)
        finally:
            server.should_exit = True
            await running
