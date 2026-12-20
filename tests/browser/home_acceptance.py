"""Run after pnpm --dir frontend run build. Isolated database and browser, loopback only."""

import os
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_schedule_studio


def browse(origin, token):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", args=["--disable-background-networking"])
        try:
            context = browser.new_context(viewport={"width": 1440, "height": 1000})
            context.route("**/*", lambda route: (
                route.continue_() if route.request.url.startswith(origin + "/") else route.abort()
            ))
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.set_default_timeout(7500)
            page.goto(origin)
            page.locator("#token").fill(token)
            page.locator("#login-form button").click()
            page.locator("#operator-chat-input").wait_for()
            page.goto(origin + "/#personalization")
            panel = page.get_by_role("region", name="互动家园", exact=True)

            def button(text):
                return panel.get_by_role("button", name=text, exact=True)

            def capture(name):
                if directory := os.environ.get("HOME_CAPTURE"):
                    panel.locator("canvas").evaluate("el => el.scrollIntoView({block:'center'})")
                    panel.locator("canvas").screenshot(path=str(Path(directory) / f"room-{name}.png"))

            opener = button("互动家园")
            expect(page.locator("#memory-enabled")).to_be_enabled()
            canvas = panel.locator("canvas")
            tools = context.new_cdp_session(page)

            def heap():
                tools.send("HeapProfiler.collectGarbage")
                return tools.send("Runtime.getHeapUsage")["usedSize"]

            before = heap()
            # A static import through either live stage used to initialize Three.js
            # on the workbench even with the room and both stages closed.
            assert not page.evaluate("Boolean(window.__THREE__)")
            start = page.evaluate("performance.now()")
            opener.click()
            expect(canvas).to_have_attribute("data-lens", "wide")
            assert page.evaluate("Boolean(window.__THREE__)")
            print("first frame ms", round(page.evaluate("performance.now()") - start))
            capture("wide")
            page.evaluate("""() => {
                let last = performance.now();
                window.times = [];
                window.frame = function(t) {
                    if(t > last) window.times.push(t-last);
                    last = t;
                    window.raf = requestAnimationFrame(window.frame);
                };
                window.raf = requestAnimationFrame(window.frame);
            }""")
            for label, lens in [("平视", "desk"), ("近景", "detail"), ("全景", "wide")]:
                button(label).press("Enter")
                expect(canvas).to_have_attribute("data-lens", lens)
                capture(lens)
            times = sorted(page.evaluate("() => {cancelAnimationFrame(window.raf); return window.times;}"))
            print("browser", browser.version, "rAF median / p95 ms", times[len(times)//2], times[int(.95*len(times))])
            print("heap before / open", before, heap())
            # Pick a visible instance in 3D after selecting another one via the keyboard.
            panel.get_by_role("button", name="圆叶盆栽").press("Enter")
            expect(button("关灯")).to_have_count(0)
            canvas.evaluate("el => el.scrollIntoView({block:'center'})")
            box = canvas.bounding_box()
            canvas.click(position={"x": box["width"] * .445, "y": box["height"] * .46})
            expect(button("关灯")).to_be_visible()
            button("关灯").click()
            expect(button("开灯")).to_be_visible()
            button("开灯").click()
            expect(button("关灯")).to_be_visible()
            slot = panel.get_by_label("摆放位置")
            slot.select_option("bedside")
            expect(panel).to_contain_text("尚未保存")
            button("保存布置").click()
            expect(panel).to_contain_text("第 3 版")
            expect(slot).to_have_value("bedside")
            capture("bedside")
            button("撤销上次布置").click()
            expect(slot).to_have_value("window")
            panel.get_by_text("赠送物品", exact=True).click()
            panel.get_by_label("赠礼故事").fill("私有礼物")
            button("赠送到收纳箱").click()
            expect(panel).to_contain_text("私有礼物")
            slot.select_option("bedside")
            button("保存布置").click()
            expect(panel).to_contain_text("第 6 版")
            panel.get_by_text("公开许可", exact=False).first.click()
            panel.get_by_label("直播外观").check()
            button("保存许可").click()
            expect(panel).to_contain_text("第 7 版")
            panel.get_by_label("取景用途").select_option("live")
            expect(panel).to_contain_text("已授权 1 件")
            expect(panel).not_to_contain_text("私有礼物")
            with context.expect_page() as opened:
                panel.get_by_text("打开直播画面", exact=False).click()
            overlay = opened.value
            expect(overlay.locator("canvas")).to_have_attribute("data-lens", "wide")
            capture("public")
            page.bring_to_front()
            panel.get_by_label("取景用途").select_option("owner")
            panel.get_by_text("公开许可", exact=False).first.click()
            button("撤回全部").click()
            expect(panel).to_contain_text("第 8 版")
            overlay.close()
            panel.get_by_label("取景用途").select_option("live")
            expect(panel).to_contain_text("已授权 0 件")
            panel.get_by_label("取景用途").select_option("dynamic")
            with page.expect_download() as download:
                button("导出全景 PNG").click()
            assert download.value.suggested_filename.endswith("_wide.png")
            panel.get_by_label("取景用途").select_option("owner")
            opener.click()
            expect(canvas).to_have_count(0)
            print("heap after close", heap())
            page.reload()
            opener.click()
            expect(panel).to_contain_text("第 8 版")
            expect(canvas).to_have_attribute("data-lens", "wide")
            slot.select_option("tea")
            endpoint = origin + "/api/v1/persona/home"
            saved = context.request.get(endpoint).json()
            changed = context.request.post(endpoint + "/actions", data={
                "operation_id": "external-release", "character_id": saved["character_id"],
                "expected_revision": saved["revision"], "scope_token": saved["scope_token"],
                "kind": "lock", "target": "lamp", "slot": "window",
            })
            assert changed.ok
            button("刷新").click()
            expect(panel).to_contain_text("请核对最近改动")
            expect(button("保存布置")).to_be_disabled()
            button("取消预览").click()
            panel.get_by_text("号主指令", exact=False).first.click()
            button("解除固定").click()
            expect(panel).to_contain_text("第 10 版")
            page.set_viewport_size({"width":390, "height":844})
            page.emulate_media(reduced_motion="reduce")
            button("近景").click()
            expect(canvas).to_have_attribute("data-lens", "detail")
            capture("narrow")
            assert panel.evaluate("p => p.scrollWidth <= p.clientWidth + 1")
            button("关闭画面").click()
            expect(canvas).to_have_count(0)
            expect(slot).to_be_visible()
            assert not errors
        finally:
            browser.close()


def test_home_browser(settings, monkeypatch):
    def verify(rt):
        room = rt.home.view()
        assert len(room.items) == 4 and room.revision == 10
        assert room.items[-1].story == "私有礼物" and room.items[-1].slot == "bedside"
        assert not rt.home.public_scene(room.character_id, "live").items

    run_schedule_studio(settings, monkeypatch, browse, verify=verify)
