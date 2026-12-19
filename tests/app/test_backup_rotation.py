"""Exercise deployment snapshots and the same retention service used by the workbench."""

import asyncio
import gzip
import sqlite3
import threading
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tuber_studio.app import create_app
from tuber_studio.app.backup_plan import keep_reasons
from tuber_studio.app.backup_rotation import BackupRotation
from tuber_studio.app.backup_snapshot import snapshot
from tuber_studio.app.plugin_wiring import backup_registry
from tuber_studio.core.authority import BusinessAuthorityError
from tuber_studio.core.backup_rotation import BackupFile, BackupPolicy, BackupRequest
from tuber_studio.core.history_storage import HistoryConfirmation

ENDPOINT = "/api/v1/system/backup-rotation"


def _file(date, pinned=False, problem=""):
    stamp = datetime.fromisoformat(date).replace(tzinfo=UTC)
    return BackupFile(date, stamp.timestamp(), "abc1234", 10, True, True, pinned, "s", problem)


def test_calendar_slots_are_independent_and_never_satisfied_by_a_pin():
    now = datetime(2026, 1, 5, 23, tzinfo=UTC).timestamp()  # Monday
    policy = BackupPolicy(enabled=True, latest=2, daily=3, weekly=2, monthly=2)
    points = [
        _file("2026-01-05T20", pinned=True), _file("2026-01-05T19"), _file("2026-01-05T18"),
        _file("2026-01-05T17"), _file("2026-01-04T23"), _file("2026-01-03T13"), _file("2026-01-03T12"),
        _file("2025-12-31"), _file("2025-12-29"), _file("2025-11-30"), _file("2026-01-06"),
    ]
    assert set(keep_reasons(list(reversed(points)), policy, now)) == {
        "2026-01-05T20", "2026-01-05T19", "2026-01-05T18", "2026-01-04T23", "2026-01-03T13", "2025-12-31",
    }
    policy = policy.model_copy(update=dict(daily=0, weekly=0, monthly=0))
    assert len(keep_reasons(points, policy, now)) == 3


def _seed(root: Path, count=5):
    root.mkdir()
    for i in range(count):
        with closing(sqlite3.connect(root / f"pre-deploy-abc123{i}-20240101T0{i}0000Z.sqlite3")) as db:
            db.executescript("CREATE TABLE kv(key TEXT,value TEXT); CREATE TABLE characters(id,active_version);"
                             "INSERT INTO kv VALUES('note','original');")


def _service(root, store):
    return BackupRotation(store, backup_registry(root, store))


async def _commit(service, action, **fields):
    revision = (await service.status()).revision
    request = BackupRequest(action=action, revision=revision, **fields)
    grant = await service.preview(request, b"owner")
    return await service.apply(HistoryConfirmation(token=grant.token, confirm=True), b"owner")


async def test_automatic_passes_and_owner_hold_survive_restart(store, tmp_path):
    root = tmp_path / "managed"
    _seed(root)
    service = _service(root, store)
    await service.maintain()
    initial = await service.status()
    assert len(initial.items) == 5 and all(i.compressed and i.verified for i in initial.items)
    held = initial.items[-1].id
    await _commit(service, "pin", id=held)
    await _commit(service, "policy", policy=initial.policy.model_copy(update={"enabled": False}))
    service = _service(root, store)
    await service.maintain()
    assert len((await service.status()).items) == 5
    result = await _commit(service, "rotate")
    assert result.busy
    await service.close()  # Safe cancellation before a background sweep deletes anything.
    assert len(list(root.glob("*.gz"))) == 5
    service = _service(root, store)
    await _commit(service, "policy", policy=initial.policy)
    await service.maintain()
    status = await service.status()
    assert not status.error and len(status.items) == 4
    assert status.items[-1].id == held and status.items[-1].pinned
    await _commit(service, "unpin", id=held)
    await service.maintain()
    assert len((await service.status()).items) == 3
    await service.maintain()
    assert len(list(root.glob("*.gz"))) == 3


async def test_revocation_during_recheck_halts_removal_and_reports_partial_work(store, tmp_path, monkeypatch):
    root = tmp_path / "managed"
    _seed(root)
    service = _service(root, store)
    await service.maintain()
    registry = service.registry
    (plugin,) = registry.enabled_plugins()
    original = plugin.verify
    entered, release = threading.Event(), threading.Event()

    def delayed(item):
        entered.set()
        assert release.wait(5)
        return original(item)

    monkeypatch.setattr(plugin, "verify", delayed)
    job = asyncio.create_task(service.maintain())
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        assert (await service.status()).busy
        registry.set_enabled(plugin.meta.id, False)
        registry.set_enabled(plugin.meta.id, True)
    finally:
        release.set()
        await job
    status = await service.status()
    assert status.error and len(status.items) == 5 and not status.busy
    assert registry.list_health()[0].status == "degraded"


