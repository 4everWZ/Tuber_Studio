"""Exercise real storage actions on isolated completed tasks and repeated observations."""

import socket
import time
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_browser_studio
from tests.support.fake_bilibili import ControlledPlatform
from tuber_studio.core.store import dump
from tuber_studio.operations.facade import ensure_comment_timeline

PATH = "/api/v1/system/history-storage"


def check_history_storage(origin, token, task_id, steps):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", args=["--disable-background-networking"])
        try:
            context = browser.new_context()
            context.route("**/*", lambda route: (
                route.continue_() if route.request.url.startswith(origin + "/") else route.abort()
            ))
            page = context.new_page()
            headers = {"Authorization": "Bearer " + token}
            errors, writes = [], []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("request", lambda req: writes.append(req.url) if req.method == "POST" else None)
            page.goto(origin)
            page.locator("#token").fill(token)
            page.locator("#login-form button").click()
            page.locator('[data-page="settings"]').click()
            page.locator('[data-workspace-tab="overview"]').click()
            panel = page.locator("#history-storage-panel")
            tasks = panel.locator('[data-domain="agent_tasks"]')
            visits = panel.locator('[data-domain="comment_visits"]')
            expect(panel).to_contain_text("可复用")
            expect(panel).to_contain_text("暂停自动归档 7 天")
            expect(tasks).to_contain_text("可归档 1 条")
            expect(page.locator("#retention-panel")).to_be_visible()
            expect(panel.locator("#retention-panel")).to_have_count(0)

            def apply(button, expected):
                with page.expect_response(origin + PATH + "/apply") as sent:
                    button.click()
                assert sent.value.ok and sent.value.json()["processed"] == expected
                assert sent.value.request.post_data_json["confirm"] is True

            def task_unchanged():
                response = page.request.get(f"{origin}/api/v1/agent/tasks/{task_id}", headers=headers)
                assert response.ok and response.json()["steps"] == steps

            task_unchanged()
            apply(tasks.get_by_text("归档", exact=True), 1)
            expect(tasks).to_contain_text("已归档 1 条")
            task_unchanged()
            page.reload()
            expect(tasks).to_contain_text("归档后")
            apply(tasks.get_by_text("恢复", exact=True), 1)
            expect(tasks).to_contain_text("已归档 0 条")
            task_unchanged()

            page.set_viewport_size({"width": 390, "height": 844})
            preview = visits.get_by_text("预览清理", exact=True)
            expect(preview).to_be_disabled()
            plan = page.request.post(origin + PATH + "/preview", data={
                "domain": "comment_visits", "action": "archive",
            }, headers=headers)
            assert plan.ok and plan.json()["count"] == 1
            archived = page.request.post(origin + PATH + "/apply", data={
                "token": plan.json()["token"], "confirm": True,
            }, headers=headers)
            assert archived.ok and archived.json()["processed"] == 1
            panel.get_by_text("刷新存储").click()
            expect(preview).to_be_enabled()
            preview.click()
            confirmation = visits.get_by_role("group", name="清理确认")
            expect(confirmation).to_contain_text("1 条")
            expect(confirmation).to_contain_text("保留评论正文")
            expect(confirmation).to_contain_text("旧日期可能不再显示这次重读")
            assert confirmation.evaluate("e => e.getBoundingClientRect().right <= innerWidth")
            expect(tasks.get_by_text("归档", exact=True)).to_be_disabled()
            confirmation.get_by_text("取消", exact=True).click()
            expect(confirmation).to_have_count(0)
            assert writes.count(origin + PATH + "/apply") == 2
            preview.click()
            apply(confirmation.get_by_text("确认清理", exact=True), 1)
            expect(visits).to_contain_text("可清理 0 条")
            expect(preview).to_be_disabled()
            assert not any("/system/retention/" in url for url in writes)
            assert not errors
        finally:
            browser.close()


def test_history_storage_roundtrip(settings, monkeypatch):
    connect = socket.socket.connect

    def loopback(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6) and address[0] not in ("127.0.0.1", "::1"):
            raise AssertionError("Unexpected external connection")
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", loopback)
    adapter = ControlledPlatform()
    task_id = str(uuid4())
    steps = [{"id": str(uuid4()), "revision": 1, "tool": "read", "result": {"text": "记录" * 15_000}}]

    async def prepare(runtime):
        store, char = runtime.store, runtime.character
        ensure_comment_timeline(store)
        old = time.time() - 10 * 86400
        store.execute(
            "INSERT INTO agent_tasks(id,scope,goal,revision,status,steps,message,due,created,updated,plan) "
            "VALUES(?,?,?,1,'completed',?,'',?,?,?,?)",
            (task_id, dump(runtime.tasks.scope()), "整理笔记", dump(steps), old, old, old, dump({"backend": "responses"})),
        )
        for identity, when in [("older", old), ("recent", time.time() - 86400)]:
            store.execute(
                "INSERT INTO browsing_rounds(id,account_id,character_id,character_version,status,preview,config,created_at,updated_at) "
                "VALUES(?,'100',?,?,'completed',0,'{}',?,?)", (identity, char["id"], char["version"], when, when),
            )
            store.execute(
                "INSERT INTO browsing_comment_observations(account_id,character_id,resource,root_id,comment_id,via,round_id,observed_at) "
                "VALUES('100',?,'BV1ab411c7mD','111','112','comment_visit',?,?)", (char["id"], identity, when),
            )

    def verify(runtime):
        assert runtime.store.all("SELECT round_id FROM browsing_comment_observations") == [{"round_id": "recent"}]
        assert runtime.store.one("SELECT steps FROM agent_tasks WHERE id=?", (task_id,))["steps"] == dump(steps)
        assert runtime.store.get("history_restore_until")["agent_tasks"] > time.time()
        assert not adapter.sent

    run_browser_studio(settings, monkeypatch, adapter, check_history_storage, task_id, steps,
                       prepare=prepare, verify=verify)
