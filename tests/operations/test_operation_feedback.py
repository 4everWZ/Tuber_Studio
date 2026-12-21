"""Actual adapter HTTP responses drive one bound publication/revision chain."""

import json
import time
from urllib.parse import parse_qs

import httpx
import pytest

from tuber_studio.core.errors import PlatformRejected
from tuber_studio.core.meter import GenerationMeter
from tuber_studio.infra.inference.api_providers import APIProvider
from tuber_studio.infra.platforms.bilibili.account import BilibiliAccount
from tuber_studio.infra.platforms.bilibili.browsing import BrowsingAdapter
from tuber_studio.operations.channels.comments import Comments
from tuber_studio.operations.kernel.models import BrowsingPolicy

BV = "BV1d8pU6xEZX"


async def prepared_service(
    settings,
    store,
    runtime,
    *,
    action="revise",
    always_reject=False,
    max_tokens=8192,
    unknown=False,
    delivered=False,
    operator_replied=False,
    revision_text="这锅饭我先替你闻香，火候放慢一点。",
):
    credentials = {"sessdata": "isolated-session", "csrf": "isolated-csrf"}
    posted = []
    model_requests = []

    def platform(request):
        if request.url.path == "/x/web-interface/nav":
            return httpx.Response(200, json={"code": 0, "data": {"isLogin": True, "mid": 100}})
        if request.url.path == "/x/web-interface/view":
            return httpx.Response(
                200, json={"code": 0, "data": {"bvid": BV, "aid": 12, "title": "真实隔离视频"}}
            )
        if request.url.path == "/x/v2/reply/reply":
            if posted and unknown:
                service.reconciliation_requests.append(request)
            rows = [{
                "rpid": 123, "root": 120, "parent": 120,
                "member": {"mid": 200, "uname": "观众"},
                "content": {"message": "今天煮饭怎么做？"},
            }]
            if posted and delivered:
                rows.append({
                    "rpid": 321, "root": 120, "parent": 123,
                    "member": {"mid": 100, "uname": "大肥鱼"},
                    "content": {"message": posted[0]["message"][0]}, "ctime": int(time.time()),
                })
            if operator_replied:
                rows.append({
                    "rpid": 777, "root": 120, "parent": 123, "member": {"mid": 100, "uname": "大肥鱼"},
                    "content": {"message": "锅里的饭已经煮好啦。"},
                })
            return httpx.Response(200, json={"code": 0, "data": {"replies": rows}})
        assert request.url.path == "/x/v2/reply/add" and request.method == "POST"
        posted.append(parse_qs(request.content.decode()))
        if unknown:
            raise httpx.ReadTimeout("after final POST", request=request)
        if len(posted) == 1 or always_reject:
            return httpx.Response(200, json={"code": 12025, "message": "message too long"})
        return httpx.Response(200, json={"code": 0, "data": {"rpid": 321}})

    adapter = BrowsingAdapter(credentials)
    original = adapter.client
    adapter.client = httpx.AsyncClient(
        base_url=original.base_url,
        headers=original.headers,
        cookies=original.cookies,
        transport=httpx.MockTransport(platform),
    )
    await original.aclose()
    service = Comments(settings, store, runtime, BilibiliAccount(settings, store, adapter))
    service.reconciliation_requests = []
    service.account.credentials = credentials
    service.import_items(
        BV,
        [{"comment_id": "123", "thread_id": "120", "platform_user_id": "200", "content": "今天煮饭怎么做？"}],
    )
    source = store.one("SELECT id FROM comments")
    character = runtime.character
    identity = store.execute(
        "INSERT INTO drafts(comment_id,text,status,character_id,character_version,answer_check,input_summary,created_at,updated_at) VALUES(?,?,'approved',?,?,?,?,?,?)",
        (
            source["id"],
            "原来这段米饭故事这么长。" * 100,
            character["id"],
            character["version"],
            # This fixture represents a newly generated, approved body whose
            # rejection is under test, rather than an unversioned legacy draft.
            json.dumps({"generation_identity": runtime.identity_snapshot(character, "100")}),
            json.dumps({"event": {"text": "今天煮饭怎么做？"}}, ensure_ascii=False),
            time.time(),
            time.time(),
        ),
    ).lastrowid
    settings.data["omni"]["operations_max_tokens"] = max_tokens
    config = settings.data["omni"] | {
        "base_url": "https://isolated.invalid/v1",
        "model": "test-model",
        "context_tokens": 131072,
        "native_context_tokens": 131072,
        "enable_thinking": True,
    }
    provider = APIProvider(config | {"structured_output":"json_schema", "context_source":"declared", "prompt_token_endpoint":False})
    previous = provider.client

    def model(request):
        payload = json.loads(request.content)
        assert request.url.path == "/v1/chat/completions"
        model_requests.append(payload)
        if payload["max_tokens"] == 1:
            text = ""
        else:
            schema = payload["response_format"]["json_schema"]["schema"]
            text = json.dumps(
                {"action": action, "reason": "结合平台反馈继续这次交流", "read": ""}
                if "action" in schema["properties"]
                else {"text": revision_text},
                ensure_ascii=False,
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 200, "completion_tokens": 1 if payload["max_tokens"] == 1 else 20},
            },
        )

    provider.client = httpx.AsyncClient(
        base_url="https://isolated.invalid/v1", transport=httpx.MockTransport(model)
    )
    await previous.aclose()
    await runtime.operation_llm.close()
    runtime.operation_llm = provider
    return service, identity, posted, model_requests


