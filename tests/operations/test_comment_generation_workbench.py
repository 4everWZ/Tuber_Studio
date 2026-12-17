"""Imported sources and their current generation results share one workbench."""

import asyncio
import json
import time

from fastapi.testclient import TestClient

from tests.support.operations_helpers import Platform, draft
from tests.support.operations_helpers import comments as comments
from tuber_studio.app import create_app
from tuber_studio.infra.platforms.bilibili.client import PublishUncertain
from tuber_studio.operations.channels.comments.workbench import list_queue, queue_selection


async def test_current_generation_filters_out_old_selected_drafts_and_prioritizes_its_results(
    comments, store
):
    old = await draft(comments, store)
    store.execute("UPDATE drafts SET updated_at=? WHERE id=?", (time.time() + 1000, old["id"]))
    comments.import_items(
        "import-current",
        [
            {"comment_id": "first", "content": "第一条鱼鱼今天想聊什么？"},
            {"comment_id": "second", "content": "第二条鱼鱼喜欢哪种白饭？"},
            {"comment_id": "untouched", "content": "这条暂时不生成。"},
        ],
    )
    new = store.all(
        "SELECT id FROM comments WHERE video_id='import-current' AND comment_id<>'untouched' ORDER BY id"
    )
    selected = [old["comment_id"], *(row["id"] for row in new)]
    task = comments.enqueue(selected)
    pending = list_queue(store, "review", 30, 0, task_id=task["task_id"], comment_ids=selected)
    assert pending["items"] == []
    assert pending["task"]["status"] == "pending"
    assert pending["task"]["comment_ids"] == selected
    assert pending["task"]["existing_drafts"][0]["id"] == str(old["id"])
    await asyncio.wait_for(comments.queue.join(), 3)
    completed = list_queue(store, "review", 30, 0, task_id=task["task_id"], comment_ids=selected)
    assert completed["task"]["status"] == "completed"
    assert completed["task"]["done"] == 3
    assert {row["comment_id"] for row in completed["items"]} == {row["id"] for row in new}
    assert all(row["generation_task_id"] == task["task_id"] for row in completed["items"])
    assert [row["updated_at"] for row in completed["items"]] == sorted(
        [row["updated_at"] for row in completed["items"]], reverse=True
    )
    restored_page = list_queue(store, "review", 1, 999, task_id=task["task_id"], comment_ids=selected)
    assert restored_page["offset"] == 0 and restored_page["total"] == 2
    assert restored_page["items"][0]["id"] != str(old["id"])
    assert comments.list_comments("import-current")[0]["draft"] is not None
    assert comments.list_comments("import-current")[-1]["comment_id"] == "untouched"
    assert store.one("SELECT text FROM drafts WHERE id=?", (old["id"],))["text"] == old["text"]
    assert not comments.account.adapter.sent


async def test_processing_tasks_are_scoped_to_selected_video_and_comment_ids(comments, store):
    comments.import_items("import-video-current", [{"comment_id": "a", "content": "鱼鱼来聊第一楼？"}])
    comments.import_items("import-video-unrelated", [{"comment_id": "b", "content": "鱼鱼来聊第二楼？"}])
    ids = {row["video_id"]: row["id"] for row in store.all("SELECT id,video_id FROM comments")}
    first = comments.enqueue([ids["import-video-current"]])
    comments.enqueue([ids["import-video-unrelated"]])
    rows = list_queue(
        store, "processing", 30, 0, video_id="import-video-current", comment_ids=[ids["import-video-current"]]
    )
    assert rows["total"] == 1
    assert rows["items"][0]["id"] == first["task_id"]
    assert rows["items"][0]["status"] == "pending"
    await asyncio.wait_for(comments.queue.join(), 3)


async def test_existing_draft_is_identified_without_claiming_it_was_regenerated(comments, store):
    old = await draft(comments, store)
    task = comments.enqueue([old["comment_id"]])
    await asyncio.wait_for(comments.queue.join(), 3)
    result = list_queue(store, "review", 30, 0, task_id=task["task_id"])
    assert result["items"] == []
    assert result["task"]["status"] == "completed"
    existing = result["task"]["existing_drafts"]
    assert len(existing) == 1
    assert existing[0]["id"] == str(old["id"])
    assert existing[0]["channel"] == "comments"
    assert existing[0]["video_id"] == "BV1d8pU6xEZX"
    assert existing[0]["excerpt"]


