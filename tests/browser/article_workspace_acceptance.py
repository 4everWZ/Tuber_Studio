"""Browser-to-HTTP-to-storage article round trip. All external connections are blocked."""

from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_browser_studio
from tests.support.fake_comment_assignment import Channel, bind_studio
from tuber_studio.agent.skills.creation.models import Brief


def seed(state, adapter, monkeypatch):
    bind_studio(state, adapter, monkeypatch)
    state.runtime.video_evolution.add_brief(Brief(topic="长图文介绍", evidence="可以公开的控制台使用说明"))


def verify(origin, token):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", args=["--disable-background-networking"])
        try:
            context = browser.new_context()
            context.route(
                "**/*", lambda r: r.continue_() if r.request.url.startswith(origin + "/") else r.abort()
            )
            page = context.new_page()
            page.goto(origin + "/#videos")
            page.locator("#token").fill(token)
            page.locator("#login-form button").click()
            page.locator("#workspace-sidebar").wait_for()
            page.evaluate("location.hash='#videos'")
            area = page.locator("[data-article-workspace]")
            area.get_by_text("进入专栏").click()
            area.get_by_label("专栏公开选题").select_option(label="长图文介绍")
            area.get_by_text("手动起稿").click()
            preview = area.get_by_label("专栏预览")
            expect(preview).to_contain_text("可以公开的控制台使用说明")
            area.get_by_label("文章标题").fill("第二版")
            area.get_by_label("流程图节点（每行一个）").fill("上游\n下游")
            area.get_by_text("保存修订").click()
            expect(preview).to_contain_text("预览 v2")
            expect(preview).to_contain_text("上游 → 下游")
            area.get_by_label("查看修订").select_option("1")
            expect(preview).to_contain_text("预览 v1")
            area.get_by_label("查看修订").select_option("2")
            expect(preview).to_contain_text("第二版")
            expect(area.get_by_text("投稿此版")).to_be_disabled()
            toggle = area.get_by_role("checkbox")
            toggle.click()
            expect(toggle).to_be_checked()
            toggle.click()
            expect(toggle).not_to_be_checked()
            page.once("dialog", lambda dialog: dialog.accept())
            page.get_by_role("button", name="撤回线索").first.click()
            expect(preview).to_have_count(0)
            expect(area).to_contain_text("来源已撤回")
        finally:
            browser.close()


def test_editorial_workspace(settings, monkeypatch):
    def check(runtime):
        row = runtime.articles.shelf()["articles"][0]
        assert row["title"] == "原素材已不可用" and row["revision"] == 2
        assert runtime.articles.detail(row["id"])["body"] is None
        assert runtime.articles.body(row["id"], 2).title == "第二版"
        assert not runtime.articles.grant()
        assert runtime.store.one("SELECT COUNT(*) AS n FROM remotion_video_jobs")["n"] == 0

    adapter = Channel()
    run_browser_studio(settings, monkeypatch, adapter, verify, bind=seed, verify=check)
    assert not adapter.sent
