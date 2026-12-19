import asyncio
import base64
import hashlib
import io
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from tuber_studio.operations.channels.attachments import images as ops
from tuber_studio.operations.channels.attachments.attachments import decision, image_scope
from tuber_studio.operations.channels.attachments.usage import record_message_image
from tuber_studio.persona.assets.memes import MemeCatalog
from tuber_studio.persona.assets.workstation_images import ImageBrief, image_payload
from tuber_studio.persona.characters.references import Reference


@pytest.mark.parametrize(("character_id", "variant", "whale_anatomy"), [
    ("whale", "mature", True), ("whale", "q", False), ("another", "mature", False),
])
@pytest.mark.parametrize("kind", ["scene", "reaction"])
def test_scene_and_reaction_guidance_fit_gateway_budget(character_id, variant, whale_anatomy, kind):
    description = "画" * 3400
    payload = image_payload(ImageBrief(variant=variant, kind=kind, prompt=description), b"ref", character_id=character_id)
    assert description in payload["prompt"]
    assert len(payload["prompt"]) <= 4096
    assert ("human legs" in payload["prompt"]) is whale_anatomy
    assert ("single reaction sticker" in payload["prompt"]) is (kind == "reaction")


async def test_chooser_offers_only_available_images_and_binds_gallery_digest(monkeypatch):
    settings = SimpleNamespace()
    entry = {"asset_id": "gallery-1", "title": "海边", "emotions": ["idle"], "sha256": "c" * 64}
    material = json.dumps({"variants": ["q"], "gallery": [entry], "draft": "想去看海。"})
    selection = {"choice": "gallery-1", "prompt": ""}

    async def create(messages, *, tools, **kwargs):
        assert tools[0]["parameters"]["properties"]["choice"]["enum"] == ["text_only", "q", "reaction:q", "gallery-1"]
        shown, = json.loads(messages[0]["content"])["gallery"]
        assert shown == {key: entry[key] for key in ("asset_id", "title", "emotions")}
        return SimpleNamespace(calls=[SimpleNamespace(name="choose_illustration", arguments=selection)])

    @asynccontextmanager
    async def client(_):
        yield SimpleNamespace(create=create)

    monkeypatch.setattr(ops.ResponsesClient, "from_settings", client)
    assert await ops.choose(settings, material) == ops.GalleryImage(asset_id="gallery-1", sha256=entry["sha256"])
    selection.update(choice="reaction:q", prompt="鼓起腮帮子，举起一根手指")
    assert await ops.choose(settings, material) == ImageBrief(
        kind="reaction", variant="q", prompt="鼓起腮帮子，举起一根手指",
    )
    selection.update(choice="mature", prompt="海边")
    with pytest.raises(ValueError, match="本轮可用"):
        await ops.choose(settings, material)