def test_comment_workbench_http_accepts_exact_generation_scope_and_fetch_video_alias(settings):
    app = create_app(settings, Platform())
    with TestClient(app) as client:
        client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()
        response = client.post("/api/v1/operations/comments/fetch", json={"video_id": "BV1d8pU6xEZX", "max_pages": 1})
        assert response.status_code == 200, response.text
        fetched = response.json()
        assert fetched["video_id"] == "BV1d8pU6xEZX"
        selected = client.get("/api/v1/operations/comments", params={"video_id": fetched["video_id"]}).json()[0]["id"]
        now = time.time()
        app.state.store.execute(
            "INSERT INTO comment_tasks(id,status,total,character_id,created_at,updated_at,comment_ids) VALUES('this-task','running',1,'whale',?,?,?)",
            (now, now, json.dumps([selected])),
        )
        app.state.store.execute(
            "INSERT INTO drafts(comment_id,text,status,character_id,character_version,created_at,updated_at,generation_task_id) VALUES(?,'本次生成正文','pending_review','whale',1,?,?,'this-task')",
            (selected, now, now),
        )
        result = (
            client.get(
                "/api/v1/operations/comments/workbench",
                params={
                    "task_id": "this-task",
                    "comment_ids": str(selected),
                    "video_id": fetched["video_id"],
                },
            )
            .raise_for_status()
            .json()
        )
        assert result["total"] == 1
        assert result["task"]["comment_ids"] == [selected]
        assert client.get("/api/v1/operations/comments/tasks?task_id=this-task").json()[0]["id"] == "this-task"
        assert client.get("/api/v1/operations/comments/workbench?comment_ids=1,bad").status_code == 400
        assert client.get("/api/v1/operations/comments/workbench?comment_ids=0").status_code == 400
        assert client.get("/api/v1/operations/comments/workbench?task_id=").status_code == 422


def test_batch_publish_orders_one_floor_and_keeps_partial_outcomes_and_original_attempt(settings):
    class BatchPlatform(Platform):
        async def publish(self, video, comment, text, *, thread_id):
            assert thread_id == "100"
            self.sent.append((video, comment, text))
            if comment == "102":
                raise PublishUncertain("回执丢失")
            return {"rpid": 901}

    platform = BatchPlatform()
    app = create_app(settings, platform)
    with TestClient(app) as client:
        client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()
        app.state.bilibili_account.credentials = {"sessdata": "test", "csrf": "test"}
        store = app.state.store
        for parent in ("103", "102", "101"):
            app.state.comments.import_items("BV1d8pU6xEZX", [{
                "comment_id": parent, "thread_id": "100", "created_at": parent, "content": f"来评{parent}",
            }])
            source = store.one("SELECT id FROM comments WHERE comment_id=?", (parent,))
            store.execute(
                "INSERT INTO drafts(comment_id,text,status,character_id,character_version,created_at,updated_at) "
                "VALUES(?,?,'pending_review','whale',1,?,?)",
                (source["id"], f"本鱼回复第{parent}条", int(parent), int(parent)),
            )
        review = client.get("/api/v1/operations/comments/workbench?limit=1").raise_for_status().json()
        selection = client.get("/api/v1/operations/comments/workbench/selection?video_id=BV1d8pU6xEZX").raise_for_status().json()
        assert review["total"] == selection["total"] == 3 and review["items"][0]["can_publish"]
        items = [{key: item[key] for key in ("id", "channel", "updated_at")} for item in selection["items"]]
        items[0]["updated_at"] -= 1
        items[2]["text"] = " 本鱼认真答了这一条。\n"
        endpoint = "/api/v1/operations/comments/workbench/batch-publish"
        response = client.post(endpoint, json={"items": items}, headers={"Accept": "text/event-stream"}).raise_for_status()
        assert response.headers["content-type"].startswith("text/event-stream")
        events = [(event.removeprefix("event: "), json.loads(payload.removeprefix("data: ")))
                  for event, payload in (frame.splitlines() for frame in response.text.strip().split("\n\n"))]
        assert [name for name, _ in events] == ["progress", "progress", "progress", "done"]
        result = events[-1][1]["items"]
        assert [row for _, row in events[:-1]] == result[::-1]
        assert [item["id"] for item in result] == [item["id"] for item in items]
        assert [item["status"] for item in result] == ["pending_review", "publish_uncertain", "published"]
        assert "已变化" in result[0]["error"] and result[2]["receipt"]["rpid"] == 901
        assert [entry[1] for entry in platform.sent] == ["101", "102"]
        assert platform.sent[0][2] == items[2]["text"]
        assert client.post(endpoint, json={"items": items}).raise_for_status().json()["items"][1]["status"] == "publish_uncertain"
        assert len(platform.sent) == 2


