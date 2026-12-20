"""Exercise the real task activity UI with a scheduled, isolated work item."""

import time
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_schedule_studio


PARENT_GOAL = "核验公开资料 https://example.com/paper"
CHILD_GOAL = "独立核验来源"


def _check(origin, token):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", args=["--disable-background-networking"])
        try:
            context = browser.new_context(service_workers="block")

            def gate(route):
                request = route.request
                if not request.url.startswith(origin + "/"):
                    return route.abort()
                if request.method != "GET" and "/api/v1/agent/tasks/" not in request.url:
                    return route.abort()
                if "/api/" in request.url:
                    return route.continue_(headers={**request.headers, "authorization": "Bearer " + token})
                return route.continue_()

            context.route("**/*", gate)
            context.route_web_socket("**/*", lambda _: None)
            page = context.new_page()
            page.goto(origin + "/#chat")
            page.locator("#chat-activity-toggle").click()
            activity = page.locator("#chat-activity-content")
            activity.get_by_role("button", name=PARENT_GOAL, exact=False).click()
            activity.get_by_role("button", name="分配子代理预算").click()
            for label, value in [("模型调用", 4), ("输入 Token", 1000), ("输出 Token", 200)]:
                activity.get_by_label(label, exact=True).fill(str(value))
            activity.get_by_role("button", name="保存父任务总预算").click()
            activity.get_by_role("button", name="新增子代理").click()
            activity.get_by_label("子任务目标").fill(CHILD_GOAL)
            for label, value in [("模型调用", 2), ("输入 Token", 500), ("输出 Token", 100)]:
                activity.get_by_label(label, exact=True).fill(str(value))
            activity.get_by_label("web_page", exact=True).check()
            activity.get_by_role("button", name="创建子代理").click()
            child = activity.get_by_role("button", name=CHILD_GOAL, exact=False)
            expect(child).to_be_visible()
            expect(activity).to_contain_text("预留 2 · 剩余 2 / 4")
            activity.get_by_role("button", name="暂停任务").click()
            expect(child).to_contain_text("暂停")
            child.click()
            expect(activity.get_by_role("button", name="返回父任务")).to_be_visible()
            expect(activity.get_by_role("button", name="调整任务")).to_have_count(0)
            activity.get_by_role("button", name="返回父任务").click()
            activity.get_by_role("button", name="恢复任务").click()
            expect(child).to_contain_text("已预约")
            activity.get_by_role("button", name="停止任务").click()
            expect(activity.get_by_text("过去修订的子代理")).to_be_visible()
            activity.get_by_text("过去修订的子代理").click()
            expect(activity.get_by_role("button", name=CHILD_GOAL, exact=False)).to_contain_text("已停止")
        finally:
            browser.close()


def test_subagent_budget_roundtrip_in_real_browser(settings, monkeypatch):
    identity = str(uuid4())

    async def prepare(runtime):
        runtime.tasks.create(identity, PARENT_GOAL, due=time.time() + 3600,
                             delegation={"profile": "general_research", "read_tools": ["web_page"]})

    def verify(runtime):
        task = runtime.tasks.current(identity)
        child, = runtime.tasks.subagents.earlier_children(task)
        assert task["status"] == child["status"] == "cancelled"
        assert child["released"] and not child["used"]["model_calls"]

    run_schedule_studio(settings, monkeypatch, _check, prepare=prepare, verify=verify)
