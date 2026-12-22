"""Daily autonomous-window workbench and all-domain Chat readback on isolated Studio."""

import json
import re

from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_schedule_studio

SETTINGS = "/api/v1/operations/automation/settings"
CHAT = "/api/v1/agent/chat"
DEFAULT = {"enabled": True, "start": "19:00", "end": "21:00", "timezone": "Asia/Taipei"}
CHANGED = {"enabled": False, "start": "18:15", "end": "22:30", "timezone": "Asia/Tokyo"}
DOMAINS = ["operations", "live", "persona", "system"]


def check_window(origin, token):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=["--disable-background-networking"])
        try:
            context = browser.new_context(viewport={"width": 1440, "height": 1000}, service_workers="block")
            external_http = re.compile(r"^(?!" + re.escape(origin) + r"/).+")
            context.route(external_http, lambda route: route.abort())
            external_ws = re.compile(r"^(?!" + re.escape(origin.replace("http://", "ws://")) + r"/).+")
            context.route_web_socket(external_ws, lambda route: route.close())
            chat = context.new_page()
            chat.set_default_timeout(12000)
            chat.goto(origin)
            chat.locator("#token").fill(token)
            chat.locator("#login-form button").click()
            chat.locator("#operator-chat-input").wait_for()

            editor = chat
            editor.goto(origin + "/#automation")
            editor.get_by_role("link", name="运营设置", exact=True).click()
            window = editor.get_by_role("group", name="每日自主运营窗口", exact=True)
            expect(window.get_by_text("磁盘空间紧张", exact=False)).to_have_count(0)
            enabled = window.get_by_role("checkbox", name="启用每日运营窗口")
            start = window.get_by_label("开始时间", exact=True)
            end = window.get_by_label("结束时间", exact=True)
            timezone = window.get_by_label("窗口时区", exact=True)
            save_button = editor.get_by_role("button", name="保存轮次参数", exact=True)
            expect(save_button).to_be_enabled()

            def check_form(expected):
                if expected["enabled"]:
                    expect(enabled).to_be_checked()
                else:
                    expect(enabled).not_to_be_checked()
                expect(start).to_have_value(expected["start"])
                expect(end).to_have_value(expected["end"])
                expect(timezone).to_have_value(expected["timezone"])

            def save(expected):
                enabled.set_checked(expected["enabled"])
                start.fill(expected["start"])
                end.fill(expected["end"])
                timezone.fill(expected["timezone"])
                invalid = editor.locator("#op-round-settings :invalid").evaluate_all(
                    "elements => elements.map(input => ({id: input.id, value: input.value, validation: input.validationMessage}))"
                )
                assert not invalid, invalid
                with editor.expect_response(lambda res: res.url.endswith(SETTINGS) and res.request.method == "PUT") as saved:
                    save_button.click()
                assert saved.value.ok, saved.value.text()
                data = saved.value.json()
                expect(editor.locator("#op-round-settings-note")).to_have_text("轮次参数已保存。")
                assert data["settings"]["autonomous_window"] == expected
                assert not data["policy"]["enabled"]
                editor.reload()
                expect(save_button).to_be_enabled()
                check_form(expected)

            def toggle_public_share(enabled):
                toggle = editor.get_by_label("发现有趣视频时，允许在主评里 @ 我", exact=True)
                expect(toggle).to_be_enabled()
                assert toggle.is_checked() != enabled
                with editor.expect_response(lambda r: r.url.endswith(SETTINGS) and r.request.method == "PUT") as result:
                    toggle.click()
                assert result.value.ok, result.value.text()
                updated = result.value.json()
                assert updated["settings"]["public_owner_mentions_enabled"] is enabled
                expect(toggle).to_be_checked(checked=enabled)
                assert not updated["settings"]["top_level_auto_publish"] and not updated["policy"]["enabled"]
                editor.reload()
                expect(toggle).to_be_enabled()
                expect(toggle).to_be_checked(checked=enabled)

            def set_publication(auto):
                expect(editor.get_by_label("号主用主账号在评论里 @ 我时，允许我自行回复")).to_have_count(0)
                for name, field in (("matrix_top_level", "top_level"), ("matrix_reply", "reply")):
                    mode = 2 if auto else 0
                    toggle = editor.locator(f'input[name="{name}"][value="{mode}"]')
                    with editor.expect_response(lambda r: r.url.endswith(SETTINGS) and r.request.method == "PUT") as result:
                        toggle.click()
                    assert result.value.ok, result.value.text()
                    updated = result.value.json()
                    assert updated["settings"][field + "_auto_publish"] is auto
                    assert "owner_mention_auto_publish" not in updated["settings"]
                    assert not updated["policy"]["enabled"]
                    expect(toggle).to_be_checked()
                    editor.reload()
                    expect(toggle).to_be_checked()

            def query_chat(expected):
                chat.goto(origin + "/#chat")
                chat.locator("#operator-chat-input").fill("请从所有领域查询每日自主运营窗口和公开提及号主的永久设置")
                with chat.expect_response(lambda res: res.url.endswith(CHAT + "/stream") and res.request.method == "POST") as reply:
                    chat.locator("#operator-chat-send").click()
                assert reply.value.ok, reply.value.text()
                expect(chat.get_by_text("当前控制配置：", exact=False).last).to_be_visible(timeout=12000)
                request_id = reply.value.request.post_data_json["request_id"]
                persisted = context.request.get(origin + CHAT + "/turns/" + request_id,
                                                headers={"authorization": "Bearer " + token})
                assert persisted.ok, persisted.text()
                received = persisted.json()
                receipt = received["tool_receipt"]
                assert receipt["action"] == "read"
                assert set(receipt["group"].split(",")) == set(DOMAINS)
                assert receipt["values"]["browsing.autonomous_window"] == expected
                key = "browsing.owner_mention_auto_publish"
                assert key not in receipt["values"]
                restricted = context.request.get(origin + "/api/v1/control/t2-approvals",
                                                 headers={"authorization": "Bearer " + token})
                assert restricted.ok, restricted.text()
                switches = {entry["target"]: entry for entry in restricted.json()["allowed_targets"]}
                assert key not in switches
                for name in ("browsing.top_level_auto_publish", "browsing.reply_auto_publish"):
                    assert switches[name]["current"] is (expected == CHANGED) and switches[name]["risk_tier"] == "T2"
                assert receipt["values"]["browsing.public_owner_mentions_enabled"] is (expected == CHANGED)
                expect(chat.get_by_text(received["reply_text"], exact=True).last).to_be_visible()
                chat.goto(origin + "/#automation-settings")
                expect(save_button).to_be_enabled()
                check_form(expected)

            check_form(DEFAULT)
            save(CHANGED)
            toggle_public_share(True)
            set_publication(True)
            query_chat(CHANGED)
            save(DEFAULT)
            set_publication(False)
            toggle_public_share(False)
            query_chat(DEFAULT)
            editor.goto("about:blank")
        finally:
            context.close()
            browser.close()


