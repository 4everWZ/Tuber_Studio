"""Exercise the built automation page with an isolated scheduler and offline providers."""

from datetime import date, timedelta

from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_schedule_studio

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
            page.goto("about:blank")
            page.close()
            context.close()
        finally:
            browser.close()


def test_schedule_expiry_form_roundtrip(settings, monkeypatch):
    run_schedule_studio(settings, monkeypatch, check_schedule_form)