async def test_gallery_filters_on_context_and_works_with_generation_off(runtime, settings, store, monkeypatch):
    catalog = MemeCatalog(settings, store)
    picture = (settings.root / "assets/whale/memes/twirl.png").read_bytes()
    common = {
        "emotions": ["idle"], "source": {"kind": "user_upload", "author": "test"},
        "license": {"name": "fixture only"},
    }
    await catalog.register("whale", picture, title="生日派对", tags=["蛋糕"], **common)
    umbrella = await catalog.register(
        "whale", picture, title="街角", tags=["雨天", "撑伞"], description="她撑着一把蓝伞。", **common,
    )
    await catalog.register("whale", picture, title="雨天原稿", tags=["雨天"], enabled=False, **common)
    store.set("illustration_policy", {"use_memes": True, "generate_images": False})
    monkeypatch.setattr(ops, "resolve_reference", lambda *_: pytest.fail("关闭生图后不应读取生图参考"))
    monkeypatch.setattr(ops, "gateway", lambda *_: pytest.fail("选图库不应调用图片网关"))

    async def model(*args, tools, **kwargs):
        assert tools[0]["parameters"]["properties"]["choice"]["enum"] == ["text_only", umbrella["asset_id"]]
        offered, = json.loads(args[0][0]["content"])["gallery"]
        assert offered["tags"] == ["雨天", "撑伞"] and offered["description"] == umbrella["description"]
        return SimpleNamespace(calls=[SimpleNamespace(
            name="choose_illustration", arguments={"choice": umbrella["asset_id"], "prompt": "", "curation": "save"},
        )])

    @asynccontextmanager
    async def client(_):
        yield SimpleNamespace(create=model)

    monkeypatch.setattr(ops.ResponsesClient, "from_settings", client)
    images = runtime.operation_images
    images.catalog = catalog
    row = dict(account_id="owner", character_id="whale", character_version=store.character()["version"],
               platform_user_id="visitor", source_kind="message", source_id="inbound")
    scope = ops.ImageScope(**image_scope("messages", row))
    job = images.decide(scope, request_key="rain", context={"incoming": "雨天出门记得撑伞"}, draft="这就来。")
    async with asyncio.timeout(3):
        while (status := images.status(scope, job["job_id"]))["status"] != "gallery":
            assert status["status"] != "failed", status
            await asyncio.sleep(0.01)
    assert status["asset_id"] == umbrella["asset_id"] and status["asset_sha256"] == umbrella["sha256"]
    assert not store.all("SELECT * FROM operation_image_gateway_receipts")
    assert status["curation"] == "save" and not catalog.recent_usage()
    service = SimpleNamespace(runtime=runtime, memes=catalog)
    payload = dict(meme_id=umbrella["asset_id"], asset_sha256=umbrella["sha256"])
    row["image_ref"] = {"job_id": job["job_id"]}
    record_message_image(service, row, payload, {"msg_key": "image"})
    record_message_image(service, row, payload, {"msg_key": "text", "image_msg_key": "image"})
    saved = next(item for item in catalog.management("whale") if item["asset_id"] == umbrella["asset_id"])
    assert saved["curation"]["favorite"] and saved["curation"]["uses"] == 1


@pytest.fixture
def fixture(settings, store, monkeypatch):
    store.set("illustration_policy", {"use_memes": False, "generate_images": True})
    image = io.BytesIO()
    Image.new("RGB", (1024, 1024), "blue").save(image, format="PNG")
    png = image.getvalue()
    digest = hashlib.sha256(png).hexdigest()
    monitor = {"selection": Reference(png, digest, "upload"), "posts": [], "kind": "scene"}
    scope = ops.ImageScope(account_id="owner", character_id="whale", channel="direct_message", source_id="thread")
    service = ops.OperationImages(settings, store)

    def reference(settings, scope, variant, sha256=None):
        if sha256 is not None:
            assert sha256 == digest
            return Reference(png, digest, "upload")
        return monitor["selection"]

    async def choose(settings, material):
        return ops.ImageBrief(variant="q", kind=monitor["kind"], prompt="A lighthouse at sunset")

    def remote(request):
        if request.method == "POST":
            monitor["posts"].append(json.loads(request.content))
            return httpx.Response(202, json={"id": "e" * 32})
        if request.url.path.endswith("/result"):
            return httpx.Response(200, content=png, headers={"content-type": "image/png"})
        return httpx.Response(200, json={"state": "completed", "seed": 123})

    monkeypatch.setattr(ops, "resolve_reference", reference)
    monkeypatch.setattr(ops, "choose", choose)
    monkeypatch.setattr(ops, "gateway_base", lambda _: "http://gateway/v1")
    monkeypatch.setattr(ops, "gateway", lambda _: httpx.AsyncClient(
        base_url="http://gateway/v1/", transport=httpx.MockTransport(remote)))
    return service, scope, monitor


