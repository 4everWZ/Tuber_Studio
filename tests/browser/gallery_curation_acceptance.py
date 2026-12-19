"""Real gallery browser flow using local assets and confirmed-receipt fixtures."""

import io
import json
import random
import time
import zipfile

from PIL import Image
from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_browser_studio
from tests.support.fake_bilibili import ControlledPlatform


class BrowserInspector:
    async def inspect(self, content, *, mime=None):
        with Image.open(io.BytesIO(content)) as image:
            extension = {"JPEG": "jpg", "PNG": "png", "GIF": "gif", "WEBP": "webp"}[image.format]
            frames = getattr(image, "n_frames", 1)
            image.load()
            return {
                "mime_type": Image.MIME[image.format], "extension": extension,
                "width": image.width, "height": image.height, "frames": frames, "animated": frames > 1,
            }


def image_bytes(seed):
    rng = random.Random(seed)
    image = Image.new("RGB", (128, 128))
    image.putdata([tuple(rng.randrange(256) for _ in range(3)) for _ in range(128 * 128)])
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def pack_bytes(entries):
    members, manifest = {}, []
    for index, (title, license_name, seed) in enumerate(entries):
        name = f"fixture-{index}.png"
        members[name] = image_bytes(seed)
        item = {"path": name, "title": title, "emotions": ["cheerful"], "author": "测试素材作者"}
        if license_name:
            item["license"] = {"name": license_name}
        manifest.append(item)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
        archive.writestr("manifest.json", json.dumps({"entries": manifest}, ensure_ascii=False))
    return output.getvalue()


def browser_roundtrip(origin, token):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", args=["--disable-background-networking"])
        try:
            context = browser.new_context(viewport={"width": 1440, "height": 1000})
            context.route("**/*", lambda route: (
                route.continue_() if route.request.url.startswith(origin + "/") else route.abort()
            ))
            page = context.new_page()
            page.set_default_timeout(15000)
            page.goto(origin)
            page.locator("#token").fill(token)
            page.locator("#login-form button").click()
            page.locator("#operator-chat-input").wait_for()
            page.goto(origin + "/#assets")
            expect(page.get_by_role("heading", name="采集与整理")).to_be_visible()

            def card(title):
                return page.locator("[data-gallery-asset]").filter(has=page.get_by_role("heading", name=title, exact=True))

            # Verified repeated use drives Aqua's own collection independently of Chat.
            page.get_by_role("button", name="Aqua 自主整理", exact=True).click()
            automatic = card("回执夹具常用表情")
            expect(automatic).to_contain_text("Aqua 自主整理")
            expect(automatic).to_contain_text("已送达 3 次")
            page.get_by_role("button", name="全部素材", exact=True).click()

            # A licensed pack enters the library in one operation; missing permission
            # has a separate review path.
            page.get_by_text("导入 ZIP 图包", exact=True).click()
            pack = page.locator("form").filter(has=page.locator("select[name=tag_mode]"))
            expect(pack.locator("input[name=auto_approve]")).to_be_checked()
            pack.locator("input[name=file]").set_input_files({
                "name": "isolated-fixtures.zip",
                "mimeType": "application/zip",
                "buffer": pack_bytes([
                    ("自动入库夹具", "本地测试许可", 12),
                    ("需核准夹具", "", 13),
                ]),
            })
            pack.locator("select[name=tag_mode]").select_option("trust_manifest")
            with page.expect_response(lambda response: response.url.endswith("/import-pack")) as imported:
                pack.get_by_role("button", name="导入图包").click()
            assert imported.value.ok, imported.value.text()
            result = imported.value.json()
            assert result["auto_approved"] == 1 and result["added_inbox"] == 1, result
            asset = card("自动入库夹具")
            expect(asset).to_contain_text("核准图包")
            expect(asset.locator("img")).to_be_visible()

            asset.get_by_role("button", name="收藏", exact=True).click()
            expect(asset.get_by_role("button", name="取消收藏", exact=True)).to_be_visible()
            page.get_by_role("button", name="收藏", exact=True).first.click()
            expect(asset).to_be_visible()
            asset.get_by_role("button", name="交还自主整理").click()
            expect(asset).to_have_count(0)
            page.get_by_role("button", name="全部素材", exact=True).click()
            asset.get_by_role("button", name="切换为仅互动").click()
            expect(asset).to_contain_text("限用")
            asset.get_by_text("整理与使用授权", exact=True).click()
            asset.get_by_role("button", name="撤回使用授权").click()
            expect(asset).to_contain_text("授权已撤回")
            asset.get_by_role("button", name="恢复原许可范围").click()
            expect(asset).to_contain_text("限用")
            page.once("dialog", lambda dialog: dialog.accept())
            asset.get_by_role("button", name="禁止并阻止再采集").click()
            expect(asset).to_contain_text("已禁止")
            asset.get_by_role("button", name="恢复原许可范围").click()
            expect(asset).to_contain_text("限用")

            # A second navigation reads the persisted state, including access and preference.
            page.reload()
            expect(asset).to_contain_text("限用")
            expect(asset.get_by_role("button", name="收藏", exact=True)).to_be_visible()

            page.get_by_role("tab", name="待审与处理", exact=False).click()
            candidate = page.locator("[data-inbox-item]").filter(has=page.locator("input[name=inbox_title][value='需核准夹具']"))
            expect(candidate).to_have_count(1)
            expect(candidate.get_by_role("button", name="批准入库")).to_be_disabled()
            candidate.get_by_role("button", name="忽略本次").click()
            expect(candidate).to_have_count(0)
            page.get_by_role("button", name="忽略与禁止记录", exact=False).click()
            handled = page.locator("[data-inbox-item]").filter(has_text="已忽略")
            expect(handled).to_have_count(1)
            handled.get_by_role("button", name="撤销处理").click()
            expect(handled).to_have_count(0)
            page.get_by_role("button", name="需号主判断", exact=False).click()
            expect(candidate).to_have_count(1)
            page.once("dialog", lambda dialog: dialog.accept())
            candidate.get_by_role("button", name="禁止再采集").click()
            expect(candidate).to_have_count(0)
            page.get_by_role("button", name="忽略与禁止记录", exact=False).click()
            prohibited = page.locator("[data-inbox-item]").filter(has_text="已禁止")
            expect(prohibited).to_have_count(1)
            prohibited.get_by_role("button", name="撤销处理").click()
            expect(prohibited).to_have_count(0)
            page.get_by_role("button", name="需号主判断", exact=False).click()
            expect(candidate).to_have_count(1)
            candidate.get_by_label("补充许可名称").fill("本地测试许可")
            candidate.get_by_label("许可依据").fill("夹具作者已授权")
            candidate.get_by_role("button", name="批准入库").click()
            expect(candidate).to_have_count(0)
            page.get_by_role("tab", name="图库与收藏").click()
            expect(card("需核准夹具")).to_be_visible()

            # Owner uploads a conversation-limited image. Public pickers and a
            # different direct-message conversation must never offer it.
            page.get_by_text("导入图片", exact=True).click()
            form = page.locator("[data-meme-upload]")
            form.get_by_label("素材保存范围").select_option(label="限原会话 · bilibili · 原会话夹具")
            form.locator("input[name=file]").set_input_files({
                "name": "private.png", "mimeType": "image/png", "buffer": image_bytes(14),
            })
            form.get_by_label("名称（单张选填）").fill("原会话私图")
            form.get_by_label("来源作者").fill("测试作者")
            form.get_by_label("许可名称", exact=True).fill("本地测试许可")
            form.get_by_role("button", name="上传到图库").click()
            expect(card("原会话私图")).to_contain_text("限原会话")
            public = page.request.get(origin + "/api/v1/persona/memes?picker=true").json()
            assert all(item["title"] != "原会话私图" for item in public["items"])

            page.goto(origin + "/#messages")
            page.locator("[data-drafts] button").filter(has_text="其他会话夹具").click()
            page.locator("[data-pick-meme]").click()
            picker = page.locator("dialog[open]")
            expect(picker.locator("[data-picker-state]")).to_contain_text("张可用图片")
            expect(picker.get_by_role("button", name="选用原会话私图")).to_have_count(0)
            picker.get_by_role("button", name="关闭选图").click()
            page.locator("[data-drafts] button").filter(has_text="原会话夹具").click()
            page.locator("[data-pick-meme]").click()
            picker.get_by_role("button", name="选用原会话私图").click()
            expect(page.locator("[data-meme-image]")).to_be_visible()
        finally:
            browser.close()


