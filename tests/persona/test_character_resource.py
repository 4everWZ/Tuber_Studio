"""Isolated cross-entry checks for character revision and task-authority boundaries."""

import asyncio
import json
import sqlite3
from contextlib import closing
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from tuber_studio.app import create_app
from tuber_studio.core.store import CharacterConflict, Store, dump, editable_character
from tuber_studio.persona.characters.resource import CharacterResource


async def change(resource, patch, *, revision=None, proposal=None, verify=lambda: None, **options):
    cid = resource.active_resource_id()
    return await resource.apply(
        cid, patch, expected_revision=revision or resource.snapshot(cid).revision,
        proposal_id=proposal or uuid4().hex, verify=verify, **options,
    )


async def test_workbench_and_resource_share_revision_history_and_authority(settings):
    app = create_app(settings)
    runtime, store = app.state.runtime, app.state.store
    resource = CharacterResource(runtime)
    cid = resource.active_resource_id()
    path = f"/api/v1/persona/characters/{cid}"
    original_version = runtime.character["version"]
    runtime.operations.configure({"enabled": True}, account_id="100", character=runtime.character)
    task_id = str(uuid4())
    runtime.tasks.create(task_id, "已排队任务")
    store.execute("INSERT INTO relations VALUES(?,?,?)", (cid, 1, dump({"affinity": 7})))
    store.execute(
        "INSERT INTO drafts(comment_id,text,status,character_id,character_version,receipt) VALUES(?,?,?,?,?,?)",
        (1, "已送达", "published", cid, original_version, dump({"sent": True})),
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://studio.test",
            headers={"Authorization": "Bearer " + settings.admin_token},
        ) as client:
            original = (await client.get(path)).raise_for_status()
            initial = resource.snapshot(cid)
            assert original.headers["etag"] == f'"{initial.revision}"'
            patch = {"core.background": "住在山顶。", "core.stance": "依据实际观测。", "speaking_style": "轻声慢说。"}
            plan = resource.preview(cid, patch)
            assert "停用" in str(plan.impacts) and "授权" in str(plan.impacts)
            assert runtime.operations.policy()["enabled"] and runtime.tasks.executable(task_id)
            receipt = await change(resource, patch)
            assert receipt.changes == plan.changes
            assert not runtime.operations.policy()["enabled"] and not runtime.tasks.executable(task_id)
            assert runtime.tasks.current(task_id)["id"] == task_id
            updated = (await client.get(path)).raise_for_status()
            assert updated.json()["core"] == original.json()["core"] | {"background": "住在山顶。", "stance": "依据实际观测。"}
            assert updated.headers["etag"] == f'"{receipt.revision}"'
            assert (await client.put(path, headers={"If-Match": original.headers["etag"]},
                                     json=original.json())).status_code == 412

            manual = (await client.put(path, headers={"If-Match": updated.headers["etag"]},
                                       json=updated.json() | {"speaking_style": "轻快。", "core": updated.json()["core"] | {
                                           "stance": "只引用已经核实的观测。"}})).raise_for_status()
            assert resource.snapshot(cid).values["speaking_style"] == "轻快。"
            assert resource.snapshot(cid).values["core.stance"] == "只引用已经核实的观测。"
            latest, prior = resource.history(cid)
            assert manual.headers["etag"] == f'"{latest.revision}"'
            assert latest.origin == "manual" and latest.can_undo and not prior.can_undo
            with pytest.raises(CharacterConflict):
                await change(resource, patch, revision=receipt.revision)
            with pytest.raises(CharacterConflict):
                resource.preview(cid, {}, undo_revision=prior.revision)
            undo = await change(resource, {}, undo_revision=latest.revision, proposal="undo-1")
            assert undo.revision != prior.revision and not undo.can_undo
            assert (await client.get(path)).json() == updated.json()
            assert await change(resource, {}, undo_revision=latest.revision, proposal="undo-1") == undo
            assert len(resource.history(cid)) == 3
            assert not runtime.operations.policy()["enabled"]
            assert runtime.character["version"] == original_version
            assert store.relationship(cid, 1) == {"affinity": 7}
            assert json.loads(store.one("SELECT receipt FROM drafts WHERE comment_id=1")["receipt"]) == {"sent": True}
    finally:
        store.close()