def test_autonomous_window_browser_roundtrip(settings, monkeypatch):
    async def prepare(runtime):
        async def generate(messages, schema, **_options):
            assert schema["title"] == "TurnRoute"
            assert "每日自主运营窗口" in json.loads(messages[-1]["content"])["message"]
            return {"route": "direct_action", "action": "configure_control", "control_domains": DOMAINS,
                    "control_mode": "read", "control_scope_hint": "persistent"}

        monkeypatch.setattr(runtime.llm, "generate_assistant_json", generate, raising=False)

    def verify(runtime):
        assert runtime.browsing.base_policy()["autonomous_window"] == DEFAULT
        assert "owner_mention_auto_publish" not in runtime.browsing.base_policy()
        assert not runtime.operations.policy()["enabled"]

    run_schedule_studio(settings, monkeypatch, check_window, prepare=prepare, verify=verify)


def test_storage_pause_explained_in_window(settings, monkeypatch):
    async def prepare(runtime):
        monkeypatch.setattr(runtime.operations.storage_pressure, "status", lambda: {"state": "critical"})

    def check(origin, token):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(args=["--disable-background-networking"])
            try:
                page = browser.new_page(service_workers="block")
                page.set_default_timeout(12000)
                page.route(re.compile(r"^(?!" + re.escape(origin) + r"/).+"), lambda route: route.abort())
                page.goto(origin)
                page.locator("#token").fill(token)
                page.locator("#login-form button").click()
                page.locator("#operator-chat-input").wait_for()
                page.goto(origin + "/#automation")
                page.get_by_role("link", name="运营设置", exact=True).click()
                window = page.get_by_role("group", name="每日自主运营窗口", exact=True)
                expect(window.get_by_text("磁盘空间紧张", exact=False)).to_be_visible()
                expect(window.get_by_label("开始时间", exact=True)).to_have_value(DEFAULT["start"])
                expect(window.get_by_label("结束时间", exact=True)).to_have_value(DEFAULT["end"])
            finally:
                browser.close()

    run_schedule_studio(settings, monkeypatch, check, prepare=prepare)
