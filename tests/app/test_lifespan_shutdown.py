"""Tests for bounded lifespan shutdown and Store WAL checkpoint on close."""

import asyncio
import logging

from fastapi import FastAPI
from fastapi.testclient import TestClient

from tuber_studio.app import lifespan as lifespan_mod
from tuber_studio.core.store import Store


class _FakeSubService:
    def __init__(self, name, events, *, hang=False):
        self.name = name
        self.events = events
        self.hang = hang
        self.schedules = self

    async def restore_events(self):
        self.events.append(f"{self.name}.restore")

    def wake(self):
        self.events.append(f"{self.name}.wake")

    def start(self):
        self.events.append(f"{self.name}.start")

    async def open(self):
        self.events.append(f"{self.name}.open")

    async def close(self):
        self.events.append(f"{self.name}.close.begin")
        if self.hang:
            await asyncio.sleep(10)
        self.events.append(f"{self.name}.close.end")


class _FakeRuntime(_FakeSubService):
    def __init__(self, events, *, hang_sub=None):
        super().__init__("runtime", events, hang=(hang_sub == "runtime"))
        self.resources = _FakeSubService("resources", events)
        self.history_storage = _FakeSubService("history_storage", events)
        self.backup_rotation = _FakeSubService("backup_rotation", events)
        self.social = _FakeSubService("social", events)
        self.articles = _FakeSubService("articles", events)
        self.day_review = _FakeSubService("day_review", events)
        self.fault_mail = _FakeSubService("fault_mail", events)
        self.tasks = _FakeSubService("tasks", events, hang=(hang_sub == "tasks"))
        self.meme_harvester = _FakeSubService("meme_harvester", events, hang=(hang_sub == "meme_harvester"))
        self.memory_organizer = _FakeSubService(
            "memory_organizer", events, hang=(hang_sub == "memory_organizer")
        )


class _FakeStore:
    def __init__(self, events):
        self.events = events

    def close(self):
        self.events.append("store.close")


def test_lifespan_closes_store_and_releases_writer_when_service_hangs(monkeypatch, caplog):
    monkeypatch.setattr(lifespan_mod, "SERVICE_CLOSE_BUDGET_SECONDS", 0.2)
    events = []
    runtime = _FakeRuntime(events, hang_sub="tasks")
    comments = _FakeSubService("comments", events)
    account = _FakeSubService("account", events)
    dynamics = _FakeSubService("dynamics", events)
    messages = _FakeSubService("messages", events)
    browsing = _FakeSubService("browsing", events)
    store = _FakeStore(events)

    app = FastAPI(
        lifespan=lifespan_mod.build_lifespan(
            runtime,
            comments,
            account,
            dynamics,
            messages,
            browsing,
            store,
            lambda: events.append("release_writer"),
        )
    )
    with caplog.at_level(logging.WARNING), TestClient(app):
        pass

    assert events.index("resources.open") < events.index("tasks.start")
    assert events.index("history_storage.start") < events.index("history_storage.close.end") < events.index("store.close")
    assert events.index("resources.close.end") < events.index("store.close")
    assert "store.close" in events and "release_writer" in events
    assert events.index("store.close") < events.index("release_writer")
    assert any("budget" in rec.getMessage() for rec in caplog.records)


def test_store_close_checkpoints_and_truncates_wal(tmp_path):
    db_path = tmp_path / "studio.sqlite3"
    wal_path = tmp_path / "studio.sqlite3-wal"
    store = Store(
        db_path,
        [
            {
                "id": "fixture",
                "name": "fixture",
                "core": {},
                "style": {},
                "voice_profile": "fixture",
            }
        ],
    )
    store.set("ckpt_key", "ckpt_val")
    assert wal_path.exists() and wal_path.stat().st_size > 0
    store.close()
    assert not wal_path.exists() or wal_path.stat().st_size == 0
