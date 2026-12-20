"""Read-only recovery of a single image comment, without platform writes."""

import asyncio
import json
import time

import pytest

from tests.support.operations_helpers import browsing as browsing
from tests.support.operations_helpers import finished
from tuber_studio.core.channel_plugins import VIDEO_COMMENT_CHANNEL
from tuber_studio.core.errors import PublishUncertain, UnknownPublication
from tuber_studio.infra.platforms.bilibili.account import PROFILE_CACHE_KEY
from tuber_studio.infra.platforms.bilibili.reconciliation import reconcile_comment
from tuber_studio.operations.discovery.publication.publisher import DiscoveryPublisher
from tuber_studio.persona.assets.memes import MemeCatalog

PICTURE = {"img_src": "https://i0.hdslb.com/bfs/new_dyn/sample.gif", "img_width": 24, "img_height": 16, "img_size": 1}


async def _uncertain(browsing, monkeypatch):
    catalog = MemeCatalog(browsing.settings, browsing.store)
    browsing.comments.memes = browsing.runtime.operation_images.catalog = catalog
    meme = await catalog.register(
        "whale", (browsing.settings.root / "assets/whale/cheerful.gif").read_bytes(),
        title="开心笑", emotions=["cheerful"], source={"kind": "user_upload", "author": "test"},
        license={"name": "fixture"},
    )
    browsing.store.set(PROFILE_CACHE_KEY, {
        "checked_at": time.time(), "profile": {"uid": "100", "vip_active": True, "level": 2},
    })
    await finished(browsing, preview=True)
    main = next(i for i in browsing.intents() if i["kind"] == "top_level")
    ref = {"asset_id": meme["asset_id"], "sha256": meme["sha256"]}
    identity = main["id"]
    browsing.review(identity, "edit", image_ref=ref)
    browsing.review(identity, "approve")

    async def send(target, text, *, image, prepare_authorized, on_uploaded, before_send):
        assert prepare_authorized() and image
        on_uploaded(PICTURE)
        before_send()
        browsing.adapter.sent.append((target, text))
        raise PublishUncertain("评论发布结果待核对")

    monkeypatch.setattr(browsing.adapter, "publish_top_level", send)
    with pytest.raises(UnknownPublication):
        await browsing.publish(identity)
    row = browsing.runtime.continuations.find("browsing", identity)
    attempt = browsing.operations.get_attempt(row["feedback"]["write_token"])
    assert attempt["resolved_status"] == "uncertain"
    upload = browsing.store.one("SELECT * FROM operation_image_uploads WHERE draft_id=?", (identity,))
    assert upload["write_token"] == attempt["token"] and upload["upload_hash"]
    remote = {
        "rpid": 721, "type": 1, "oid": 42, "root": 0, "parent": 0, "ctime": int(attempt["started_at"]),
        "member": {"mid": 100}, "content": {"message": main["text"], "pictures": [PICTURE]},
    }
    return identity, row["id"], remote, ref


@pytest.mark.parametrize("legacy", [False, True])
async def test_manual_resume_and_background_reconcile_settle_once_even_when_a_miss_arrives_late(
    browsing, monkeypatch, legacy,
):
    identity, continuation, remote, ref = await _uncertain(browsing, monkeypatch)
    store = browsing.store
    if legacy:
        store.execute("UPDATE operation_image_uploads SET write_token=NULL,upload_hash=NULL")
        store.execute("UPDATE browsing_intents SET target=json_set(target,'$.image_ref',json_object('job_id','old')) "
                      "WHERE id=?", (identity,))
        monkeypatch.setattr(browsing.runtime.operation_images, "status", lambda scope, job: {
            "asset_id": ref["asset_id"], "asset_sha256": ref["sha256"], "status": "gallery",
        })
    else:
        # Another upload of this asset was abandoned before admission.
        store.execute("INSERT INTO operation_image_uploads(channel,draft_id,asset_id,sha256,picture) "
                      "SELECT channel,draft_id,asset_id,sha256,'{}' FROM operation_image_uploads")
    entered, release = asyncio.Event(), asyncio.Event()

    async def read(path, params):
        assert path == "/x/v2/reply" and params["oid"] == "42"
        if not entered.is_set():
            entered.set()
            await release.wait()
            return {"replies": []}
        return {"replies": [remote]}

    async def reconcile(target, **options):
        assert target["uploaded_picture"] == PICTURE and "image_ref" not in target
        return await reconcile_comment(read, target, **options)

    async def visible(target, receipt):
        assert receipt["rpid"] == "721"
        return {"status": "public_visible", "auth_visible": True, "anon_visible": True}

    monkeypatch.setattr(browsing.adapter, "reconcile_publication", reconcile, raising=False)
    monkeypatch.setattr(browsing.adapter, "verify_publication", visible, raising=False)
    restarted = DiscoveryPublisher(browsing)
    late = asyncio.create_task(restarted._reconcile(identity))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        result = await browsing.resume_continuation(identity, continuation)
    finally:
        release.set()
    assert (await late)["receipt"] == result["receipt"]
    assert result["status"] == "published" and result["receipt"]["image_ref"] == ref
    row = store.one("SELECT status,visibility,receipt FROM browsing_intents WHERE id=?", (identity,))
    assert row["status"] == "published" and row["visibility"] == "public_visible"
    assert json.loads(row["receipt"])["rpid"] == "721"
    assert browsing.runtime.continuations.find("browsing", identity)["state"] == "completed"
    monkeypatch.setattr(browsing.publication, "_publication_context", lambda *_: pytest.fail("stale action prepared"))
    with pytest.raises(ValueError, match="已完成"):
        await browsing.resume_continuation(identity, continuation)
    assert len(store.all("SELECT * FROM operation_write_resolutions")) == 1
    assert len(store.all("SELECT * FROM meme_usage_log WHERE receipt_key='721'")) == 1
    assert len(browsing.adapter.sent) == 1