async def test_operator_reply_closes_manual_draft_before_any_post(settings, store, runtime):
    service, identity, posted, requests = await prepared_service(settings, store, runtime, operator_replied=True)
    try:
        result = await service.publish(identity)
        assert result["status"] == "operator_replied" and not posted and not requests
        assert json.loads(result["answer_check"])["account_reply"]["comment_id"] == "777"
        assert not store.all("SELECT * FROM account_writes")
    finally:
        await service.close()
        await service.account.close()


async def test_manual_publish_sends_legacy_body_without_identity_refresh_or_revision(settings, store, runtime, monkeypatch):
    service, identity, posted, requests = await prepared_service(settings, store, runtime)
    store.execute("UPDATE drafts SET answer_check=NULL WHERE id=?", (identity,))
    original = store.one("SELECT text FROM drafts WHERE id=?", (identity,))["text"]

    async def unexpected(*args, **kwargs):
        pytest.fail("Manual publication must not refresh generation identity or call the model")

    monkeypatch.setattr(runtime, "refresh_identity", unexpected)
    monkeypatch.setattr(runtime, "generate_reply", unexpected)
    try:
        with pytest.raises(PlatformRejected) as rejected:
            await service.publish(identity)
        assert rejected.value.code == 12025 and len(posted) == 1 and not requests
        assert posted[0]["message"] == [original]
        assert store.one("SELECT text,status FROM drafts WHERE id=?", (identity,)) == {"text": original, "status": "approved"}
        assert runtime.continuations.find("comments", identity)["state"] == "checkpoint"
        with pytest.raises(ValueError, match="正文未变化"):
            await service.publish(identity)
        assert len(posted) == 1 and not requests
    finally:
        await service.close()
        await service.account.close()


async def reject_manual_publish(service, identity):
    with pytest.raises(PlatformRejected):
        await service.publish(identity)
    return service.runtime.continuations.find("comments", identity)["id"]


async def test_definite_length_rejection_revises_then_manual_approval_reuses_same_intent(
    settings, store, runtime
):
    service, identity, posted, requests = await prepared_service(settings, store, runtime)
    try:
        continuation_id = await reject_manual_publish(service, identity)
        assert not requests
        result = await service.resume_continuation(identity, continuation_id)
        assert result["status"] == "pending_review" and len(posted) == 1
        saved = store.one("SELECT * FROM drafts WHERE id=?", (identity,))
        assert saved["status"] == "pending_review" and saved["text"] == result["text"]
        continuation = runtime.continuations.find("comments", identity)
        assert continuation["trigger_feedback"]["code"] == 12025
        assert continuation["trigger_feedback"]["message"] == "message too long"
        assert continuation["original_output"]["text"] == posted[0]["message"][0]
        for payload in requests:
            assert "chat_template_kwargs" not in payload
            assert "12025" in json.dumps(payload["messages"], ensure_ascii=False)
        service.review(identity, "approve")
        assert (await service.publish(identity))["status"] == "published"
        assert len(posted) == 2 and posted[1]["message"] == [saved["text"]]
        assert all(item["parent"] == ["123"] and item["root"] == ["120"] for item in posted)
        root = store.one("SELECT * FROM account_writes")
        child = store.one("SELECT * FROM operation_write_retries")
        assert root["status"] == "rejected" and child["status"] == "published"
        assert root["intent"] == child["intent"] and root["token"] == child["previous_token"]
        assert runtime.continuations.find("comments", identity)["state"] == "completed"
    finally:
        await service.close()
        await service.account.close()


