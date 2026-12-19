"""Real login form and account state, replacing only the private host socket."""

import json

import httpx
from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_browser_studio
from tests.support.fake_comment_assignment import Channel, bind_studio
from tuber_studio.infra.platforms.social_http import SocialHTTP
from tuber_studio.infra.platforms.weixin.managed import ManagedWechaty


def exercise(origin, token):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", args=["--disable-background-networking"])
        try:
            context = browser.new_context()
            context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(origin + "/") else route.abort())
            page = context.new_page()
            page.set_default_timeout(12000)
            page.goto(origin)
            page.locator("#token").fill(token)
            page.locator("#login-form button").click()
            page.locator("#operator-chat-input").wait_for()
            page.get_by_role("link", name="渠道活动", exact=True).click()
            page.get_by_role("link", name="社交会话", exact=True).click()
            page.get_by_role("link", name="连接与权限", exact=True).click()
            workspace = page.get_by_role("region", name="社交会话", exact=True)
            workspace.get_by_role("button", name="微信独立账号").click()
            connection = workspace.get_by_role("region", name="渠道连接")
            expect(connection.locator("input")).to_have_count(0)
            start = connection.get_by_role("button", name="连接账号", exact=True)
            start.click()
            expect(connection.get_by_alt_text("登录验证二维码")).to_be_visible()
            connection.get_by_role("button", name="取消登录").click()
            start.click()
            expect(connection.get_by_alt_text("登录验证二维码")).to_be_visible()
            check = connection.get_by_role("button", name="检查验证状态")
            check.click()
            expect(connection).to_contain_text("隔离专用号")
            expect(connection.locator("img")).to_have_count(0)
            check.click()
            expect(connection).to_contain_text("已连接")
            expect(connection).to_contain_text("fixture-account")
            connection.get_by_role("button", name="断开连接").click()
            expect(start).to_be_visible()
        finally:
            browser.close()


def test_managed_wechaty_pairing_browser(settings, monkeypatch):
    paths = []

    def host(request):
        paths.append(request.url.path)
        body = json.loads(request.content)
        data = {"ticket": "fixture-ticket"}
        if request.url.path == "/pair":
            if "confirm" in body:
                data.update(account_id="fixture-account", token="x" * 43)
            elif "ticket" in body:
                data.update(name="隔离专用号", confirm="confirm-me")
            else:
                data.update(qr="https://login.weixin.qq.com/l/fixture")
        elif request.url.path == "/cancel":
            assert body["ticket"] == data["ticket"]
        elif request.url.path == "/v1/connect":
            data.update(account_id=body["account_id"], session="local", capabilities=["direct"])
        else:
            raise AssertionError("No other host or platform traffic expected")
        return httpx.Response(200, json=data)

    monkeypatch.setenv("TUBER_WECHATY_SOCKET", "/test-only/control.sock")
    monkeypatch.setattr(ManagedWechaty, "client", lambda self: SocialHTTP(httpx.MockTransport(host)))
    run_browser_studio(settings, monkeypatch, Channel(), exercise, bind=bind_studio)
    assert paths == ["/pair", "/cancel", "/pair", "/pair", "/pair", "/v1/connect", "/cancel"]