async def test_missing_corrupt_or_unbound_uploads_never_fall_back_to_caption(browsing, monkeypatch):
    identity, continuation, _, _ = await _uncertain(browsing, monkeypatch)
    store = browsing.store

    async def fail(*args, **kwargs):
        pytest.fail("no trusted picture for this write")

    monkeypatch.setattr(browsing.adapter, "reconcile_publication", fail, raising=False)
    original = store.one("SELECT * FROM operation_image_uploads WHERE draft_id=?", (identity,))
    for sql in (
        "UPDATE operation_image_uploads SET picture='{}'",
        "UPDATE operation_image_uploads SET write_token='different'",
        "UPDATE operation_image_uploads SET write_token=NULL,upload_hash=NULL",
        "UPDATE operation_image_uploads SET sha256='wrong'",
        "DELETE FROM operation_image_uploads",
    ):
        store.execute("DELETE FROM operation_image_uploads")
        store.execute("INSERT INTO operation_image_uploads(channel,draft_id,asset_id,sha256,picture,write_token,upload_hash) "
                      "VALUES(:channel,:draft_id,:asset_id,:sha256,:picture,:write_token,:upload_hash)", original)
        store.execute(sql)
        if sql.endswith("upload_hash=NULL"):
            store.execute("INSERT INTO operation_image_uploads(channel,draft_id,asset_id,sha256,picture) "
                          "SELECT channel,draft_id,asset_id,sha256,picture FROM operation_image_uploads")
        result = await browsing.resume_continuation(identity, continuation)
        assert result["status"] == "publish_uncertain"
        assert result["continuation"]["feedback"]["last_check"]["reason"] == "image_receipt_required"
    assert len(browsing.adapter.sent) == 1
    assert store.all("SELECT * FROM operation_write_resolutions") == []


async def test_unchanged_readback_is_coalesced_until_new_evidence_arrives(browsing, monkeypatch):
    identity, continuation, _, _ = await _uncertain(browsing, monkeypatch)
    initial = browsing.runtime.continuations.find("browsing", identity)
    prior = [s for s in initial["revisions"] if s["phase"] == "reconciliation"]
    assert len(prior) == 1  # Initial read after the lost response.
    results = iter((19, 19, 19, 20))
    times = iter((11, 12, 13, 14))

    async def miss(*args, **kwargs):
        return {"status": "not_found", "coverage": {"records": next(results)}, "checked_at": next(times)}

    monkeypatch.setattr(browsing.adapter, "reconcile_publication", miss, raising=False)
    for observations, expected, stamp in ((1, 1, 11), (2, 1, 12), (3, 1, 13), (1, 2, 14)):
        result = await browsing.resume_continuation(identity, continuation)
        row = result["continuation"]
        history = [s for s in row["revisions"] if s["phase"] == "reconciliation"]
        assert history[:1] == prior
        assert len(history) == len(prior) + expected
        current = row["feedback"]["last_check"]
        assert (current.get("observations", 1), current["checked_at"]) == (observations, stamp)
        assert row["state"] == "needs_reconciliation"
    assert len(browsing.adapter.sent) == 1


async def test_admitted_upload_rebuilds_interrupted_continuation_without_retry(browsing, monkeypatch):
    identity, continuation, _, _ = await _uncertain(browsing, monkeypatch)
    store = browsing.store
    store.execute("DELETE FROM operation_continuations WHERE id=?", (continuation,))
    reads = []

    async def reconcile(target, **options):
        reads.append(target["uploaded_picture"])
        return {"status": "not_found"}

    monkeypatch.setattr(browsing.adapter, "reconcile_publication", reconcile, raising=False)
    assert await DiscoveryPublisher(browsing)._reconcile(identity) is None
    rebuilt = browsing.runtime.continuations.find("browsing", identity)
    assert reads == [PICTURE] and rebuilt["state"] == "needs_reconciliation"
    assert rebuilt["feedback"]["write_token"] == store.one("SELECT token FROM account_writes")["token"]
    assert len(browsing.adapter.sent) == 1 and not store.all("SELECT * FROM operation_write_retries")


async def test_disabled_or_failed_channel_and_changed_credentials_keep_original_attempt(browsing, monkeypatch):
    identity, continuation, _, _ = await _uncertain(browsing, monkeypatch)
    registry = browsing.runtime.plugins.get_registry("channel")
    channel = VIDEO_COMMENT_CHANNEL
    calls = []

    async def broken(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("private failure")
        browsing.bilibili_account.credentials = {"sessdata": "changed"}
        return {"status": "not_found"}

    monkeypatch.setattr(browsing.adapter, "reconcile_publication", broken, raising=False)
    registry.set_enabled(channel, False)
    assert (await browsing.resume_continuation(identity, continuation))["status"] == "publish_uncertain"
    assert not calls
    registry.set_enabled(channel, True)
    result = await browsing.resume_continuation(identity, continuation)
    assert result["continuation"]["feedback"]["last_check"]["reason"] == "channel_failed"
    assert next(p for p in registry.list_health() if p.plugin_id == channel).status == "degraded"
    with pytest.raises(ValueError, match="原账号"):
        await browsing.resume_continuation(identity, continuation)
    assert len(browsing.adapter.sent) == 1 and len(calls) == 2
    assert browsing.store.all("SELECT * FROM operation_write_resolutions") == []
