"""Check the gallery from authenticated HTTP to the picker and the receipt transaction."""
import base64

import pytest
from fastapi.testclient import TestClient

from tuber_studio.app import create_app
from tuber_studio.operations.channels.attachments.usage import message_scope
from tuber_studio.persona.assets.meme_policy import CurationCommand, MemeGrant, admission
from tuber_studio.persona.assets.memes import MemeCatalog

PATH = "/api/v1/persona/memes"
ROLE = "whale"
META = dict(title="只在这里用", emotions=["cheerful"], source={"kind": "user_upload", "author": "画师"},
            license={"name": "测试许可"})
SCOPE = dict(account_id="active", character_id=ROLE, platform_user_id="someone")


class Offline:
    async def close(self):
        pass


def command(action, **options):
    return CurationCommand(character_id=ROLE, action=action, **options)


def ids(rows):
    return {item["asset_id"] for item in rows}


def test_private_upload_only_returns_to_verified_conversation(settings, monkeypatch):
    with TestClient(create_app(settings, Offline())) as client:
        assert client.get(PATH + "/private-targets").status_code == 401
        client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()
        messages = client.app.state.messages
        store = messages.store
        account = ["active"]
        monkeypatch.setattr(messages, "display_account_id", lambda: account[0])
        role = messages.runtime.character
        for index, peer in enumerate(["someone", "else"], 1):
            store.execute(
                "INSERT INTO dm_inbox(platform,account_id,message_id,platform_user_id,content,character_id,source_kind) "
                "VALUES('wire','active',?,?,?,?,'user')", (str(index), peer, "事件", role["id"]),
            )
            store.execute(
                "INSERT INTO dm_drafts(id,platform,account_id,platform_user_id,character_id,character_version,status) "
                "VALUES(?,'wire','active',?,?,?,'pending_review')", (index, peer, role["id"], role["version"]),
            )
        targets = {row["label"].split()[-1]: row["id"] for row in client.get(PATH + "/private-targets").json()["items"]}
        image = (settings.root / "assets/whale/sing_open.png").read_bytes()
        body = dict(**META, content_base64=base64.b64encode(image).decode())
        assert client.post(PATH, json=dict(**body, private_target="forged")).status_code == 400
        first = dict(**body, private_target=targets["someone"])
        result = client.post(PATH, json=first)
        assert result.status_code == 200, result.text
        item = result.json()
        key = item["asset_id"]
        assert item["access"]["private"] and item["usage_scope"] == "interaction_only"
        assert client.post(PATH, json=first).json()["asset_id"] == key
        assert client.post(PATH, json=body).status_code == 400
        assert client.post(PATH, json=dict(**body, private_target=targets["else"])).status_code == 400
        assert key in ids(client.get(PATH).json()["items"])
        assert key not in ids(client.get(PATH + "?picker=true").json()["items"])
        assert key in ids(client.get(PATH + "?message_draft_id=1").json()["items"])
        assert key not in ids(client.get(PATH + "?message_draft_id=2").json()["items"])
        if store.one("SELECT 1 FROM sqlite_master WHERE name='meme_gallery_fts'"):
            assert not store.one("SELECT 1 FROM meme_gallery_fts WHERE asset_id=?", (key,))
        route = PATH + "/" + key + "/curation"
        assert client.post(route, json={"action": "favorite", "character_id": "else"}).status_code == 409
        assert client.post(route, json=command("favorite").model_dump()).json()["curation"]["favorite"]
        assert client.post(route, json=command("revoke").model_dump()).status_code == 200
        assert key not in ids(client.get(PATH + "?message_draft_id=1").json()["items"])
        assert client.put(PATH + "/" + key, json={"enabled": True}).status_code == 400
        assert client.post(route, json=command("restore").model_dump()).json()["access"]["private"]
        assert client.put(PATH + "/" + key, json={"usage_scope": "all_channels"}).status_code == 400
        account[0] = "new"
        assert client.post(PATH, json=first).status_code == 400
        assert client.get(PATH + "?message_draft_id=1").status_code == 400
        assert not client.get(PATH + "/private-targets").json()["items"]


