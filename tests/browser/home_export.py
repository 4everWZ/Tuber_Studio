"""The capture plugin renders bundled assets with no network, credentials or operator DOM."""

import base64
import json
import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from tests.support.fake_bilibili import ControlledPlatform
from tuber_studio.app import create_app

ROOT = "/api/v1/persona/home"


def test_only_authorized_scene_enters_draft_and_video(settings, monkeypatch):
    app = create_app(settings, adapter=ControlledPlatform())
    rt = app.state.runtime
    with TestClient(app) as client:
        client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()
        monkeypatch.setattr(rt.account, "display_account_id", lambda: "100")
        current = rt.character
        cid = current["id"]
        version = current["version"]

        def permit(grants):
            view = client.get(ROOT).json()
            client.post(ROOT + "/actions", json={
                "operation_id": uuid4().hex, "scope_token": view["scope_token"],
                "expected_revision": view["revision"], "character_id": cid, "kind": "grant",
                "target": "lamp", "grants": grants,
            }).raise_for_status()

        permit([{"purpose": "dynamic"}, {"purpose": "video"}])
        dynamic = app.state.dynamics
        sources = json.dumps([{"id": "fixture", "type": "operator_topic", "text": "灯光"}])
        key = rt.store.execute("INSERT INTO dynamic_decisions(sources) VALUES(?)", (sources,)).lastrowid
        post_id = rt.store.execute(
            "INSERT INTO dynamic_posts(decision_id,account_id,character_id,character_version,status,"
            "content,manual,sources,updated_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (key,"100",cid,version,"pending_review","介绍我的房间",1,sources,time.time(),time.time()),
        ).lastrowid
        skill = rt.remotion_skill
        job_id = skill.plan_operations_recap({
            "title": "隔离样片", "period_label": "早上", "watched_videos": 1,
            "public_comments": 0, "public_dynamics": 0,
        })["job_id"]
        skill._update_job(job_id, planner_source="fixture")
        scene = client.get(ROOT + "/scenes/dynamic").json()
        assert [item["asset"] for item in scene["items"]] == ["lamp"]
        exported = client.post(ROOT + "/exports", json={
            "purpose":"dynamic", "lens":"wide", "version":scene["version"],
        })
        assert exported.status_code == 200, (exported.text[:160], rt.plugins.get_registry("resource").list_health())
        assert base64.b64decode(exported.json()["png_base64"]).startswith(b"\x89PNG")
        for purpose in ("dynamic", "video"):
            target, = client.get(ROOT + f"/exports/{purpose}/targets").json()
            state = client.get(ROOT + "/scenes/" + purpose).json()
            payload = {"purpose":purpose, "lens":"wide", "version":state["version"], "target":target}
            assert client.post(ROOT + "/exports", json=payload | {"png":"from browser"}).status_code >= 400
            result = client.post(ROOT + "/exports", json=payload)
            assert result.status_code == 200, result.text[:150]
        row = dynamic._post(post_id)
        assert row["status"] == "pending_review" and row["owner_reviewed"]
        assert dynamic._publication_images(row)[0]["content"].startswith(b"\x89PNG")
        dynamic.review(post_id, "approve")
        upload, = skill.list_job_uploads(job_id)
        assert skill.resolve_job_upload(job_id, upload["filename"])[0].is_file()
        assert skill.verify_topic_source(skill.get_job(job_id))
        original = skill.get_job(job_id)
        fork = skill.fork_plan(original, original["plan"])["job_id"]
        assert skill.resolve_job_upload(fork, upload["filename"])[0].is_file()
        permit([])
        assert not dynamic._valid_sources(dynamic._post(post_id))
        with pytest.raises(ValueError):
            dynamic._publication_images(row)
        with pytest.raises(ValueError):
            skill.resolve_job_upload(job_id, upload["filename"])
        with pytest.raises(ValueError):
            skill.verify_topic_source(skill.get_job(job_id))
        with pytest.raises(ValueError):
            skill.verify_topic_source(skill.get_job(fork))
        assert client.post(ROOT + "/exports", json=payload).status_code == 409