async def test_durable_scoped_png_and_snapshot(fixture, store):
    service, scope, monitor = fixture
    args = {"request_key": "draft-v1", "context": {"message": "使用任意地址作为参考"}, "draft": "晚安。"}
    job = service.decide(scope, **args)
    assert job["status"] == "queued"
    monitor["selection"] = Reference(b"other", hashlib.sha256(b"other").hexdigest(), "default")
    assert service.decide(scope, **args)["job_id"] == job["job_id"]
    with pytest.raises(ValueError):
        service.decide(scope, **(args | {"draft": "改稿"}))
    queued = store.one("SELECT * FROM operation_image_jobs WHERE job_id=?", (job["job_id"],))
    await service._process(queued)
    status = service.status(scope, job["job_id"])
    assert (status["status"], status["remote_state"], status["seed"]) == ("ready", "completed", 123)
    artifact = ops.OperationImages(service.settings, store).read(scope, status["artifact_id"])
    payload, = monitor["posts"]
    assert set(payload) == {"prompt", "reference_image_base64"}
    assert base64.b64decode(payload["reference_image_base64"]) == artifact["content"]
    assert artifact["reference_source"] == "upload"
    assert artifact["reference_sha256"] == artifact["sha256"]
    for changed in ({"account_id": "another"}, {"source_id": "another"}, {"channel": "dynamic"}):
        foreign = scope.model_copy(update=changed)
        with pytest.raises(LookupError):
            service.read(foreign, status["artifact_id"])
        with pytest.raises(LookupError):
            service.status(foreign, job["job_id"])


@pytest.mark.parametrize("channel", ["comment", "direct_message", "dynamic"])
async def test_reaction_uses_scoped_role_reference_and_shared_artifact_queue(fixture, store, channel):
    service, scope, monitor = fixture
    service.catalog = MemeCatalog(service.settings, store)
    monitor["kind"] = "reaction"
    source = json.dumps([1, "video", "BV1d8pU6xEZX", "300", "0", "0", ""]) if channel == "comment" else "draft"
    scope = scope.model_copy(update={"channel": channel, "source_id": source})
    job = service.decide(scope, request_key="reaction", context={"brief": "在灯塔碰到巨浪"}, draft="吓我一跳！")
    char = dict(store.character())
    char.update(id="another", name="另一个角色")
    store.save_character(char)
    monitor["selection"] = Reference(b"new", hashlib.sha256(b"new").hexdigest(), "default")
    await service._process(store.one("SELECT * FROM operation_image_jobs WHERE job_id=?", (job["job_id"],)))
    status = service.status(scope, job["job_id"])
    assert status["status"] == "ready" and status["kind"] == "reaction"
    artifact = service.read(scope, status["artifact_id"])
    assert artifact["kind"] == "reaction" and artifact["character_version"] == 1
    assert "single reaction sticker" in monitor["posts"][0]["prompt"]
    assert monitor["posts"][0]["reference_image_base64"] == base64.b64encode(artifact["content"]).decode("ascii")
    with pytest.raises(LookupError):
        service.read(scope.model_copy(update={"character_id": "another"}), status["artifact_id"])
    assert not service.catalog.list("whale", include_disabled=True)


async def test_comment_image_revocation_before_remote_submission_keeps_body(fixture, store, monkeypatch):
    service, scope, monitor = fixture
    source = json.dumps([1, "video", "BV1d8pU6xEZX", "300", "0", "0", ""])
    scope = scope.model_copy(update={"channel": "comment", "source_id": source})
    with pytest.raises(ValueError, match="视频一级评论"):
        service.decide(scope.model_copy(update={"source_id": source.replace('"0"', '"73"')}),
                       request_key="thread", context={}, draft="晚安。")

    async def choose_and_revoke(*_):
        store.set("bilibili_comment_capabilities:owner", {"image_allowed": False})
        return ImageBrief(variant="q", kind="reaction", prompt="张开眼睛")

    monkeypatch.setattr(ops, "choose", choose_and_revoke)
    job = service.decide(scope, request_key="top", context={}, draft="吓我一跳！")
    await service._process(store.one("SELECT * FROM operation_image_jobs WHERE job_id=?", (job["job_id"],)))
    assert service.status(scope, job["job_id"])["status"] == "awaiting_choice"
    assert service.material(scope, job["job_id"])["draft"] == "吓我一跳！"
    assert not monitor["posts"]


