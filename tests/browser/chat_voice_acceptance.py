"""Authenticated, user-started Chat playback in an isolated browser."""

from playwright.sync_api import expect, sync_playwright

from tests.agent.test_chat_voice_messages import _make_wav_bytes
from tests.support.agenda_browser import run_browser_studio
from tests.support.fake_comment_assignment import Channel, bind_studio


def _play(origin, token):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", args=["--disable-background-networking"])
        try:
            context = browser.new_context(service_workers="block")
            context.route("**/*", lambda route: (
                route.continue_() if route.request.url.startswith(origin + "/") else route.abort()
            ))
            page = context.new_page()
            page.goto(origin + "/#chat")
            page.locator("#token").fill(token)
            page.locator("#login-form button").click()
            page.locator("#operator-chat-input").wait_for()
            audio = page.locator(".operator-chat-voice-message audio")
            expect(audio).to_have_count(1)
            assert audio.evaluate("a => a.paused && !a.autoplay && a.preload === 'none'")
            # Mute the test element only. Playback must load and decode the authenticated WAV.
            audio.evaluate("a => { a.muted = true; return a.play(); }")
            page.wait_for_function("document.querySelector('.operator-chat-voice-message audio').ended")
            page.reload()
            expect(audio).to_have_count(1)
            assert audio.evaluate("a => a.paused")
        finally:
            browser.close()


def test_proactive_voice_playback(settings, monkeypatch):
    adapter = Channel()

    async def prepare(runtime):
        async def synthesize(_text, _voice):
            return _make_wav_bytes()

        runtime.heartbeat.configure({"enabled": True, "quiet_hours_start": "", "quiet_hours_end": ""})
        monkeypatch.setattr(runtime.voices, "private_speech", synthesize)
        contacts = runtime.owner_contact
        request = contacts.plan_contact_request(
            kind="daily_share", share_source="experience", reason="试音", summary="昨天那段鼓点我又听了一遍。",
            dedup_key="browser-voice", required_media=["voice"],
        )
        outcome = await contacts.dispatch_request(request.id)
        assert outcome.status == "delivered", outcome.unavailable_reason

    run_browser_studio(settings, monkeypatch, adapter, _play, bind=bind_studio, prepare=prepare)
    assert not adapter.sent