async def test_replay_receipt_owner_override_and_retained_history(settings, store):
    catalog = MemeCatalog(settings, store)
    content = (settings.root / "assets/whale/sing_open.png").read_bytes()
    grant = MemeGrant(tier="trusted", source_id="source")
    item = await catalog.register(ROLE, content, grant=grant, **META)
    key = item["asset_id"]
    scope = message_scope(SCOPE)
    catalog.record_usage(key, **scope)
    catalog.record_usage(key, **scope, receipt_key="delivery")
    catalog.record_usage(key, **scope, receipt_key="delivery")
    with pytest.raises(ValueError, match="跨角色"):
        catalog.record_usage(key, **(scope | {"session_key": "other"}), receipt_key="delivery")
    assert catalog.public_picker(ROLE)[0]["curation"]["uses"] == 1
    catalog.record_usage(key, **scope, receipt_key="next")
    assert catalog.eligible(ROLE, **scope)[0]["curation"]["favorite"]
    catalog.curate(key, command("organize", group="一起笑"))
    catalog.curate(key, command("unfavorite"))
    catalog = MemeCatalog(settings, store)
    catalog.record_usage(key, **scope, receipt_key="third", curation={"favorite": True})
    pref = catalog.management(ROLE)[0]["curation"]
    assert pref["group"] == "一起笑" and pref["managed_by"] == "owner" and not pref["favorite"]
    catalog.curate(key, command("release"))
    catalog.record_usage(key, **scope, receipt_key="fourth")
    pref = catalog.public_picker(ROLE)[0]["curation"]
    assert pref["favorite"] and pref["managed_by"] == "aqua" and pref["uses"] == 4
    catalog.curate(key, command("limit"))
    catalog.curate(key, command("block"))
    assert catalog.is_rejected(item["sha256"])
    with pytest.raises(ValueError, match="解除禁止"):
        catalog.delete(key)
    with pytest.raises(ValueError):
        catalog.curate(key, command("restore"), source_authorized=lambda _: False)
    assert catalog.curate(key, command("restore"), source_authorized=lambda _: True)["usage_scope"] == "interaction_only"
    assert not catalog.is_rejected(item["sha256"])
    assert catalog.revoke_source("source") == 1
    assert not catalog.public_picker(ROLE)
    with pytest.raises(ValueError):
        catalog.require_usage(key, **scope)
    with pytest.raises(ValueError, match="回执"):
        catalog.delete(key)
    catalog.record_usage(key, **scope, receipt_key="late", curation={"favorite": False})
    pref = catalog.management(ROLE)[0]["curation"]
    assert pref["uses"] == 5 and pref["favorite"]


async def test_deleted_private_asset_cannot_be_redirected(settings, store):
    catalog = MemeCatalog(settings, store)
    image = (settings.root / "assets/whale/sing_open.png").read_bytes()
    grant, _ = admission(origin="owner", authorized=True, license_name="本地", private=message_scope(SCOPE))
    key = (await catalog.register(ROLE, image, grant=grant, **META))["asset_id"]
    with pytest.raises(ValueError, match="原会话"):
        catalog.record_usage(key, **message_scope(SCOPE | {"platform_user_id": "else"}), receipt_key="bad")
    with pytest.raises(ValueError, match="不能自动更新"):
        catalog.update_labels(key, tags=["错误"], manual=False)
    catalog.curate(key, command("favorite"))
    catalog.enable(key, False)
    with pytest.raises(ValueError, match="收藏"):
        catalog.delete(key)
    catalog.curate(key, command("unfavorite"))
    catalog.delete(key)
    with pytest.raises(ValueError):
        await catalog.register(ROLE, image, grant=MemeGrant(tier="owner"), **META)


@pytest.mark.parametrize("label", ["未声明", "图包 (远程订阅)", "公开动态（待号主确认授权）"])
def test_historical_placeholders_do_not_grant_permission(label):
    grant, reason = admission(origin="subscription", authorized=True, license_name=label)
    assert grant is None and reason
