"""Drive the workstation backup UI against isolated SQLite snapshots."""

import gzip
import json
import socket
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_browser_studio
from tests.support.fake_bilibili import ControlledPlatform

PATH = "/api/v1/system/backup-rotation"


def seed_backups(directory):
    now = datetime.now(UTC)
    identities = []
    for index in range(4):
        stamp = (now - timedelta(days=40 - index * 10)).strftime("%Y%m%dT%H%M%SZ")
        identity = f"{index + 1:08x}-{stamp}"
        identities.append(identity)
        path = directory / f"pre-deploy-{identity}.sqlite3"
        with closing(sqlite3.connect(path)) as database, database:
            database.executescript(
                "CREATE TABLE kv(key TEXT PRIMARY KEY,value TEXT);"
                "CREATE TABLE characters(id TEXT PRIMARY KEY,active_version INTEGER);"
                "INSERT INTO characters VALUES ('fixture',1);"
            )
            database.execute("INSERT INTO kv VALUES (?,?)", ("payload", "回退点" * 2000))
    return identities


def check_backup_rotation(origin, token, directory):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", args=["--disable-background-networking"])
        try:
            context = browser.new_context()
            context.route("**/*", lambda route: (
                route.continue_() if route.request.url.startswith(origin + "/") else route.abort()
            ))
            page = context.new_page()
            headers = {"Authorization": "Bearer " + token}
            errors, writes = [], []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("request", lambda req: writes.append(req.url) if req.method == "POST" else None)

            def status():
                response = page.request.get(origin + PATH, headers=headers)
                assert response.ok
                data = response.json()
                assert data["available"] and directory.as_posix() not in json.dumps(data).replace("\\\\", "/")
                return data

            def apply_api(action, **fields):
                data = {"action": action, "revision": status()["revision"], **fields}
                plan = page.request.post(origin + PATH + "/preview", data=data, headers=headers)
                assert plan.ok
                response = page.request.post(origin + PATH + "/apply", data={
                    "token": plan.json()["token"], "confirm": True,
                }, headers=headers)
                assert response.ok and directory.as_posix() not in json.dumps(response.json()).replace("\\\\", "/")
                return response.json()

            # Seed only while automatic maintenance is disabled.
            apply_api("policy", policy={"enabled": False, "latest": 3, "daily": 7, "weekly": 4, "monthly": 3})
            oldest, expired, *recent = seed_backups(directory)
            page.goto(origin)
            page.locator("#token").fill(token)
            page.locator("#login-form button").click()
            page.locator('[data-page="settings"]').click()
            page.locator('[data-workspace-tab="overview"]').click()
            panel = page.locator("#backup-rotation-panel")
            expect(panel).to_contain_text("自动轮转已关闭")
            expect(panel).to_contain_text("4 份回退点")
            expect(page.locator("#history-storage-panel")).to_be_visible()
            expect(panel.locator("#history-storage-panel")).to_have_count(0)
            assert str(directory) not in panel.inner_text()
            for field in status()["policy_fields"]:
                control = panel.get_by_role("spinbutton", name=field["label"])
                expect(control).to_have_attribute("min", str(field["minimum"]))
                expect(control).to_have_attribute("max", str(field["maximum"]))

            def row(identity):
                return panel.locator(f'[data-backup-id="{identity}"]')

            def confirm(label):
                confirmation = panel.get_by_role("group", name="备份操作确认")
                expect(confirmation).to_be_visible()
                with page.expect_response(origin + PATH + "/apply") as sent:
                    confirmation.get_by_role("button", name=label).click()
                assert sent.value.ok
                assert sent.value.request.post_data_json["confirm"] is True

            panel.get_by_role("spinbutton", name="最近备份份数").fill("2")
            panel.get_by_role("spinbutton", name="每日回退点（天）").fill("0")
            panel.get_by_role("spinbutton", name="每周回退点（周）").fill("0")
            panel.get_by_role("spinbutton", name="每月回退点（月）").fill("0")
            panel.get_by_role("button", name="预览策略变更").click()
            confirmation = panel.get_by_role("group", name="备份操作确认")
            expect(confirmation).to_contain_text("最近备份份数 2")
            expect(confirmation).to_contain_text("自动轮转 关闭")
            confirm("确认保存策略")
            expect(panel).to_contain_text("备份策略已保存")
            assert status()["policy"] == {"enabled": False, "latest": 2, "daily": 0, "weekly": 0, "monthly": 0}
            assert len(list(directory.glob("pre-deploy-*.sqlite3"))) == 4

            # Write through the API, observe the same protection in the UI, then reverse it.
            apply_api("pin", id=oldest)
            expect(row(oldest)).to_contain_text("已保护")
            page.set_viewport_size({"width": 390, "height": 844})
            row(oldest).get_by_role("button", name="取消保护").click()
            expect(confirmation).to_contain_text("将按保留策略参与后续轮转")
            assert confirmation.evaluate("e => e.getBoundingClientRect().right <= innerWidth + 1")
            confirmation.get_by_role("button", name="取消", exact=True).click()
            expect(confirmation).to_have_count(0)
            assert next(item for item in status()["items"] if item["id"] == oldest)["pinned"]
            row(oldest).get_by_role("button", name="取消保护").click()
            confirm("确认取消保护")
            expect(row(oldest).get_by_role("button", name="保护回退点")).to_be_enabled()
            assert not next(item for item in status()["items"] if item["id"] == oldest)["pinned"]
            with page.expect_response(origin + PATH + "/apply") as sent:
                row(oldest).get_by_role("button", name="保护回退点").click()
            assert sent.value.ok
            expect(row(oldest)).to_contain_text("已保护")

            # A new raw snapshot is first compressed and validated. Only later may it be deleted.
            rotate = panel.get_by_role("button", name="预览轮转与清理")
            rotate.click()
            expect(confirmation).to_contain_text("预计清理 0 份备份")
            confirm("确认轮转")
            for identity in (oldest, expired, *recent):
                expect(row(identity)).to_contain_text("已压缩", timeout=15000)
                expect(row(identity)).to_contain_text("校验通过")
            expect(rotate).to_be_enabled()
            assert len(list(directory.glob("pre-deploy-*.sqlite3.gz"))) == 4
            assert not list(directory.glob("pre-deploy-*.sqlite3"))

            # Previewing a changed policy exposes the next rotation's candidates.
            panel.get_by_role("checkbox", name="启用自动轮转").check()
            panel.get_by_role("button", name="预览策略变更").click()
            expect(confirmation).to_contain_text("新策略下当前可清理 1 份")
            expect(confirmation).to_contain_text(expired)
            expect(confirmation).to_contain_text("保存时不会删除")
            confirmation.get_by_role("button", name="取消", exact=True).click()
            panel.get_by_role("button", name="恢复当前策略").click()

            rotate.click()
            expect(confirmation).to_contain_text("预计清理 1 份备份")
            expect(confirmation).to_contain_text(expired)
            assert oldest not in confirmation.inner_text()
            assert confirmation.evaluate("e => e.getBoundingClientRect().right <= innerWidth + 1")
            before = writes.count(origin + PATH + "/apply")
            confirmation.get_by_role("button", name="取消", exact=True).click()
            assert writes.count(origin + PATH + "/apply") == before
            assert (directory / f"pre-deploy-{expired}.sqlite3.gz").exists()
            rotate.click()
            confirm("确认轮转")
            expect(row(expired)).to_have_count(0, timeout=15000)
            expect(panel).to_contain_text("3 份回退点")
            remaining = status()
            assert {item["id"] for item in remaining["items"]} == {oldest, *recent}
            assert all(item["compressed"] and item["verified"] for item in remaining["items"])
            assert next(item for item in remaining["items"] if item["id"] == oldest)["pinned"]
            assert not (directory / f"pre-deploy-{expired}.sqlite3.gz").exists()
            for identity in (oldest, *recent):
                with gzip.open(directory / f"pre-deploy-{identity}.sqlite3.gz", "rb") as stream:
                    assert stream.read(16) == b"SQLite format 3\x00"

            page.reload()
            expect(panel).to_contain_text("3 份回退点")
            expect(row(oldest)).to_contain_text("已保护")
            expect(panel.get_by_role("spinbutton", name="最近备份份数")).to_have_value("2")
            assert not any("/history-storage/" in url or "/system/retention/" in url for url in writes)
            assert not errors
        finally:
            browser.close()


def test_backup_rotation_roundtrip(settings, tmp_path, monkeypatch):
    connect = socket.socket.connect

    def loopback(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6) and address[0] not in ("127.0.0.1", "::1"):
            raise AssertionError("Unexpected external connection")
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", loopback)
    managed = tmp_path / "backup-rotation-fixture"
    managed.mkdir()
    ignored = managed / "independent-rescue.sqlite3"
    ignored.write_bytes(b"outside rotation contract")
    monkeypatch.setenv("TUBER_BACKUP_ROOT", str(managed))
    adapter = ControlledPlatform()

    def verify(_runtime):
        assert ignored.read_bytes() == b"outside rotation contract"
        assert not adapter.sent

    run_browser_studio(settings, monkeypatch, adapter, check_backup_rotation, managed, verify=verify)