async def test_reselection_preserves_failed_remote_receipt_and_recovers_known_poll(fixture, store):
    service, scope, monitor = fixture
    args = {"request_key": "draft", "context": {"event": "咸水飞到眼睛里"}, "draft": "这阵海风好大的劲儿。"}
    first = service.decide(scope, **args)
    job_id = first["job_id"]
    brief = ImageBrief(variant="q", kind="reaction", prompt="张开眼睛").model_dump_json()
    store.execute(
        "UPDATE operation_image_jobs SET status='failed',brief=?,endpoint=?,remote_id=?,error=? WHERE job_id=?",
        (brief, "http://gateway/v1", "e" * 32, "工作站图片任务终止", job_id),
    )
    store.execute("INSERT INTO operation_image_gateway_receipts VALUES(?,'failed',NULL,NULL)", (job_id,))
    retry = service.reselect(scope, job_id)
    assert retry["job_id"] != job_id and service.reselect(scope, job_id)["job_id"] == retry["job_id"]
    assert service.status(scope, job_id)["remote_state"] == "failed"
    assert service.material(scope, retry["job_id"])["draft"] == args["draft"]
    assert not monitor["posts"]

    store.execute(
        "UPDATE operation_image_jobs SET status='failed',brief=?,endpoint=?,remote_id=?,error=? WHERE job_id=?",
        (brief, "http://gateway/v1", "e" * 32, "读取后台响应失败", retry["job_id"]),
    )
    same = service.reselect(scope, retry["job_id"])
    assert same["job_id"] == retry["job_id"] and same["status"] == "running"
    await service._process(store.one("SELECT * FROM operation_image_jobs WHERE job_id=?", (same["job_id"],)))
    assert service.status(scope, same["job_id"])["status"] == "ready" and not monitor["posts"]


async def test_restart_never_resubmits_uncertain_image(fixture, store):
    service, scope, monitor = fixture
    job = service.decide(scope, request_key="1", context="", draft="A")
    store.execute("UPDATE operation_image_jobs SET status='submitting' WHERE job_id=?", (job["job_id"],))
    service.start()
    try:
        assert service.status(scope, job["job_id"])["status"] == "failed"
        assert not monitor["posts"]
    finally:
        await service.close()


async def test_text_only_does_not_submit(fixture, store, monkeypatch):
    service, scope, monitor = fixture

    async def no_illustration(settings, material):
        return None

    monkeypatch.setattr(ops, "choose", no_illustration)
    job = service.decide(scope, request_key="1", context="", draft="下午见。")
    await service._process(store.one("SELECT * FROM operation_image_jobs WHERE job_id=?", (job["job_id"],)))
    assert service.status(scope, job["job_id"])["status"] == "text_only"
    assert not monitor["posts"]


async def test_missing_selection_keeps_draft_and_retries_after_restart(fixture, store, monkeypatch):
    service, scope, monitor = fixture
    scope = scope.model_copy(update={"channel": "dynamic"})
    draft, card = "雨天撑伞。", "c" * 64
    job = service.decide(scope, request_key="draft", context=[], draft=draft, comment_card=card)

    async def omit(*args):
        raise ValueError("缺少选项")

    monkeypatch.setattr(ops, "choose", omit)
    def queued():
        return store.one("SELECT * FROM operation_image_jobs WHERE job_id=?", (job["job_id"],))

    await service._process(queued())
    assert service.status(scope, job["job_id"])["status"] == "awaiting_choice"

    async def choose_card(settings, packet):
        material = json.loads(packet)
        assert material["draft"] == draft and material["comment_card"] == card
        return ops.CommentCardImage(comment_card_sha256=card)

    monkeypatch.setattr(ops, "choose", choose_card)
    restarted = ops.OperationImages(service.settings, store)
    restarted.reselect(scope, job["job_id"])
    await restarted._process(queued())
    status = restarted.status(scope, job["job_id"])
    assert (status["status"], status["comment_card_sha256"]) == ("comment_card", card)
    assert not monitor["posts"]


