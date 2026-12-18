"""Local Studio fixture shared by browser acceptance flows."""

import asyncio
import socket

import uvicorn

from tests.support.fake_bilibili import ControlledPlatform
from tuber_studio.app import create_app


def run_schedule_studio(settings, monkeypatch, check, *args, live_enabled=False, verify=None, prepare=None):
    run_browser_studio(
        settings, monkeypatch, ControlledPlatform(), check, *args,
        live_enabled=live_enabled, verify=verify, prepare=prepare,
    )


def run_browser_studio(
    settings, monkeypatch, adapter, check, *args, live_enabled=False, verify=None, prepare=None, bind=None,
):
    token = "isolated-schedule-browser"
    monkeypatch.setenv("TUBER_ADMIN_TOKEN", token)
    settings.admin_token = token
    settings.data["features"]["live_enabled"] = live_enabled

    async def serve():
        app = create_app(settings, adapter=adapter)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            server = uvicorn.Server(
                uvicorn.Config(app, log_level="error", access_log=False, timeout_graceful_shutdown=2)
            )
            running = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                while not server.started:
                    if running.done():
                        await running
                        raise RuntimeError("Studio exited before accepting connections")
                    await asyncio.sleep(0.02)
                origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
                if bind:
                    bind(app.state, adapter, monkeypatch)
                if prepare:
                    await prepare(app.state.runtime)
                await asyncio.to_thread(check, origin, token, *args)
                if verify:
                    verify(app.state.runtime)
            finally:
                server.should_exit = True
                await running

    # Edge resets pooled sockets on exit. Windows Proactor transports can lose the
    # disconnect notification. Keep this fixture local to these tests and let
    # Playwright manage its subprocesses in its own thread and event loop.
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(serve())