async def test_high_explicit_budget_does_not_strand_body_after_decision_refund(settings, store, runtime):
    service, identity, posted, requests = await prepared_service(settings, store, runtime, max_tokens=65536)
    try:
        continuation_id = await reject_manual_publish(service, identity)
        assert (await service.resume_continuation(identity, continuation_id))["status"] == "pending_review"
        assert [item["max_tokens"] for item in requests] == [1, 65536, 1, 65536]
        row = runtime.continuations.find("comments", identity)
        assert row["budget"] == {"model_calls": 4, "input_tokens": 800, "output_tokens": 42}
        assert row["limits"]["max_output_tokens"] == 0 and len(posted) == 1
        assert row["limits"]["generation_max_tokens"] == 65536
    finally:
        await service.close()
        await service.account.close()


@pytest.mark.parametrize("diagnostic", [False, True])
async def test_platform_revision_diagnostic_is_manual_only_but_clean_revision_keeps_auto_delivery(settings, store, runtime, diagnostic):
    revised = "选默认配置，选默认配置，选默认配置。" if diagnostic else "这锅饭我先替你闻香，火候放慢一点。"
    service, identity, posted, requests = await prepared_service(settings, store, runtime, revision_text=revised)
    service.operations.configure({"enabled": True, "max_per_hour": 0, "max_per_day": 0, "recipient_cooldown_seconds": 0},
        account_id="100", character=runtime.character)
    store.set("browsing_policy", BrowsingPolicy(autonomous_window={"enabled": False}, reply_enabled=True, reply_auto_publish=True,
        max_per_hour=0, max_per_day=0, recipient_cooldown_seconds=0).model_dump())
    store.execute("UPDATE drafts SET status='pending_review',account_id='100' WHERE id=?", (identity,))
    try:
        result = await service.publish(identity, automatic=True)
        row = runtime.continuations.find("comments", identity)
        model_calls = len(requests)
        assert len([request for request in requests if request["max_tokens"] != 1]) == 2
        if not diagnostic:
            assert result["status"] == "published" and row["state"] == "completed" and len(posted) == 2
            return
        assert result["status"] == "pending_review" and row["state"] == "awaiting_review"
        assert row["feedback"]["kind"] == "style_diagnostic" and len(posted) == 1
        assert store.one("SELECT text FROM drafts WHERE id=?", (identity,))["text"] == revised
        assert not store.all("SELECT * FROM operation_write_retries")
        with pytest.raises(ValueError, match="正文诊断"):
            runtime.continuations.ticket(row["id"], row["trigger_feedback"]["write_token"], {"text": revised}, automatic=True)
        assert (await service.publish(identity, automatic=True))["status"] == "pending_review"
        assert len(posted) == 1 and len(requests) == model_calls
        service.review(identity, "approve")
        assert (await service.publish(identity))["status"] == "published"
        assert len(posted) == 2 and len(requests) == model_calls
    finally:
        await service.close()
        await service.account.close()


@pytest.mark.parametrize("action,state", [("wait", "waiting"), ("abandon", "abandoned")])
async def test_platform_feedback_can_defer_without_another_write(settings, store, runtime, action, state):
    service, identity, posted, requests = await prepared_service(settings, store, runtime, action=action)
    try:
        continuation_id = await reject_manual_publish(service, identity)
        result = await service.resume_continuation(identity, continuation_id)
        assert result["continuation"]["state"] == state
        assert len(posted) == 1 and len(requests) == 2
        assert not store.one("SELECT * FROM operation_write_retries")
    finally:
        await service.close()
        await service.account.close()


