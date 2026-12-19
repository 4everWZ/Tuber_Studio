"""Local role cadence preview and interest round trip with zero external writes."""

from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_browser_studio
from tests.support.fake_bilibili import ControlledPlatform
from tuber_studio.operations.channels.comments.timeline import observe_thread


def roundtrip(origin, token):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", args=["--disable-background-networking"])
        try:
            context = browser.new_context()
            context.route("**/*", lambda route: (
                route.continue_() if route.request.url.startswith(origin + "/") else route.abort()
            ))
            page = context.new_page()
            page.set_default_timeout(10000)
            page.goto(origin)
            page.locator("#token").fill(token)
            page.locator("#login-form button").click()
            page.locator("#workspace-sidebar").wait_for()
            page.goto(origin + "/#dynamics")
            expect(page.locator("[data-dynamic-rhythm]").first).to_contain_text("送达 0 条")
            page.get_by_role("button", name="允许近时连发").first.click()
            expect(page.locator("#dynamic-min-post-interval").first).to_have_value("0")
            with page.expect_response(lambda r: r.url.endswith("dynamics/policy") and r.request.method == "PUT") as update:
                page.locator("#save-dynamic-policy").first.click()
            assert update.value.json()["base"]["min_post_interval_seconds"] == 0
            panel = page.locator("[data-dynamic-interests]")
            panel.get_by_text("新素材 · 蓝色变成暖光").click()
            panel.get_by_role("button", name="收藏", exact=True).click()
            expect(panel).to_contain_text("已收藏 · 蓝色变成暖光")
            api = context.request
            path = origin + "/api/v1/persona/interests"
            headers = {"Authorization": "Bearer " + token}
            item = next(row for row in api.get(path, headers=headers).json() if row["topic"] == "蓝色变成暖光")
            assert item["version"] == 1 and item["state"] == "saved"
            assert api.post(path + "/" + item["id"] + "/actions", headers=headers,
                            data={"expected_version": 1, "action": "shelve", "operation_id": "shelf"}).ok
            page.reload()
            expect(panel).to_contain_text("已搁置 · 蓝色变成暖光")
            expect(page.locator("#dynamic-min-post-interval").first).to_have_value("0")
            panel.get_by_text("已搁置 · 蓝色变成暖光").click()
            panel.get_by_role("button", name="重拾").click()
            expect(panel).to_contain_text("持续跟进 · 蓝色变成暖光")
            page.goto(origin + "/#personalization")
            world = page.get_by_role("region", name="世界状态", exact=True)
            world.get_by_role("button", name="世界状态", exact=True).click()
            expect(world.get_by_label("兴趣进度")).to_contain_text("持续跟进 1 项")
            world.get_by_role("link", name="管理兴趣与灵感").click()
            expect(panel).to_contain_text("持续跟进 · 蓝色变成暖光")
        finally:
            browser.close()


def test_dynamic_rhythm_browser(settings, monkeypatch):
    platform = ControlledPlatform()

    def bind(state, adapter, patch):
        patch.setattr(state.runtime.account, "display_account_id", lambda: "100")
        observe_thread(
            state.store, {"account_id": "100", "character_id": state.runtime.character["id"], "round_id": "read"},
            "BV00TEST1234", [{"comment_id": "42", "user_id": "20", "username": "测试", "text": "蓝色变成暖光"}],
            via="test",
        )

    def verify(runtime):
        assert not platform.sent
        assert runtime.browsing.dynamics.base_policy()["min_post_interval_seconds"] == 0

    run_browser_studio(settings, monkeypatch, platform, roundtrip, verify=verify, bind=bind)
