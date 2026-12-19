import shutil

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_schedule_studio
from tests.support.replay_media import BROWSER_SOURCE


def check(origin, token, evidence):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", args=["--disable-background-networking"])
        try:
            context = browser.new_context(viewport={"width": 1366, "height": 900})
            context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(origin + "/") else route.abort())
            page = context.new_page()
            page.add_init_script(BROWSER_SOURCE)
            page.goto(origin)
            page.locator("#token").fill(token)
            page.locator("#login-form button").click()
            page.locator("#workspace-sidebar").wait_for()
            page.goto(origin + "/#videos")
            page.get_by_text("环境就绪度与制片策略（Remotion / FFmpeg / 渲染浏览器 / 发布闸门）").click()
            speed = page.get_by_label("默认讲述配音速度（倍）")
            expect(speed).to_have_value("1.25")
            speed.fill("1.5")
            with page.expect_response(lambda r: r.url.endswith("/videos/policy") and r.request.method == "PUT") as changed:
                page.get_by_role("button", name="保存策略").click()
            assert changed.value.ok and changed.value.json()["policy"]["default_narration_speed"] == 1.5
            page.reload()
            page.get_by_text("环境就绪度与制片策略（Remotion / FFmpeg / 渲染浏览器 / 发布闸门）").click()
            expect(speed).to_have_value("1.5")
            panel = page.get_by_role("region", name="自主选题")
            panel.get_by_role("button", name="登记公开线索").click()
            panel.get_by_label("公开兴趣或调查线索").fill("公开的门牌设计调查")
            panel.get_by_label("公开依据").fill("公开城市街道及图册中的标牌")
            with page.expect_response(lambda r: r.url.endswith("/videos/opportunities") and r.request.method == "POST") as saved:
                panel.get_by_role("button", name="登记", exact=True).click()
            assert saved.value.ok, saved.value.text()
            expect(panel.get_by_text("公开的门牌设计调查")).to_be_visible()
            panel.get_by_role("button", name="查看选题依据").click()
            expect(panel.get_by_text("公开城市街道及图册中的标牌")).to_be_visible()
            panel.screenshot(path=evidence / "opportunities.png")
            page.set_viewport_size({"width": 860, "height": 900})
            expect(panel.get_by_role("button", name="登记公开线索")).to_be_visible()
            panel.screenshot(path=evidence / "opportunities-narrow.png")
            page.set_viewport_size({"width": 390, "height": 844})
            expect(panel.get_by_role("button", name="按此选题策划")).to_be_visible()
            assert panel.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
            panel.screenshot(path=evidence / "opportunities-mobile.png")
            page.set_viewport_size({"width": 1366, "height": 900})
            with page.expect_response(lambda r: r.url.endswith("/videos/select-topic")) as planned:
                panel.get_by_role("button", name="按此选题策划").click()
            assert planned.value.ok, planned.value.text()
            expect(page.get_by_role("region", name="自主构思")).to_be_visible()
            page.get_by_label("配音模式").select_option("dry_run")
            with page.expect_response(lambda r: r.url.endswith("/generate")) as generated:
                page.get_by_role("button", name="生成工程与配音").click()
            assert generated.value.ok, generated.value.text()
            assert generated.value.json()["job"]["manifest"]["narration_speed"] == 1.5
            expect(page.get_by_text("讲述配音速度 1.5 倍")).to_be_visible()
            page.goto(origin + "/#videos/replay")
            scope = page.locator("#replay-studio")
            scope.get_by_role("button", name="录播设置").click()
            scope.locator("#replay-enabled").check()
            scope.get_by_role("button", name="保存设置").click()
            scope.get_by_role("button", name="开始录播").click()
            expect(scope.get_by_role("button", name="结束录播")).to_be_visible()
            page.wait_for_function("window.testFrame > 20 && performance.now()-window.testStart>2800")
            with page.expect_response(lambda r: r.url.endswith("/replays/finish")) as finished:
                scope.get_by_role("button", name="结束录播").click()
            assert finished.value.ok, finished.value.text()
            scope.get_by_role("button", name="手动选段").click()
            scope.get_by_label("切片标题").fill("原声镜头回放")
            scope.get_by_label("入点（秒）").fill("0.2")
            scope.get_by_label("出点（秒）").fill("2")
            with page.expect_response(lambda r: r.url.endswith("/replays/clips")) as created:
                scope.get_by_role("button", name="独立保存切片").click()
            assert created.value.ok, created.value.text()
            clip_id = created.value.json()["clips"][0]["id"]
            with page.expect_response(lambda r: r.url.endswith("/videos/from-highlight")) as converted:
                scope.get_by_role("button", name="转制原声视频工程").click()
            assert converted.value.ok, converted.value.text()
            result = converted.value.json()
            job_id = result["job"]["id"]
            expect(page).to_have_url(origin + "/#videos/" + job_id + "/edit")
            editor = page.get_by_role("region", name="镜头编排")
            expect(editor).to_be_visible()
            editor.get_by_label("出点（秒）", exact=False).fill("1.4")
            editor.get_by_role("button", name="试听原声").click()
            player = editor.get_by_label("原声镜头试听")
            expect(player).to_be_visible()
            page.wait_for_function("""document.querySelector('[aria-label="原声镜头试听"]').readyState >= 1""")
            editor.get_by_role("button", name="试听裁切区间").click()
            page.wait_for_function("""document.querySelector('[aria-label="原声镜头试听"]').currentTime > 0.15""")
            with page.expect_response(lambda r: r.url.endswith("/" + job_id + "/plan") and r.request.method == "PATCH") as patched:
                editor.get_by_role("button", name="保存镜头调整").click()
            assert patched.value.ok, patched.value.text()
            expect(editor.get_by_text("受影响镜头", exact=False)).to_be_visible()
            editor.screenshot(path=evidence / "editor.png")
            page.set_viewport_size({"width": 860, "height": 900})
            expect(editor.get_by_role("button", name="保存镜头调整")).to_be_visible()
            # The saved job can remount its editor during the responsive layout change.
            # Capture the page without pinning a previous React node during the screenshot.
            expect(editor.get_by_label("出点（秒）", exact=False)).to_have_value("1.4")
            page.screenshot(path=evidence / "editor-narrow.png", full_page=True)
            page.set_viewport_size({"width": 390, "height": 844})
            expect(editor.get_by_label("出点（秒）", exact=False)).to_have_value("1.4")
            assert editor.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
            page.screenshot(path=evidence / "editor-mobile.png", full_page=True)
            page.reload()
            editor = page.get_by_role("region", name="镜头编排")
            expect(editor.get_by_label("出点（秒）", exact=False)).to_have_value("1.4")
            page.goto(origin + "/#videos/replay")
            library = scope.get_by_label("选择录播或切片")
            library.select_option("clip-" + clip_id)
            expect(library).to_have_value("clip-" + clip_id)
            expect(scope.get_by_role("button", name="转制原声视频工程")).to_be_visible()
            page.goto(origin + "/#videos/" + job_id)
            page.get_by_role("tab", name="反馈与实验").click()
            expect(page.get_by_text("发布后反馈", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="刷新真实反馈")).to_be_disabled()
            expect(page.get_by_text("当前成片暂无可试验因素。")).to_be_visible()
            page.goto("about:blank")
            context.close()
        finally:
            browser.close()


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg required")
def test_video_ui_browser_roundtrip(settings, monkeypatch, tmp_path):
    async def prepare(runtime):
        await runtime.live.control("start")

    def verify(runtime):
        jobs = runtime.remotion_skill.list_jobs()
        assert runtime.remotion_skill.policy().default_narration_speed == 1.5
        assert any((item.get("manifest") or {}).get("narration_speed") == 1.5 for item in jobs)
        job = next(item for item in jobs if item["plan"]["scenes"][0].get("original"))
        assert job["plan"]["scenes"][0]["original"]["end_ms"] == 1400
        assert all(not item["receipt"] for item in jobs)
        status = runtime.replays.status()
        clip = next(item for item in status.clips if item.id == job["plan"]["scenes"][0]["original"]["clip_id"])
        asset = next(item for item in status.space.assets if item.id == clip.asset_id)
        assert asset.references and not asset.can_delete

    run_schedule_studio(settings, monkeypatch, check, tmp_path, live_enabled=True, prepare=prepare, verify=verify)