@pytest.mark.parametrize("mode", ["disabled", "wait"])
async def test_human_can_edit_approve_and_submit_after_definite_rejection_without_more_model_calls(
    settings, store, runtime, mode
):
    service, identity, posted, requests = await prepared_service(settings, store, runtime, action="wait")
    if mode == "disabled":
        service.operations.configure({"max_recoveries": 0})
    try:
        continuation_id = await reject_manual_publish(service, identity)
        if mode == "wait":
            assert (await service.resume_continuation(identity, continuation_id))["continuation"]["state"] == "waiting"
        else:
            assert runtime.continuations.get(continuation_id)["state"] == "checkpoint"
        calls = len(requests)
        corrected = "我自己改好的饭锅回复，火候慢一点。"
        service.review(identity, "approve", text=corrected)
        assert (await service.publish(identity))["status"] == "published"
        assert len(posted) == 2 and posted[1]["message"] == [corrected] and len(requests) == calls
        root = store.one("SELECT * FROM account_writes")
        child = store.one("SELECT * FROM operation_write_retries")
        assert root["status"] == "rejected" and child["status"] == "published"
        assert (
            root["intent"] == child["intent"]
            and root["token"] == child["previous_token"]
            and child["automatic"] == 0
        )
    finally:
        await service.close()
        await service.account.close()


@pytest.mark.parametrize(
    "failure", ["unchanged", "unapproved", "active_lease", "source_changed", "automatic"]
)
async def test_human_revision_still_requires_changed_approved_bound_idle_manual_submission(
    settings, store, runtime, failure
):
    service, identity, posted, requests = await prepared_service(settings, store, runtime)
    service.operations.configure({"max_recoveries": 0})
    try:
        continuation_id = await reject_manual_publish(service, identity)
        original = store.one("SELECT text FROM drafts WHERE id=?", (identity,))["text"]
        text = original if failure == "unchanged" else "人工重新写好的新正文。"
        service.review(identity, "reject" if failure == "unapproved" else "approve", text=text)
        if failure == "active_lease":
            store.execute(
                "UPDATE operation_continuations SET owner='active-agent',lease_until=? WHERE id=?",
                (time.time() + 60, continuation_id),
            )
        if failure == "source_changed":
            store.execute("UPDATE comments SET content='原帖子已变更'")
        if failure in {"unapproved", "automatic"}:
            assert (await service.publish(identity, automatic=failure == "automatic"))[
                "status"
            ] == "pending_review"
        else:
            with pytest.raises(ValueError):
                await service.publish(identity)
        row = runtime.continuations.get(continuation_id)
        assert row["state"] == "checkpoint" and not row["manual_revision"]
        assert row["owner"] == ("active-agent" if failure == "active_lease" else None)
        assert len(posted) == 1 and not requests
        assert not store.all("SELECT * FROM operation_revision_tickets") and not store.all(
            "SELECT * FROM operation_write_retries"
        )
    finally:
        await service.close()
        await service.account.close()


async def test_expired_recovery_owner_is_fenced_by_manual_revision(settings, store, runtime):
    service, identity, posted, requests = await prepared_service(settings, store, runtime)
    service.operations.configure({"max_recoveries": 0})
    try:
        continuation_id = await reject_manual_publish(service, identity)
        store.execute(
            "UPDATE operation_continuations SET owner='expired-agent',lease_until=? WHERE id=?",
            (time.time() - 1, continuation_id),
        )
        service.review(identity, "approve", text="用户重新审核过的新正文。")
        assert (await service.publish(identity))["status"] == "published"
        runtime.continuations._state(continuation_id, "checkpoint", owner="expired-agent")
        row = runtime.continuations.get(continuation_id)
        assert row["state"] == "completed" and row["owner"] is None and row["manual_revision"]
        assert len(posted) == 2 and not requests
    finally:
        await service.close()
        await service.account.close()


