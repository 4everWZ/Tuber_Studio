"""Real Studio UI against an isolated verified channel. No external traffic."""

import asyncio
import os
import socket

import uvicorn
from playwright.sync_api import expect, sync_playwright

from tests.support.fake_comment_assignment import Channel, bind_studio
from tests.support.fake_image_trials import install_trials, render_trial, trial_png
from tuber_studio.app import create_app
from tuber_studio.persona.runtime.models import RelationshipState


def roundtrip(origin, token):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", args=["--disable-background-networking"])
        try:
            context = browser.new_context(viewport={"width": 1440, "height": 1000})
            context.route("**/*", lambda route: (
                route.continue_() if route.request.url.startswith(origin + "/") else route.abort()
            ))
            page = context.new_page()
            page.set_default_timeout(7500)
            page.goto(origin)
            page.locator("#token").fill(token)
            page.locator("#login-form button").click()
            page.locator("#operator-chat-input").wait_for()
            page.goto(origin + "/#personalization")
            panel = page.get_by_role("region", name="世界状态", exact=True)
            expand = panel.get_by_role("button", name="世界状态", exact=True)
            expand.click()
            people = panel.get_by_label("查看人物关系")
            expect(people).to_contain_text("号主")
            people.select_option(label="小蓝 · bilibili 51")
            expect(panel).to_contain_text("你们目前的关系是")
            expect(panel).to_contain_text("0.37")
            people.select_option(label="小蓝 · bilibili 52")
            expect(panel).not_to_contain_text("0.37")
            primary = panel.get_by_role("checkbox", name="蓝色纪念册放在书房 · bilibili 20", exact=True)
            secondary = panel.get_by_role("checkbox", name="蓝色纪念册放在书房 · bilibili 21", exact=True)
            primary.check()
            save = panel.get_by_role("button", name="保存授权", exact=True)
            save.click()
            expect(panel).to_contain_text("授权已保存")
            panel.get_by_text("核验绘图结果", exact=False).click()
            expect(panel.get_by_role("img")).to_have_count(2)
            expect(panel.get_by_role("img").last).to_have_js_property("naturalWidth", 1024)
            panel.get_by_role("button", name="不符合", exact=True).first.click()
            expect(panel).to_contain_text("帽子不符合")
            panel.get_by_role("button", name="符合", exact=True).last.click()
            expect(panel).to_contain_text("帽子符合")
            panel.get_by_role("button", name="撤销核验", exact=True).last.click()
            expect(panel).not_to_contain_text("帽子符合")
            panel.get_by_text("核验绘图结果", exact=False).click()
            if capture := os.environ.get("WORLD_STATE_CAPTURE"):
                panel.evaluate("(el) => el.scrollIntoView({block: 'center'})")
                panel.screenshot(path=capture)
            page.reload()
            expand.click()
            expect(primary).to_be_checked()
            expect(secondary).not_to_be_checked()
            primary.uncheck()
            save.click()
            expect(panel).to_contain_text("全部授权已撤回")
            panel.get_by_role("button", name="刷新记录").click()
            expect(primary).not_to_be_checked()
            expect(save).to_be_disabled()
        finally:
            browser.close()


async def test_world_state_browser(settings, monkeypatch):
    token = "offline-studio-browser"
    monkeypatch.setenv("TUBER_ADMIN_TOKEN", token)
    settings.admin_token = token
    settings.data["features"]["live_enabled"] = False
    adapter = Channel()
    app = create_app(settings, adapter=adapter)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        running = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            while not server.started:
                if running.done():
                    await running
                await asyncio.sleep(0.02)
            bind_studio(app.state, adapter, monkeypatch)
            runtime = app.state.runtime
            cid = runtime.character["id"]
            trials = install_trials(runtime, monkeypatch)
            await render_trial(runtime, "first")
            trials.update(revision="private-v2", png=trial_png("green"))
            await render_trial(runtime, "second")
            runtime.unified_memory.add_memory("蓝色纪念册放在书房", character_id=cid)
            for uid, trust in (("51", 0.37), ("52", 0.08)):
                person = runtime.store.ensure_user("bilibili", uid, "小蓝")
                state = RelationshipState(axes={"trust": trust})
                runtime.store.execute("INSERT INTO account_relations VALUES(?,?,?,?)", (
                    adapter.account, cid, person, state.model_dump_json(),
                ))
            await asyncio.to_thread(roundtrip, f"http://127.0.0.1:{listener.getsockname()[1]}", token)
            assert not runtime.private_sharing.options(runtime.character, adapter.account).grants
            assert not adapter.sent
        finally:
            server.should_exit = True
            await running