def test_withdrawn_source_keeps_review_history_and_allows_return(settings, monkeypatch):
    from tests.support.video_production import ready, script
    from tuber_studio.agent.skills.creation.models import Brief

    job = {}

    async def prepare(runtime):
        skill = runtime.remotion_skill
        skill.planner_fn = script
        evolution = runtime.video_evolution
        evolution.add_brief(Brief(topic="制片授权回放", evidence="本地公开资料"))
        selected = next(item for item in evolution.opportunities() if item.removable)
        result = await evolution.create(selected)
        job.update(ready(runtime, result["job_id"]))
        state = skill.review_state(job)
        skill.review_cut(job["id"], {
            "decision": "approved", "narrative": True, "audio": True, "visuals": True,
            "expected_content_hash": job["content_hash"], "version": state["version"],
        })
        evolution.withdraw(selected.id)

    def check_review(origin, token):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="msedge", args=["--disable-background-networking"])
            try:
                page = browser.new_page(viewport={"width": 1366, "height": 900})
                page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(origin + "/") else r.abort())
                page.goto(origin)
                page.locator("#token").fill(token)
                page.locator("#login-form button").click()
                page.locator("#workspace-sidebar").wait_for()
                page.goto(origin + "/#videos/" + job["id"])
                page.get_by_text("环境就绪度与制片策略（Remotion / FFmpeg / 渲染浏览器 / 发布闸门）").click()
                speed = page.get_by_label("默认讲述配音速度（倍）")
                expect(speed).to_have_value("1.25")
                concurrency = page.get_by_label("渲染并发", exact=True)
                concurrency.fill("3")
                changed = page.request.put(
                    origin + "/api/v1/operations/videos/policy", headers={"Authorization": "Bearer " + token},
                    data={"default_narration_speed": 1.5},
                )
                assert changed.ok, changed.text()
                expect(speed).to_have_value("1.5")
                expect(concurrency).to_have_value("3")
                page.get_by_role("tab", name="成片预览与发布").click()
                panel = page.get_by_role("region", name="人工成片复核")
                expect(panel.get_by_role("alert")).to_contain_text("撤回")
                expect(panel.get_by_text("来源待复核")).to_be_visible()
                for checkbox in panel.get_by_role("checkbox").all():
                    checkbox.check()
                expect(panel.get_by_role("button", name="通过当前版本")).to_be_disabled()
                expect(page.get_by_role("button", name="确认投稿到 B 站")).to_be_disabled()
                panel.get_by_label("复核记录 / 退回原因").fill("请更换已撤回的素材")
                with page.expect_response(lambda r: r.url.endswith("/review")) as saved:
                    panel.get_by_role("button", name="退回修改").click()
                assert saved.value.ok, saved.value.text()
                expect(panel.get_by_text("历史复核（2）")).to_be_visible()
            finally:
                browser.close()

    def verify(runtime):
        skill = runtime.remotion_skill
        cut = skill.get_job(job["id"])
        assert skill.review_state(cut)["status"] == "returned"
        assert not cut["receipt"]

    run_schedule_studio(settings, monkeypatch, check_review, prepare=prepare, verify=verify)