async def test_unknown_cannot_take_manual_revision_path_even_if_draft_is_changed(settings, store, runtime):
    service, identity, posted, requests = await prepared_service(settings, store, runtime, unknown=True)
    try:
        with pytest.raises(ValueError):
            await service.publish(identity)
        # The ordinary review API rejects this edit. Simulate stale state to
        # verify the common facade still checks the original unknown attempt.
        store.execute("UPDATE drafts SET text='新的候选',status='approved' WHERE id=?", (identity,))
        with pytest.raises(ValueError):
            await service.publish(identity)
        row = runtime.continuations.find("comments", identity)
        assert row["state"] == "needs_reconciliation" and not row["manual_revision"]
        assert len(posted) == 1 and not requests and len(service.reconciliation_requests) == 2
        assert not store.all("SELECT * FROM operation_revision_tickets")
    finally:
        await service.close()
        await service.account.close()


async def test_unknown_is_never_revision_or_second_post(settings, store, runtime):
    service, identity, posted, requests = await prepared_service(settings, store, runtime, unknown=True)
    try:
        for _ in range(2):
            with pytest.raises(ValueError):
                await service.publish(identity)
        assert len(posted) == 1 and not requests
        assert len(service.reconciliation_requests) == 2
        assert store.one("SELECT status FROM account_writes")["status"] == "uncertain"
        assert runtime.continuations.find("comments", identity)["state"] == "needs_reconciliation"
    finally:
        await service.close()
        await service.account.close()


async def test_unknown_read_back_positive_receipt_resolves_without_resend(settings, store, runtime):
    service, identity, posted, requests = await prepared_service(
        settings, store, runtime, unknown=True, delivered=True
    )
    try:
        result = await service.publish(identity)
        assert result["status"] == "published" and len(posted) == 1 and not requests
        root = store.one("SELECT token,status FROM account_writes")
        resolved = runtime.operations.get_attempt(root["token"])
        assert root["status"] == "uncertain" and resolved["resolved_status"] == "published"
        assert resolved["resolution_receipt"]["rpid"] == "321"
        assert store.one("SELECT status FROM drafts")["status"] == "published"
        assert not store.one("SELECT name FROM sqlite_master WHERE name='operation_channel_blocks'")
    finally:
        await service.close()
        await service.account.close()


async def test_existing_parent_meter_is_reused_without_double_reservation(settings, store, runtime):
    service, identity, posted, requests = await prepared_service(settings, store, runtime)
    config = BrowsingPolicy(max_model_calls=8, max_input_tokens=1048576, max_output_tokens=65536).model_dump()
    parent, _ = runtime.browsing_repository.create_round("100", runtime.character, config, 0, True)
    try:
        with GenerationMeter(runtime.browsing_repository, parent["id"]):
            continuation_id = await reject_manual_publish(service, identity)
            assert (await service.resume_continuation(identity, continuation_id))["status"] == "pending_review"
        row = runtime.continuations.find("comments", identity)
        assert row["parent_round_id"] == parent["id"] and row["deadline"] == parent["deadline"]
        assert row["budget"]["model_calls"] == 4 and row["budget"]["output_tokens"] == 42
        own = store.one("SELECT budget FROM operation_continuation_budgets WHERE id=?", (row["id"],))
        assert json.loads(own["budget"])["model_calls"] == 0
        assert len(requests) == 4 and len(posted) == 1
    finally:
        await service.close()
        await service.account.close()


async def test_tight_parent_rejects_generation_before_an_extra_request(settings, store, runtime):
    service, identity, posted, requests = await prepared_service(settings, store, runtime)
    parent, _ = runtime.browsing_repository.create_round(
        "100", runtime.character, BrowsingPolicy(max_model_calls=1).model_dump(), 0, True
    )
    try:
        with GenerationMeter(runtime.browsing_repository, parent["id"]):
            continuation_id = await reject_manual_publish(service, identity)
            result = await service.resume_continuation(identity, continuation_id)
        assert result["continuation"]["state"] == "checkpoint"
        assert result["continuation"]["budget"]["model_calls"] == 1
        assert len(requests) == 1 and requests[0]["max_tokens"] == 1 and len(posted) == 1
    finally:
        await service.close()
        await service.account.close()


