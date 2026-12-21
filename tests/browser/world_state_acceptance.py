"""Real Studio UI against an isolated verified channel. No external traffic."""

import os
import time

from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_browser_studio
from tests.support.fake_comment_assignment import Channel, bind_studio
from tests.support.fake_image_trials import install_trials, render_trial, trial_png
from tuber_studio.agent import day_review
from tuber_studio.persona.memory.day_review import Reflection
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
            expect(panel.get_by_label("私人回顾", exact=True)).to_contain_text("记下那盏小夜灯")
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


def test_world_state_browser(settings, monkeypatch):
    adapter = Channel()

    async def prepare(runtime):
        cid = runtime.character["id"]
        # Exercise the actual closing transaction with both public outputs off.
        calls = []

        async def reflect(*args, **kw):
            calls.append(args[2])
            return Reflection(thought="记下那盏小夜灯", feeling="好奇", next_idea="下次换个位置试试")

        monkeypatch.setattr(day_review, "generate_owner_command", reflect)
        now = time.time()
        window = {"open": False}
        monkeypatch.setattr(runtime.operations, "autonomous_window_open", lambda **_: window["open"], raising=False)
        runtime.store.execute(
            "INSERT INTO operation_schedules(id,kind,status,start_at,end_at,account_id,character_id,"
            "character_version,created_at,updated_at,stop_on_end) "
            "VALUES('review-test','once_window','active',?,?,?,?,?,?,?,0)",
            (now - 3600, now, adapter.account, cid, runtime.character["version"], now - 3600, now),
        )
        await runtime.browsing.schedules.tick(now=now)
        assert not calls and runtime.world_state.reviews.pending()
        runtime.operations.configure({"enabled": True}, account_id=adapter.account, character=runtime.character)
        await runtime.browsing.schedules.tick(now=now + 1)
        assert not calls and runtime.world_state.reviews.pending()
        window["open"] = True
        await runtime.browsing.schedules.tick(now=now + 2)
        await runtime.day_review.worker
        runtime.operations.configure({"enabled": False})
        await runtime.browsing.schedules.tick(now=now + 3)
        assert len(calls) == 1 and calls[0]["activity"]["pending_replies"] == 0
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

    def verify(runtime):
        assert not runtime.private_sharing.options(runtime.character, adapter.account).grants
        assert not adapter.sent

    run_browser_studio(
        settings, monkeypatch, adapter, roundtrip,
        bind=bind_studio, prepare=prepare, verify=verify,
    )