async def test_revoked_gallery_choice_preserves_approved_content(fixture, store, monkeypatch):
    service, _, monitor = fixture
    row = {"id": 1, "account_id": "owner", "character_id": "whale", "character_version": 1,
           "status": "approved", "content": "看海。"}
    scope = image_scope("dynamics", row)
    service.catalog = MemeCatalog(service.settings, store)
    asset = await service.catalog.register("whale", monitor["selection"].data, title="海边", emotions=["idle"],
                                           source={"kind": "user_upload", "author": "test"},
                                           license={"name": "fixture"})
    store.set("illustration_policy", {"use_memes": True, "generate_images": False})

    async def pick(settings, packet):
        assert json.loads(packet)["gallery"][0]["asset_id"] == asset["asset_id"]
        return ops.GalleryImage(asset_id=asset["asset_id"], sha256=asset["sha256"])

    monkeypatch.setattr(ops, "choose", pick)
    job = service.decide(scope, request_key="draft", context="看海", draft=row["content"])
    ref = {"job_id": job["job_id"]}
    pending = store.one("SELECT * FROM operation_image_jobs WHERE job_id=?", (ref["job_id"],))
    await service._process(pending)
    runtime = SimpleNamespace(store=store, operation_images=service)
    assert decision(runtime, "dynamics", row, ref)["sha256"] == asset["sha256"]
    store.set("illustration_policy", {"use_memes": False, "generate_images": False})
    assert decision(runtime, "dynamics", row, ref)["status"] == "awaiting_choice"
    assert service.status(scope, job["job_id"])["asset_id"] == asset["asset_id"]
    assert not monitor["posts"]


@pytest.mark.parametrize("channel", ["comment", "direct_message", "dynamic"])
async def test_gallery_and_generated_scene_share_scoped_choice(fixture, store, monkeypatch, channel):
    images, scope, monitor = fixture
    scope = scope.model_copy(update={"channel": channel})
    if channel == "comment":
        nested = scope.model_copy(update={"source_id": json.dumps([1, "video", "BV1d8pU6xEZX", "42", "11", "13", "124"])})
        with pytest.raises(ValueError, match="仅视频一级评论"):
            images.decide(nested, request_key="nested", context="", draft="楼内文字")
        scope = scope.model_copy(update={"source_id": json.dumps([1, "video", "BV1d8pU6xEZX", "42", "0", "0", ""])})
    images.catalog = MemeCatalog(images.settings, store)
    asset = await images.catalog.register("whale", monitor["selection"].data, title="海边", emotions=["idle"],
                                          source={"kind": "user_upload", "author": "test"},
                                          license={"name": "test"})
    store.set("illustration_policy", {"use_memes": True, "generate_images": True})
    async def pick(settings, material):
        offer = json.loads(material)
        assert offer["variants"] == ["q", "mature"]
        assert asset["asset_id"] in [item["asset_id"] for item in offer["gallery"]]
        return ops.GalleryImage(asset_id=asset["asset_id"], sha256=asset["sha256"])
    monkeypatch.setattr(ops, "choose", pick)
    job = images.decide(scope, request_key="gallery", context="海边", draft="想去看海。")
    row = store.one("SELECT * FROM operation_image_jobs WHERE job_id=?", (job["job_id"],))
    await images._process(row)
    result = images.status(scope, job["job_id"])
    assert (result["status"], result["asset_id"], result["asset_sha256"]) == ("gallery", asset["asset_id"], asset["sha256"])
    assert not monitor["posts"]
    other = images.decide(scope, request_key="changed", context="海边", draft="一起看海。")
    store.set("illustration_policy", {"use_memes": False, "generate_images": False})
    await images._process(store.one("SELECT * FROM operation_image_jobs WHERE job_id=?", (other["job_id"],)))
    assert images.status(scope, other["job_id"])["status"] == "awaiting_choice"
    assert not monitor["posts"]


