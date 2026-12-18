"""Real Edge encoding and Studio recovery with a synthetic source. No user screen, devices or network."""

import shutil

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_schedule_studio

SOURCE = """
Object.defineProperty(navigator.mediaDevices, "getDisplayMedia", {value: async () => {
    const canvas = document.createElement("canvas");
    canvas.width = 480; canvas.height = 270;
    const ctx = canvas.getContext("2d");
    let frames = 0;
    window.testFrame = 0;
    function draw() {
        ctx.fillStyle = "#255897"; ctx.fillRect(0, 0, 480, 270);
        ctx.fillStyle = "#fff"; ctx.fillRect(frames % 440, 80, 36, 55);
        window.testFrame = ++frames;
        requestAnimationFrame(draw);
    }
    draw();
    const stream = canvas.captureStream(25);
    const track = stream.getVideoTracks()[0];
    const settings = track.getSettings.bind(track);
    track.getSettings = () => ({ ...settings(), displaySurface:"browser" });
    const audio = new AudioContext();
    await audio.resume();
    const sink = audio.createMediaStreamDestination();
    const source = audio.createOscillator();
    source.connect(sink); source.start();
    stream.addTrack(sink.stream.getAudioTracks()[0]);
    window.fixture = {canvas, audio, source};
    window.testStart = performance.now();
    return stream;
}});
"""


def roundtrip(origin, token):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", args=["--disable-background-networking"])
        try:
            context = browser.new_context(viewport={"width": 1366, "height": 900})
            context.route(
                "**/*",
                lambda route: (
                    route.continue_() if route.request.url.startswith(origin + "/") else route.abort()
                ),
            )
            page = context.new_page()
            page.add_init_script(SOURCE)
            page.goto(origin)
            page.locator("#token").fill(token)
            page.locator("#login-form button").click()
            page.locator("#workspace-sidebar").wait_for()
            page.goto(origin + "/#videos/replay")
            scope = page.locator("#replay-studio")

            def click(name):
                scope.get_by_role("button", name=name, exact=True).click(timeout=7000)

            click("录播设置")
            expect(scope.locator("#replay-quota_gib")).to_have_value("50")
            expect(scope.locator("#replay-retention_days")).to_have_value("5")
            scope.locator("#replay-enabled").check()
            scope.locator("#replay-retention_days").fill("8")
            click("保存设置")
            with page.expect_response(lambda r: r.url.endswith("/replays/capture")) as opened:
                click("开始录播")
            assert opened.value.ok, opened.value.text()
            page.goto(origin + "/#videos")
            expect(page.get_by_text("录播中 · 结束录播", exact=True)).to_be_visible()
            page.goto(origin + "/#videos/replay")
            page.wait_for_function("window.testFrame > 20 && performance.now()-window.testStart>2600")
            with page.expect_response(lambda r: r.url.endswith("/replays/finish")) as finish:
                click("结束录播")
            assert finish.value.ok, finish.value.text()
            data = finish.value.json()
            assert data["recordings"][0]["segments"][0]["state"] == "ready", data["warning"]
            click("手动选段")
            scope.get_by_label("切片标题").fill("独立回看")
            scope.get_by_label("入点（秒）").fill("0.2")
            scope.get_by_label("出点（秒）").fill("1.8")
            with page.expect_response(lambda r: r.url.endswith("/replays/clips")) as saved:
                click("独立保存切片")
            status = saved.value.json()
            assert saved.value.ok, status
            clip = status["clips"][0]
            asset = next(a for a in status["space"]["assets"] if a["id"] == clip["asset_id"])
            expect(scope.get_by_text("复剪高光", exact=True)).to_be_visible()
            page.wait_for_function(
                """() => Array.from(document.querySelectorAll('#replay-studio video')).some(
              v => v.readyState>=1 && Math.abs(v.duration - 1.6)<0.2)""",
                timeout=7000,
            )
            page.goto(origin + "/#videos/replay/space")
            box = scope.get_by_label("选择 " + asset["name"], exact=True)
            expect(box).to_be_disabled()
            click("解除保护")
            box.check()
            page.once("dialog", lambda modal: modal.accept())
            with page.expect_response(lambda r: r.url.endswith("/replays/cleanup")) as result:
                click("清理所选（1）")
            assert result.value.json()["removed"] == [asset["id"]]
            expect(box).to_have_count(0)
            page.reload()
            click("录播设置")
            expect(scope.locator("#replay-retention_days")).to_have_value("8")
            page.goto("about:blank")
            context.close()
        finally:
            browser.close()


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="FFmpeg required")
def test_replay_browser(settings, monkeypatch):
    async def prepare(runtime):
        await runtime.live.control("start")

    def verify(runtime):
        status = runtime.replays.status()
        assert status.policy.retention_days == 8 and not status.clips
        assert not status.space.reserved_bytes
        assert status.recordings[0].state == "ended"

    run_schedule_studio(settings, monkeypatch, roundtrip, live_enabled=True, prepare=prepare, verify=verify)
