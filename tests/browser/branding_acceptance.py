"""Optional local Chromium acceptance: pytest -q tests/browser/branding_acceptance.py."""

import asyncio
import os
import re
import socket

import pytest
import uvicorn
from playwright.sync_api import expect, sync_playwright

from tuber_studio.app import create_app


def inspect_browser(origin, token):
    executable = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=executable, args=["--disable-background-networking"])
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(origin + "/")
                      else route.abort())
        try:
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(origin + "/")
            expect(page.locator("#login-form h1")).to_have_text("CueHatch Studio")
            page.get_by_label("管理令牌").fill(token)
            page.get_by_role("button", name="登录工作台").click()
            brand = page.locator("#workspace-sidebar .brand-name")
            expect(brand).to_have_text("CueHatch Studio")
            expect(page.locator("#workspace-character")).to_have_text("Aqua")
            expect(page).to_have_title("对话与脉冲 · CueHatch Studio")
            assert page.evaluate('''() => {
                const a = document.querySelector("#workspace-sidebar .brand-name");
                const b = document.querySelector("#collapse-workspace-sidebar");
                return a.getBoundingClientRect().right <= b.getBoundingClientRect().left + 1;
            }'''), "brand label overlaps sidebar control"

            # Activate a new real local character through the workbench, not a simulated status.
            page.locator('#workspace-sidebar a[href="#characters"]').click()
            page.get_by_label("新角色名称").fill("Mira")
            page.get_by_role("button", name="创建角色卡").click()
            page.get_by_role("button", name=re.compile(r"^(激活此角色|保存并激活)$")).click()
            expect(page.locator("#workspace-character")).to_have_text("Mira")
            expect(brand).to_have_text("CueHatch Studio")
            expect(page).to_have_title(re.compile(r" · CueHatch Studio$"))
            page.locator('#workspace-sidebar a[href="#chat"]').first.click()
            expect(page.locator("#operator-chat-title")).to_have_text("Mira")
            page.reload()
            expect(page.locator("#workspace-character")).to_have_text("Mira")
            expect(brand).to_have_text("CueHatch Studio")
            assert not errors

            for path, title in [
                ("/live", "直播工作台 · CueHatch Studio"),
                ("/overlay", "CueHatch Studio · Overlay"),
                ("/overlay/draw-guess", "你画我猜 · CueHatch Studio"),
            ]:
                page.goto(origin + path)
                expect(page).to_have_title(title)
            assert not errors
        finally:
            context.close()
            browser.close()


@pytest.mark.asyncio
async def test_branding_login_role_change_and_entries(settings, monkeypatch):
    monkeypatch.setenv("TUBER_ADMIN_TOKEN", settings.admin_token)
    settings.data["omni"]["base_url"] = "http://127.0.0.1:9/v1"
    settings.provider_keys = {}
    app = create_app(settings)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        running = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            while not server.started:
                if running.done():
                    await running
                await asyncio.sleep(0.02)
            await asyncio.to_thread(inspect_browser, f"http://127.0.0.1:{listener.getsockname()[1]}", settings.admin_token)
        finally:
            server.should_exit = True
            await running
