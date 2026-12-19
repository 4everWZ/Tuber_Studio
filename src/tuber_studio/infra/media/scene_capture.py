"""Produce a PNG using only the bundled renderer and a server-filtered scene."""

import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


def render_scene(scene: dict, lens: str) -> bytes:
    root = Path(__file__).resolve().parents[2] / "web_dist"
    origin = "http://127.0.0.1"
    purpose = scene["purpose"]

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc != "127.0.0.1" or url.scheme != "http" or route.request.method != "GET":
            route.abort()
        elif url.path == "/overlay":
            route.fulfill(path=root / "overlay.html")
        elif url.path == f"/api/v1/persona/home/scenes/{purpose}":
            route.fulfill(json=scene)
        elif re.fullmatch(r"/static/bundle/[\w.-]+\.(js|css)", url.path):
            path = root / "bundle" / Path(url.path).name
            route.fulfill(path=path, content_type="text/javascript" if path.suffix == ".js" else "text/css")
        else:
            route.abort()

    options = {}
    if binary := os.getenv("REMOTION_BROWSER_EXECUTABLE"):
        options["executable_path"] = binary
    elif sys.platform == "win32":
        options["channel"] = "msedge"
    with sync_playwright() as pw:
        browser = pw.chromium.launch(**options, args=["--disable-background-networking"])
        try:
            context = browser.new_context(
                viewport={"width": 1280, "height": 720}, reduced_motion="reduce", service_workers="block",
            )
            context.route("**/*", serve)
            page = context.new_page()
            page.set_default_timeout(8000)
            page.goto(f"{origin}/overlay?home={purpose}&shot={lens}&version={scene['version']}")
            return page.locator(f'canvas[data-lens="{lens}"]').screenshot(type="png")
        finally:
            browser.close()