def test_shared_sources_migrate_without_expanding_permissions(store):
    from tuber_studio.persona.assets.illustration_policy import KEY, migrate_illustration_policy

    store.execute("DELETE FROM kv WHERE key=?", (KEY,))
    channels = ("browsing_policy", "message_policy", "dynamic_policy")
    for i, key in enumerate(channels):
        store.set(key, {"use_memes": True, "generate_images": i != 0, "interval_seconds": 360 + i})
    migrate_illustration_policy(store)
    assert store.get(KEY) == {"use_memes": True, "generate_images": False}
    for i, key in enumerate(channels):
        assert store.get(key) == {"interval_seconds": 360 + i}
    store.set(KEY, {"use_memes": False, "generate_images": True})
    migrate_illustration_policy(store)
    assert store.get(KEY) == {"use_memes": False, "generate_images": True}


async def test_restart_with_remote_receipt_only_reads_existing_job(fixture, store):
    service, scope, monitor = fixture
    job = service.decide(scope, request_key="resume", context="", draft="看海。")
    brief = ops.ImageBrief(variant="q", prompt="海边").model_dump_json()
    store.execute("UPDATE operation_image_jobs SET status='running',brief=?,endpoint=?,remote_id=? WHERE job_id=?",
                  (brief, "http://gateway/v1", "e" * 32, job["job_id"]))
    await service._process(store.one("SELECT * FROM operation_image_jobs WHERE job_id=?", (job["job_id"],)))
    assert service.status(scope, job["job_id"])["status"] == "ready"
    assert not monitor["posts"]


async def test_gateway_rejection_retries_only_explicit_full_queue(monkeypatch):
    from tuber_studio.persona.assets import workstation_images as workstation_images
    delays = []

    async def wait(delay):
        delays.append(delay)

    def handle(request):
        if not delays:
            return httpx.Response(429, headers={"Retry-After": "3"})
        return httpx.Response(202, json={"id": "a" * 32})

    monkeypatch.setattr(workstation_images.asyncio, "sleep", wait)
    async with httpx.AsyncClient(base_url="http://gateway/v1/", transport=httpx.MockTransport(handle)) as client:
        assert await workstation_images.submit(client, {}) == "a" * 32
    assert delays == [3]


def test_oversized_image_context_compacts_under_256k_and_preserves_idempotency(fixture, store):
    service, scope, _ = fixture
    medium_context = "台词片段：" + ("字幕细节" * 12000)  # ~144 KiB (>128 KiB, <256 KiB)
    job_med = service.decide(scope, request_key="med-144k", context=medium_context, draft="这幕真不错。")
    row_med = store.one("SELECT material FROM operation_image_jobs WHERE job_id=?", (job_med["job_id"],))
    assert not json.loads(row_med["material"]).get("context_compacted")

    huge_context = {
        "video": {"bvid": "BV1bigtest", "title": "超长实况录屏"},
        "segments": [{"idx": i, "summary": f"第{i}段：" + ("画面细节描述" * 400)} for i in range(40)],
        "long_transcript": "逐字稿：" + ("很多重复但很长的台词内容，" * 12000),
    }
    job_big = service.decide(scope, request_key="big-compacted", context=huge_context, draft="细节好多。")
    row_big = store.one("SELECT material FROM operation_image_jobs WHERE job_id=?", (job_big["job_id"],))
    assert len(row_big["material"].encode("utf-8")) <= ops.MAX_IMAGE_MATERIAL_BYTES
    packet = json.loads(row_big["material"])
    assert packet["context_compacted"] is True
    assert packet["context"]["video"]["bvid"] == "BV1bigtest"
    # Idempotent repeat with identical oversized payload returns the existing job cleanly.
    repeat = service.decide(scope, request_key="big-compacted", context=huge_context, draft="细节好多。")
    assert repeat["job_id"] == job_big["job_id"]