async def test_positive_resolution_survives_local_bookkeeping_failure_without_resend(
    settings, store, runtime, monkeypatch
):
    service, identity, posted, requests = await prepared_service(
        settings, store, runtime, unknown=True, delivered=True
    )
    execute = store.execute
    failed = False

    def fail_once(sql, args=()):
        nonlocal failed
        if "UPDATE drafts SET status='published'" in sql and not failed:
            failed = True
            raise OSError("isolated bookkeeping failure")
        return execute(sql, args)

    monkeypatch.setattr(store, "execute", fail_once)
    try:
        with pytest.raises(ValueError, match="本地记录待同步"):
            await service.publish(identity)
        token = store.one("SELECT token FROM account_writes")["token"]
        assert service.operations.get_attempt(token)["resolved_status"] == "published"
        assert runtime.continuations.find("comments", identity)["state"] == "needs_reconciliation"
        assert (await service.publish(identity))["status"] == "published"
        assert len(posted) == 1 and len(service.reconciliation_requests) == 2 and not requests
        assert not store.all("SELECT * FROM operation_write_retries")
    finally:
        await service.close()
        await service.account.close()


async def test_source_changed_during_rejected_post_keeps_original_feedback_without_model_call(
    settings, store, runtime, monkeypatch
):
    service, identity, posted, requests = await prepared_service(settings, store, runtime)
    publish = service.account.adapter.publish

    async def changed(*args, **kwargs):
        try:
            return await publish(*args, **kwargs)
        finally:
            store.execute("UPDATE comments SET content='原帖在请求期间已变化'")

    monkeypatch.setattr(service.account.adapter, "publish", changed)
    try:
        continuation_id = await reject_manual_publish(service, identity)
        with pytest.raises(ValueError, match="原始目标或来源已变化"):
            await service.resume_continuation(identity, continuation_id)
        row = runtime.continuations.find("comments", identity)
        root = store.one("SELECT token FROM account_writes")
        assert (
            row["state"] == "checkpoint"
            and row["binding"] == service.operations.get_attempt(root["token"])["binding"]
        )
        assert row["feedback"]["code"] == 12025 and row["original_output"]["text"] == posted[0]["message"][0]
        assert not requests and not store.all("SELECT * FROM operation_write_retries")
    finally:
        await service.close()
        await service.account.close()


@pytest.mark.parametrize(
    "output,visibility",
    [
        ({"action": "handoff_private", "text": "只给这位鱼宝看的正文"}, "private"),
        ("不完整的回应结构和正文", "unresolved"),
    ],
)
def test_uncertain_response_raw_is_private_scoped_and_never_creates_recipient(
    runtime, store, output, visibility
):
    from tuber_studio.operations.kernel.feedback import generation_view, private_generation_views

    char = runtime.character
    row = runtime.continuations.begin(
        "generation.browsing",
        "isolated-task",
        {
            "task": "generation",
            "schema": "ResponseDecision",
            "account_id": "100",
            "character": {"id": char["id"], "version": char["version"]},
        },
        {"kind": "validation_error", "message": "正文出现在验证错误中"},
        original_output=output,
    )
    runtime.continuations.bind_source_view(row["id"], "browsing", "task-1", "浏览回应生成记录")
    public = generation_view(runtime, row["id"], "browsing", "task-1")
    assert public["output_visibility"] == visibility
    assert public["original_output"] is None and public["revisions"] == []
    assert "正文出现在验证错误中" not in json.dumps(public, ensure_ascii=False)
    private = private_generation_views(runtime, "100", char)
    assert private[0]["original_output"] == output
    assert private[0]["resume_target"] == {"channel": "browsing", "local_id": "generation:task-1"}
    assert private_generation_views(runtime, "200", char) == []
    for table in ("dm_drafts", "dm_inbox"):
        if store.one("SELECT name FROM sqlite_master WHERE name=?", (table,)):
            assert not store.all("SELECT * FROM " + table)