async def test_corruption_not_counted_as_an_anchor_and_paths_not_in_status(store, tmp_path):
    root = tmp_path / "private-directory"
    _seed(root)
    service = _service(root, store)
    await service.maintain()
    newest = sorted(root.glob("*.gz"))[-1]
    newest.write_bytes(b"not a valid gzip archive")
    await service.maintain()
    result = await service.status()
    assert result.error and not result.items[0].verified and len(result.items) == 5
    assert str(root) not in result.model_dump_json()


def test_api_owner_scope_optimistic_revision_and_offline_snapshot(settings, monkeypatch):
    root = settings.runtime / "managed"
    _seed(root, 1)
    monkeypatch.setenv("TUBER_BACKUP_ROOT", str(root))
    app = create_app(settings)
    auth = {"Authorization": "Bearer " + settings.admin_token}
    name = "def12345-20260102T020000Z"
    with TestClient(app, base_url="http://studio.example") as api:
        assert api.get(ENDPOINT).status_code == 401
        current = api.get(ENDPOINT, headers=auth).json()
        pin = dict(revision=current["revision"], action="pin", id=current["items"][0]["id"])
        assert api.post(ENDPOINT + "/preview", json=pin).status_code == 401
        assert api.post(ENDPOINT + "/preview", json=pin | {"id": "../secret"}, headers=auth).status_code == 422
        preview = api.post(ENDPOINT + "/preview", json=pin, headers=auth).json()
        data = {"confirm": True, "token": preview["token"]}
        assert api.post(ENDPOINT + "/apply", json=data).status_code == 401
        assert api.post(ENDPOINT + "/apply", json=data, headers=auth).json()["items"][0]["pinned"]
        assert api.post(ENDPOINT + "/apply", json=data, headers=auth).status_code == 400
        assert api.post(ENDPOINT + "/preview", json=pin, headers=auth).status_code == 400
        state = api.get(ENDPOINT, headers=auth).json()
        unpin = pin | {"revision": state["revision"], "action": "unpin"}
        grant = api.post(ENDPOINT + "/preview", json=unpin, headers=auth).json()
        with next(root.glob("*.sqlite3")).open("ab") as changed:
            changed.write(b"changed")
        assert api.post(ENDPOINT + "/apply", json=data | {"token": grant["token"]}, headers=auth).status_code == 400
        with pytest.raises(BusinessAuthorityError):
            snapshot(settings.runtime, root, name)
    result = snapshot(settings.runtime, root, name)
    assert result["id"] == name
    target = root / ("pre-deploy-" + name + ".sqlite3.gz")
    with gzip.open(target, "rb") as zipped:
        output = settings.runtime / "detached.sqlite3"
        output.write_bytes(zipped.read())
    with closing(sqlite3.connect(output)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("SELECT count(*) FROM characters").fetchone()[0]
    with pytest.raises(ValueError):
        snapshot(settings.runtime, root, name)


def test_unconfigured_does_not_scan_runtime(settings, monkeypatch):
    monkeypatch.delenv("TUBER_BACKUP_ROOT", raising=False)
    with TestClient(create_app(settings)) as api:
        value = api.get(ENDPOINT, headers={"Authorization": "Bearer " + settings.admin_token}).json()
        assert not value["available"] and not value["items"] and value["error"]


async def test_invalid_inventory_is_isolated_and_confirmation_is_bound_to_one_session(store, tmp_path, monkeypatch):
    root = tmp_path / "managed"
    _seed(root, 1)
    service = _service(root, store)
    item, = (await service.status()).items
    request = BackupRequest(action="pin", id=item.id, revision=(await service.status()).revision)
    grant = await service.preview(request, b"first")
    confirm = HistoryConfirmation(token=grant.token, confirm=True)
    for actor in (b"other", b"first"):
        with pytest.raises(ValueError):
            await service.apply(confirm, actor)
    assert not (await service.status()).items[0].pinned
    grant = await service.preview(request, b"first")
    with pytest.raises(ValueError):
        await service.apply(HistoryConfirmation(token=grant.token, confirm=False), b"first")
    (plugin,) = service.registry.enabled_plugins()
    monkeypatch.setattr(plugin, "inventory", lambda: [object()])
    assert not (await service.status()).available
    assert service.registry.list_health()[0].status == "degraded"