async def test_temporary_read_and_expiry_survive_restart_without_plugin(runtime, store, settings):
    resource = CharacterResource(runtime)
    resource.editor.on_change = AsyncMock()
    cid = resource.active_resource_id()
    old = resource.snapshot(cid)
    temporary = await change(resource, {"speaking_style": "短句。"}, duration_minutes=1)
    assert resource.snapshot(cid).expires_at == temporary.expires_at
    assert runtime.character["speaking_style"] == "短句。"
    assert store.character_edit_state(cid).base["speaking_style"] == old.values["speaking_style"]
    with pytest.raises(CharacterConflict):
        resource.preview(cid, {"speaking_style": "长句。"}, duration_minutes=5)
    # Open an isolated copy through the ordinary Store, with neither Chat nor the plugin loaded.
    database = settings.runtime / "restarted.sqlite3"
    with closing(sqlite3.connect(database)) as copy:
        store.db.backup(copy)
    restarted = Store(database, [])
    try:
        assert restarted.character()["speaking_style"] == "短句。"
        restarted.execute("UPDATE character_overrides SET expires_at=0")
        assert restarted.character()["speaking_style"] == old.values["speaking_style"]
        restored = restarted.character_edit_state(cid)
        assert restored.revision not in {old.revision, temporary.revision}
        assert restored.expires_at is None
        assert restarted.character_edits(cid)[0]["origin"] == "expired"
        assert restarted.character_edits(cid)[1]["proposal_id"] == temporary.proposal_id
    finally:
        restarted.close()

    runtime.operations.configure({"enabled": True}, account_id="100", character=runtime.character)
    store.execute("UPDATE character_overrides SET expires_at=0")
    await resource.expire()
    await resource.expire()
    resource.editor.on_change.assert_awaited_once_with(cid)
    assert not runtime.operations.policy()["enabled"]
    assert resource.snapshot(cid).values == old.values
    assert [r.origin for r in resource.history(cid)] == ["expired", "resource"]


async def test_temporary_edit_undo_and_intervening_manual_save_never_promote_overlay(runtime, store):
    resource = CharacterResource(runtime)
    cid = resource.active_resource_id()
    original = resource.snapshot(cid)
    temporary = await change(resource, {"core.identity": "临时身份。"}, duration_minutes=1)
    await change(resource, {}, undo_revision=temporary.revision)
    assert resource.snapshot(cid).values == original.values
    temporary = await change(resource, {"core.identity": "第二次临时身份。"}, duration_minutes=1)
    card, revision = resource.editor.read(cid)
    card["core"]["background"] = "持久背景。"
    await resource.editor.save_manual(cid, card, revision)
    assert runtime.character["core"]["identity"] == original.values["core.identity"]
    assert runtime.character["core"]["background"] == "持久背景。"
    assert resource.snapshot(cid).expires_at is None
    assert not store.one("SELECT * FROM character_overrides")
    await resource.expire()
    with pytest.raises(CharacterConflict):
        await change(resource, {}, undo_revision=temporary.revision)
    await change(resource, {}, undo_revision=resource.snapshot(cid).revision)
    assert resource.snapshot(cid).values == original.values


async def test_temporary_scope_cannot_be_ended_by_an_unrelated_proposal_or_display_edit(runtime, store):
    resource = CharacterResource(runtime)
    resource.editor.on_change = AsyncMock()
    cid = resource.active_resource_id()
    before = resource.snapshot(cid)
    temporary = await change(resource, {"speaking_style": "临时语气。"}, duration_minutes=5)
    runtime.operations.configure({"enabled": True}, account_id="100", character=runtime.character)
    current = runtime.character
    card, revision = resource.editor.read(cid)
    await resource.editor.save_manual(cid, card | {"display_name": "临时名牌"}, revision)
    resource.editor.on_change.assert_awaited_once_with(cid)
    with pytest.raises(CharacterConflict):
        await resource.editor.save_manual(cid, card, revision)
    assert resource.history(cid)[0].can_undo
    assert resource.preview(cid, {}, undo_revision=temporary.revision).changes[0].after == before.values["speaking_style"]
    assert current == runtime.character
    assert runtime.operations.policy()["enabled"]
    assert resource.snapshot(cid).expires_at == temporary.expires_at
    with pytest.raises(CharacterConflict):
        await change(resource, {"core.background": "另一个字段。"})
    edited = await change(resource, {"speaking_style": "永久调整。"})
    assert resource.snapshot(cid).expires_at is None
    assert not runtime.operations.policy()["enabled"]
    await change(resource, {}, undo_revision=edited.revision)
    assert resource.snapshot(cid).values == before.values
    assert store.display_name(cid) == "临时名牌"
    await change(resource, {"speaking_style": "又一次临时语气。"}, duration_minutes=5)
    restored = await change(resource, {"speaking_style": before.values["speaking_style"]})
    assert not restored.can_undo and resource.snapshot(cid).expires_at is None


