"""Exercise the built automation page with an isolated scheduler and offline providers."""

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_schedule_studio

AGENDA = "/api/v1/operations/automation/agenda"


def roundtrip(origin, token, live_enabled):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", args=["--disable-background-networking"])
        try:
            context = browser.new_context()
            context.route(
                "**/*",
                lambda route: (
                    route.continue_() if route.request.url.startswith(origin + "/") else route.abort()
                ),
            )
            page = context.new_page()
            page.goto(origin)
            page.locator("#token").fill(token)
            page.locator("#login-form button").click()
            page.locator("#workspace-sidebar").wait_for()
            page.goto(origin + "/#automation")
            page.set_default_timeout(7500)
            panel = page.locator("#shared-agenda")
            panel.get_by_text("编辑日程", exact=True).click()
            panel.locator("#agenda-enabled").check()
            panel.locator("#agenda-wake_time").fill("09:10")
            panel.locator("#agenda-activity-live").select_option("fixed")
            panel.locator("#agenda-activity-video").select_option("auto")
            panel.get_by_text("添加固定场次", exact=True).click()
            slot = panel.locator("[data-window-id]")
            slot.locator("select").first.select_option("live")
            slot.get_by_label("场次名称").fill("测试夜场")
            slot.get_by_label("开始时间").fill("23:40")
            slot.get_by_label("结束时间").fill("00:10")
            with page.expect_response(
                lambda r: r.url.endswith(AGENDA) and r.request.method == "PUT"
            ) as response:
                panel.get_by_text("保存日程", exact=True).click()
            data = response.value.json()
            assert data["policy"]["modes"]["video"] == "auto", data
            expect(panel).to_contain_text("测试夜场")
            expect(panel).to_contain_text("09:10")
            if not live_enabled:
                expect(panel).to_contain_text("直播功能未开启")
            panel.get_by_text("编辑日程", exact=True).click()
            panel.locator("#agenda-wake_time").fill("06:20")
            panel.get_by_text("取消编辑", exact=True).click()
            expect(panel).to_contain_text("09:10")
            with page.expect_response(lambda r: r.url.endswith(AGENDA + "/skip")) as response:
                panel.get_by_text("跳过本次", exact=True).click()
            assert response.value.ok
            page.reload()
            expect(panel).to_contain_text("已跳过本次")
            panel.get_by_text("编辑日程", exact=True).click()
            panel.locator("#agenda-paused").check()
            panel.get_by_text("保存日程", exact=True).click()
            expect(panel).to_contain_text("日程已暂停")
            page.goto(origin + "/#videos")
            expect(page.locator("[data-agenda-summary]").first).to_contain_text("日程已暂停")
            if live_enabled:
                page.goto(origin + "/#live")
                expect(page.locator('[data-section="live"] [data-agenda-summary]')).to_contain_text(
                    "日程已暂停"
                )
            # A second editor changes the policy through the administrator interface.
            headers = {"Authorization": f"Bearer {token}"}
            api = origin + AGENDA
            latest = context.request.get(api, headers=headers).json()
            patch = {"revision": latest["revision"], "policy": latest["policy"] | {"wake_time": "10:05"}}
            assert context.request.put(api, headers=headers, data=patch).ok
            page.goto(origin + "/#automation")
            expect(panel).to_contain_text("已跳过本次")
            expect(panel).to_contain_text("10:05")
            page.goto("about:blank")
            page.close()
            context.close()
        finally:
            browser.close()


@pytest.mark.parametrize("live_enabled", [False, True])
def test_agenda_browser(settings, monkeypatch, live_enabled):

    def verify(runtime):
        status = runtime.agenda.status()
        assert status.policy.wake_time == "10:05"
        assert status.paused and status.windows[0].reason == "已跳过本次"

    run_schedule_studio(
        settings, monkeypatch, roundtrip, live_enabled, live_enabled=live_enabled, verify=verify
    )
