"""Real UI backed by an isolated Studio. No external network or publication."""
import json
import time
from datetime import UTC, datetime
from types import SimpleNamespace

from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_browser_studio
from tests.support.fake_comment_assignment import Channel, bind_studio
from tuber_studio.core.store import dump
from tuber_studio.operations.channels.dynamics import observation_sources


def check_cards(origin, token):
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
            page.locator("#operator-chat-input").fill("今天实际看过几个视频？")
            page.locator("#operator-chat-send").click()
            expect(page.get_by_text("视频阅读记录", exact=True)).to_be_visible()
            page.get_by_text("查看观看记录", exact=True).click()
            expect(page.get_by_text("当次部分阅读", exact=False).last).to_contain_text("当前材料已读完")
            page.reload()
            expect(page.get_by_text("视频阅读记录", exact=True)).to_be_visible()
            page.evaluate("location.hash = '#dynamics'")
            page.locator("[data-evaluate-dynamics]").click()
            page.locator("[data-post-list] button[data-post-id]").first.click()
            sources = page.locator("[data-dynamic-sources]")
            expect(sources.get_by_text("本地日历", exact=True)).to_be_visible()
            expect(sources).to_contain_text("圣诞节")
            expect(sources.get_by_role("link", name="核对日历")).to_be_visible()
            expect(page.locator("[data-dynamic-textarea]")).to_have_value("圣诞帽居然遮住了耳朵。")
        finally:
            browser.close()


def test_chat_watch_then_optional_calendar_draft(settings, monkeypatch):
    adapter = Channel()
    clock = datetime(2026, 12, 24, 17, tzinfo=UTC)
    monkeypatch.setattr(observation_sources, "datetime", SimpleNamespace(now=lambda tz: clock))

    async def prepare(runtime):
        store, char = runtime.store, runtime.character
        await runtime.refresh_identity(char, adapter.account)
        runtime.browsing.discovery.remember_account(adapter.account)
        now = time.time()
        store.execute("INSERT INTO browsing_rounds(id,account_id,character_id,character_version,status,preview,config) "
                      "VALUES ('r',?,?,?,'completed',0,'{}')", (adapter.account, char["id"], char["version"]))
        store.execute("INSERT INTO browsing_tasks(id,round_id,bvid,status,material_key,payload,updated_at) "
                      "VALUES ('t','r','BV1ab411c7mD','selected','record',?,?)", (dump({"coverage": "sampled_visual"}), now))
        runtime.browsing.repo.quotas.start_watch("t", adapter.account, char["id"], "BV1ab411c7mD", 0, now=now)
        store.execute("INSERT INTO browsing_video_progress(account_id,character_id,bvid,material,decisions,read_state,updated_at) "
                      "VALUES (?,?,'BV1ab411c7mD',?,'[]','complete',?)",
                      (adapter.account, char["id"], dump({"metadata": {"title": "蓝色灯塔"}}), now))

        async def model(messages, schema, **kwargs):
            if schema["title"] == "FrontDialogueReply":
                return {"reply_markdown": "查过了。"}
            return {"route": "instant_read", "action": "watch_totals", "watch_day": "today"}

        async def generate(messages, schema, **kwargs):
            items = json.loads(messages[1]["content"])["public_sources"]
            event, = [s for s in items if s["type"] == "calendar_opportunity"]
            return {"action": "post", "reason": "有个帽子的小发现", "source_ids": [event["id"]],
                    "points": [{"text": "圣诞帽", "source_ids": [event["id"]]}],
                    "content": "圣诞帽居然遮住了耳朵。", "mentions": [], "next_evaluation_seconds": 1800}

        monkeypatch.setattr(runtime.llm, "generate_assistant_json", model, raising=False)
        monkeypatch.setattr(runtime.operation_llm, "generate_json", generate, raising=False)

    run_browser_studio(settings, monkeypatch, adapter, check_cards, bind=bind_studio, prepare=prepare)
    assert not adapter.sent