def test_batch_reject_clears_errored_and_unpublishable_rows_across_comments_and_intents(settings):
    app = create_app(settings, Platform())
    with TestClient(app) as client:
        client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()
        store = app.state.store
        now = time.time()
        app.state.comments.import_items("BV1d8pU6xEZX", [{
            "comment_id": "bad-source-comment", "thread_id": "200", "created_at": str(now), "content": "一条待拒绝评论",
        }])
        source = store.one("SELECT id FROM comments WHERE comment_id='bad-source-comment'")
        draft_id = store.execute(
            "INSERT INTO drafts(comment_id,text,status,character_id,character_version,created_at,updated_at,error) "
            "VALUES(?,'', 'pending_review','whale',1,?,?,?)",
            (source["id"], now, now, "正文为空"),
        ).lastrowid
        queue = client.get("/api/v1/operations/comments/workbench").raise_for_status().json()
        assert queue["items"][0]["can_publish"] is False
        rejected = client.post(
            "/api/v1/operations/comments/workbench/batch-review/reject",
            json={"items": [{"id": str(draft_id), "channel": "comments", "updated_at": now}]},
        ).raise_for_status().json()
        assert rejected["items"][0]["status"] == "rejected"
        assert store.one("SELECT status FROM drafts WHERE id=?", (draft_id,))["status"] == "rejected"

        store.execute(
            "INSERT INTO browsing_intents(id,account_id,character_id,character_version,source_key,kind,target,"
            "reason,text,status,error,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("err-intent-1", "100", "whale", 1, "comment_reply:BV1d8pU6xEZX:err-1", "comment_reply",
             json.dumps({"bvid": "BV1d8pU6xEZX"}), "测试", "失败文案", "pending_review", "12002 平台来源已删除", now, now),
        )
        batch_intents = client.post(
            "/api/v1/operations/intents/batch-reject",
            json={"errored_only": True},
        ).raise_for_status().json()
        assert batch_intents["items"] == [{"id": "err-intent-1", "status": "rejected"}]
        assert store.one("SELECT status FROM browsing_intents WHERE id='err-intent-1'")["status"] == "rejected"


def test_errored_only_selection_and_batch_reject_include_unavailable_public_materials(settings):
    app = create_app(settings, Platform())
    with TestClient(app) as client:
        client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()
        store = app.state.store
        browsing = app.state.browsing
        account_id = browsing.bilibili_account.display_account_id()
        char_id = app.state.runtime.character["id"]
        char_ver = app.state.runtime.character["version"]
        now = time.time()

        valid_key = "a" * 32
        missing_key = "b" * 32
        valid_file = browsing.evidence.directory / f"{valid_key}.json"
        valid_file.parent.mkdir(parents=True, exist_ok=True)
        valid_file.write_text(json.dumps({"metadata": {"bvid": "BV1d8pU6xEZX"}}), encoding="utf-8")
        store.execute(
            "INSERT INTO browsing_materials(id,bvid,path,bytes,expires_at,created_at) VALUES(?,?,?,?,?,?)",
            (valid_key, "BV1d8pU6xEZX", str(valid_file), valid_file.stat().st_size, now + 3600, now),
        )

        rows = [
            ("stale-reply", "reply_public", "approved", [missing_key], "1"),
            ("valid-reply", "reply_public", "approved", [valid_key], "2"),
            ("like-missing-mat", "video_like", "pending_review", [missing_key], "3"),
        ]
        for intent_id, kind, status, keys, parent in rows:
            store.execute(
                "INSERT INTO browsing_intents(id,account_id,character_id,character_version,source_key,kind,target,"
                "reason,text,material_keys,status,error,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    intent_id,
                    account_id,
                    char_id,
                    char_ver,
                    f"{kind}:BV1d8pU6xEZX:{parent}",
                    kind,
                    json.dumps({"bvid": "BV1d8pU6xEZX", "parent": parent}),
                    "测试",
                    "测试回复正文",
                    json.dumps(keys),
                    status,
                    None,
                    now,
                    now,
                ),
            )

        # Without browsing passed, queue_selection keeps old send_error-only behaviour.
        without_browsing = queue_selection(store, can_write=True, errored_only=True)
        assert without_browsing["items"] == []

        # With browsing passed, missing-material approved reply is selected; valid-material reply is not.
        with_browsing = queue_selection(store, can_write=True, errored_only=True, browsing=browsing)
        assert [item["id"] for item in with_browsing["items"]] == ["stale-reply"]
        assert with_browsing["items"][0]["unavailable_materials"] == 1

        # HTTP workbench selection route wires browsing and returns the stale intent.
        http_sel = (
            client.get("/api/v1/operations/comments/workbench/selection?errored_only=true")
            .raise_for_status()
            .json()
        )
        assert [item["id"] for item in http_sel["items"]] == ["stale-reply"]
        assert http_sel["items"][0]["unavailable_materials"] == 1

        # Intents batch-reject errored_only rejects stale public comment, skips valid reply and video_like.
        rejected = (
            client.post("/api/v1/operations/intents/batch-reject", json={"errored_only": True})
            .raise_for_status()
            .json()
        )
        assert rejected["items"] == [{"id": "stale-reply", "status": "rejected"}]
        assert store.one("SELECT status FROM browsing_intents WHERE id='stale-reply'")["status"] == "rejected"
        assert store.one("SELECT status FROM browsing_intents WHERE id='valid-reply'")["status"] == "approved"
        assert store.one("SELECT status FROM browsing_intents WHERE id='like-missing-mat'")["status"] == "pending_review"