async def test_legacy_defaults_and_credential_projection(runtime, store):
    resource = CharacterResource(runtime)
    cid = resource.active_resource_id()
    imported = store.character()
    aliases = imported.pop("aliases")
    imported["core"]["background"] = "密码：example_123"
    store.execute("UPDATE character_versions SET config=? WHERE character_id=?", (dump(imported), cid))
    assert resource.snapshot(cid).values["aliases"] == aliases
    assert resource.snapshot(cid).values["core.background"] is None
    with pytest.raises(ValueError):
        await change(resource, {"core.background": "未经核查的替换"})
    with pytest.raises(ValueError):
        await change(resource, {"speaking_style": "api_key=example_123"})
    edited = await change(resource, {"core.identity": "新的描述"})
    assert [item.path for item in edited.changes] == ["core.identity"]
    assert runtime.character["aliases"] == aliases
    await change(resource, {}, undo_revision=edited.revision)
    assert runtime.character["core"] == imported["core"]
    assert "example_123" not in str(resource.history(cid))


async def test_protected_fields_and_imported_extensions_are_not_exposed_or_reverted(runtime, store):
    resource = CharacterResource(runtime)
    cid = resource.active_resource_id()
    card = store.character() | {
        "bilibili_owner": {"uid": "123", "name": "受保护绑定"},
        "owner_address": "号主私人称呼",
        "custom_metadata": {"reference": "受保护元数据"},
        "core": store.character()["core"] | {"opaque": {"other": "额外资料"}},
    }
    store.execute("UPDATE character_versions SET config=? WHERE character_id=?", (dump(card), cid))
    for key in ("id", "name", "license_status", "sources", "bilibili_owner", "owner_address", "core", "rules", "avatar_manifest",
                "core.appearance", "voice_profile", "custom_metadata", "core.opaque"):
        with pytest.raises(ValueError):
            resource.preview(cid, {key: "禁止"})
    for value in ("两行\n文字", "长" * 121, {"secret": "禁止"}):
        with pytest.raises(ValueError):
            resource.preview(cid, {"speaking_style": value})
    receipt = await change(resource, {"core.traits": ["爱聊天"], "style.catchphrases": ["好。"]})
    assert receipt.can_undo
    assert editable_character(store.character()) == card | {
        "core": card["core"] | {"traits": ["爱聊天"]},
        "style": card["style"] | {"catchphrases": ["好。"]},
    }
    store.replace_character(editable_character(store.character()) | {"bilibili_owner": None})
    manual = resource.history(cid)[0]
    assert not manual.can_undo
    with pytest.raises(CharacterConflict):
        await change(resource, {}, undo_revision=manual.revision)
    payload = str((resource.snapshot(cid), resource.history(cid)))
    assert "号主私人称呼" not in payload
    assert "受保护绑定" not in payload and "受保护元数据" not in payload and "额外资料" not in payload


async def test_concurrent_commit_and_withdrawn_grant_are_checked_at_write(runtime):
    resource = CharacterResource(runtime)
    cid = resource.active_resource_id()
    initial = resource.snapshot(cid)

    def withdrawn():
        raise PermissionError("已撤权")

    with pytest.raises(PermissionError):
        await change(resource, {"speaking_style": "新语气"}, verify=withdrawn)
    assert resource.snapshot(cid) == initial and resource.history(cid) == []
    results = await asyncio.gather(
        change(resource, {"speaking_style": "新语气一"}, revision=initial.revision),
        change(resource, {"speaking_style": "新语气二"}, revision=initial.revision),
        return_exceptions=True,
    )
    assert sum(isinstance(r, CharacterConflict) for r in results) == 1
    assert len(resource.history(cid)) == 1
    runtime.store.save_character(runtime.character | {"id": "other"})
    with pytest.raises(CharacterConflict):
        await change(resource, {"speaking_style": "切换前的草案"}, verify=lambda: runtime.store.activate("other"))
    assert len(resource.history(cid)) == 1


async def test_failed_revision_write_rolls_back_content_authority_and_operations(settings):
    app = create_app(settings)
    runtime, store = app.state.runtime, app.state.store
    resource = CharacterResource(runtime)
    cid = resource.active_resource_id()
    before = runtime.character
    runtime.operations.configure({"enabled": True}, account_id="100", character=before)
    grant = runtime.tasks.identity()
    binding = store.get("operations_binding")
    try:
        store.execute(
            "CREATE TRIGGER failed_edit BEFORE INSERT ON character_edits "
            "BEGIN SELECT RAISE(ABORT,'failed edit'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="failed edit"):
            await change(resource, {"speaking_style": "新内容。"}, duration_minutes=1)
        assert runtime.character == before
        assert runtime.tasks.identity.grant_current(grant)
        assert runtime.operations.policy()["enabled"] and store.get("operations_binding") == binding
        assert not resource.history(cid) and resource.snapshot(cid).expires_at is None
    finally:
        store.close()
