"""Follow a delegated comment through the real chat stream and a history reload, offline."""

import asyncio
import socket

import uvicorn
from playwright.sync_api import expect, sync_playwright

from tests.support.fake_comment_assignment import Channel, bind_studio, order
from tuber_studio.app import create_app


def chat_roundtrip(origin, token):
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
            box = page.locator("#operator-chat-input")
            for message, result in (
                (order().message.replace("发条评论", "写条评论"), "仅起草，未发送"),
                (order().message, "已回读确认提及"),
            ):
                box.fill(message)
                page.locator("#operator-chat-send").click()
                expect(page.locator("body")).to_contain_text(result)
            page.reload()
            expect(page.locator("body")).to_contain_text("已回读确认提及")
            expect(page.locator("body")).to_contain_text("鸡蛋浮上来了！ @号主")
            expect(page.locator("body")).not_to_contain_text("已核实公开可见")
        finally:
            browser.close()


async def test_chat_assignment_roundtrip(settings, monkeypatch):
    token = "offline-comment-browser"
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
            await asyncio.to_thread(chat_roundtrip, f"http://127.0.0.1:{listener.getsockname()[1]}", token)
            assert len(adapter.sent) == 1 and adapter.sent[0][0]["mentions"][0]["uid"] == "20"
        finally:
            server.should_exit = True
            await running