@pytest.mark.parametrize("channel", ["messages", "dynamics"])
async def test_other_channels_revise_real_business_rejection_under_same_intent(
    settings, store, runtime, channel, monkeypatch
):
    from PIL import ImageFont

    from tuber_studio.infra.platforms.bilibili.messages import BilibiliMessagesAdapter
    from tuber_studio.operations.channels.direct_messages import DirectMessages
    from tuber_studio.operations.channels.dynamics import Dynamics
    from tuber_studio.operations.channels.dynamics import comment_card as dynamic_comment_card

    comments, comment_draft, _, requests = await prepared_service(settings, store, runtime)
    writes = []
    uploads = []
    if channel == "dynamics":
        monkeypatch.setattr(dynamic_comment_card, "_font", lambda size: ImageFont.load_default())

    def platform(request):
        if request.url.path == "/x/web-interface/nav":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "isLogin": True,
                        "mid": 100,
                        "wbi_img": {
                            "img_url": "https://i0.hdslb.com/bfs/wbi/" + "a" * 32 + ".png",
                            "sub_url": "https://i0.hdslb.com/bfs/wbi/" + "b" * 32 + ".png",
                        },
                    },
                },
            )
        if request.url.path == "/x/dynamic/feed/draw/upload_bfs" and channel == "dynamics":
            assert b"image/png" in request.content
            uploads.append(request)
            return httpx.Response(200, json={
                "code": 0, "data": {
                    "image_url": "https://i0.hdslb.com/bfs/new_dyn/comment.png",
                    "image_width": 960, "image_height": 240, "img_size": 12,
                },
            })
        expected = "/web_im/v1/web_im/send_msg" if channel == "messages" else "/x/dynamic/feed/create/dyn"
        assert request.url.path == expected and request.method == "POST"
        writes.append(
            parse_qs(request.content.decode()) if channel == "messages" else json.loads(request.content)
        )
        return httpx.Response(
            200,
            json={"code": 12025, "message": "message too long"}
            if len(writes) == 1
            else {"code": 0, "data": {"msg_key": 9001, "dyn_id_str": "9001"}},
        )

    def transport(adapter):
        previous = adapter.client
        adapter.client = httpx.AsyncClient(
            base_url=previous.base_url,
            headers=previous.headers,
            cookies=previous.cookies,
            transport=httpx.MockTransport(platform),
        )
        return previous

    if channel == "messages":
        adapter = BilibiliMessagesAdapter(comments.account.credentials)
        await transport(adapter).aclose()
        service = DirectMessages(settings, store, runtime, comments, adapter)
        await service.configure({"enabled": True})
        source, _ = service.ingest(
            {
                "message_id": "isolated-incoming",
                "platform_user_id": "200",
                "display_name": "鱼宝",
                "text": "想接着聊这锅饭。",
                "timestamp": time.time(),
                "account_id": "100",
            }
        )
        identity = service.enqueue("message", source, schedule=False)
        store.execute("UPDATE dm_drafts SET text='原来的正文',status='approved',answer_check=? WHERE id=?", (
            json.dumps({"generation_identity": runtime.identity_snapshot(runtime.character, "100")}), identity,
        ))
        send = service.send
    else:
        await transport(comments.account.adapter).aclose()
        store.execute(
            "UPDATE drafts SET status='published',account_id='100',receipt=? WHERE id=?",
            (json.dumps({"rpid": "77"}), comment_draft),
        )
        service = Dynamics(settings, store, runtime, comments)
        sources = service._sources()
        decision = service._save_decision(
            runtime.character,
            True,
            {
                "action": "post",
                "reason": "接着聊公开故事",
                "content": "原来的动态正文",
                "source_ids": [next(s["id"] for s in sources if s["type"] == "published_reply")],
                "next_evaluation_seconds": 1800,
            },
            sources,
        )
        identity = decision["post_id"]
        service.review(identity, "approve")
        send = service.publish
    try:
        if channel == "dynamics":
            with pytest.raises(PlatformRejected):
                await send(identity)
            assert len(writes) == len(uploads) == 1
            assert writes[0]["dyn_req"]["scene"] == 2
            assert "#reply" in writes[0]["dyn_req"]["content"]["contents"][0]["raw_text"]
            assert service._post(identity)["content"] == "原来的动态正文"
            assert service._post(identity)["status"] == "publish_failed"
            return
        result = await send(identity)
        assert result["status"] == "pending_review" and len(writes) == 1 and len(requests) == 4
        service.review(identity, "approve")
        assert (await send(identity))["status"] == "published" and len(writes) == 2
        root = store.one("SELECT * FROM account_writes")
        child = store.one("SELECT * FROM operation_write_retries")
        assert root["status"] == "rejected" and child["status"] == "published"
        assert root["intent"] == child["intent"] and root["token"] == child["previous_token"]
        assert all(write["msg[receiver_id]"] == ["200"] for write in writes)
        assert len(store.all("SELECT * FROM dm_attempts")) == 2
    finally:
        await service.close()
        await service.account.close()
        await comments.close()