def test_gallery_curation_browser(settings, monkeypatch):
    adapter = ControlledPlatform()

    async def prepare(runtime):
        catalog = runtime.meme_harvester.catalog
        # The local browser fixture uses a Windows selector loop, which cannot
        # spawn the native inspector's subprocess; the Pillow fixture decodes
        # images in-process. Native byte validation has separate domain tests.
        catalog.inspector = BrowserInspector()
        item = await catalog.register(
            "whale", image_bytes(11), title="回执夹具常用表情",
            emotions=["cheerful"], source={"kind": "user_upload", "author": "测试作者"},
            license={"name": "本地测试许可"},
        )
        for index in range(3):
            catalog.record_usage(item["asset_id"], account_id="test-account", character_id="whale",
                                 channel="fixture", session_key="example", receipt_key=f"confirmed-fixture-{index}")

    def verify(runtime):
        items = runtime.meme_harvester.catalog.management("whale")
        assert any(asset["title"] == "需核准夹具" for asset in items)
        private = next(asset for asset in items if asset["title"] == "原会话私图")
        row = runtime.store.one("SELECT meme_id,status FROM dm_drafts WHERE platform_user_id='6101'")
        assert row == {"meme_id": private["asset_id"], "status": "pending_review"}
        assert not runtime.store.one("SELECT meme_id FROM dm_drafts WHERE platform_user_id='6102'")["meme_id"]
        assert not adapter.sent

    def bind(state, _adapter, _monkeypatch):
        service = state.messages
        service.active_credential = service.account.credentials
        service.active_account_id = "100"
        role = state.runtime.character
        now = time.time()
        for uid, name in [("6101", "原会话夹具"), ("6102", "其他会话夹具")]:
            source, _ = service.ingest({
                "message_id": f"message-{uid}", "platform_user_id": uid,
                "display_name": name, "account_id": "100", "text": "你好", "timestamp": now,
            })
            audit = json.dumps({"generation_identity": state.runtime.identity_snapshot(role, "100")})
            state.store.execute(
                "INSERT INTO dm_drafts(platform,platform_user_id,display_name,source_kind,source_id,character_id,"
                "character_version,status,text,answer_check,account_id,created_at,updated_at) "
                "VALUES('bilibili',?,?,'message',?,?,?,'pending_review',?,?,?,?,?)",
                (uid, name, source, role["id"], role["version"], "好呀", audit, "100", now, now),
            )

    run_browser_studio(settings, monkeypatch, adapter, browser_roundtrip, bind=bind, prepare=prepare, verify=verify)