@pytest.mark.parametrize("action", ["read_comments", "watch_frames", "read_more", "finish", "skip"])
def test_video_only_generation_actions_remain_public_and_do_not_create_private_inbox_entries(runtime, action):
    from tuber_studio.operations.kernel.feedback import generation_view, private_generation_views

    char = runtime.character
    value = {"action": action, "explanation": "盐水浮鸡蛋看明白了，按内容选择下一步", "text": ""}
    row = runtime.continuations.begin(
        "generation.browsing", "video-action",
        {"task": "generation", "schema": "ResponseDecision", "account_id": "100",
         "character": {"id": char["id"], "version": char["version"]}},
        {"kind": "generation_start"}, original_output=value,
    )
    public = generation_view(runtime, row["id"], "browsing", "task-1")
    assert public["original_output"] == value
    assert public.get("output_visibility") not in {"private", "unresolved"}
    assert not private_generation_views(runtime, "100", char)


async def test_platform_rejection_12014_exposes_code_and_triggers_comment_cooldown_without_revision(
    settings, store, runtime, monkeypatch
):
    from tuber_studio.core.errors import SendLimitReached, platform_rejection
    from tuber_studio.operations.channels.direct_messages import DirectMessages
    from tuber_studio.operations.channels.dynamics import Dynamics
    from tuber_studio.operations.kernel.feedback import FeedbackPublication
    from tuber_studio.operations.kernel.repository import BrowsingRepository
    from tuber_studio.operations.kernel.sends import OperationSends

    rejected = platform_rejection({"code": 12014, "message": "发送失败，已达到当前评论发送上限"})
    assert rejected.code == 12014
    assert rejected.wait_for == "rate_limit"
    assert "12014" in str(rejected) and "发送上限" in str(rejected)

    BrowsingRepository(store)
    service, identity, posted, requests = await prepared_service(settings, store, runtime)
    dm_service = DirectMessages(settings, store, runtime, service)
    dyn_service = Dynamics(settings, store, runtime, service)
    async def fail_on_rate_limit(item):
        async def send(_ticket, _binding, _body_hash):
            raise rejected

        async def prepare():
            pytest.fail("12014 rate_limit rejection must not enter revision preparation")

        return await FeedbackPublication(runtime, store, service.operations).submit(
            "comments",
            item["source_id"],
            prepare=prepare,
            send=send,
            apply_revision=lambda *_args, **_kwargs: None,
        )

    sends = OperationSends(
        store,
        service.operations,
        lambda: ("100", runtime.character["id"], runtime.character["version"]),
        fail_on_rate_limit,
        waiting_for_image=lambda _head: False,
    )
    service.operations.configure(
        {"enabled": True, "max_per_hour": 0, "max_per_day": 0, "recipient_cooldown_seconds": 0},
        account_id="100",
        character=runtime.character,
    )
    store.execute("UPDATE drafts SET status='approved',account_id='100' WHERE id=?", (identity,))
    before = time.time()
    sends.enqueue("comments", str(identity), approval="fixed-approval")
    try:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if sends.comments_cooldown_until("100") > before + 800:
                break
            await __import__("asyncio").sleep(0.02)
        assert sends.comments_cooldown_until("100") > before + 800
        assert not requests and not posted
        blocked = sends.preparation_block("100", "comments", {}, retry_seconds=60)
        assert isinstance(blocked, SendLimitReached) and "冷却中" in str(blocked)
    finally:
        await sends.close()
        await dyn_service.close()
        await dm_service.close()
        await service.close()
        await service.account.close()
