"""Zero-platform-write article, source, revision, authority and receipt replays."""

from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from tests.support.operations_helpers import ControlledPlatform
from tuber_studio.agent.skills.creation.articles import ArticleCheck
from tuber_studio.app import create_app

BASE = "/api/v1/operations/articles"
VIDEOS = "/api/v1/operations/videos"


@pytest.fixture
def studio(settings):
    app = create_app(settings, adapter=ControlledPlatform())
    with TestClient(app, headers={"Authorization": "Bearer " + settings.admin_token}) as client:
        runtime = app.state.runtime
        runtime.account.display_account_id = lambda: "writer"
        result = client.post(
            VIDEOS + "/opportunities",
            json={"topic": "写一篇架构介绍", "evidence": "公开来源与章节内容。" * 30},
        )
        assert result.is_success, result.text
        key = next(t["id"] for t in result.json()["opportunities"] if t["removable"])
        yield client, runtime, key


def begin(client, key):
    res = client.post(BASE, json={"source_id": key, "compose": False})
    assert res.is_success, res.text
    return res.json()


def test_article_revision_scope_and_withdrawal(studio):
    client, runtime, source = studio
    item = begin(client, source)
    assert item["state"] == "draft" and "ATC_BASE" in item["blocked"]
    assert not runtime.articles.policy()["auto_publish_enabled"]
    assert not client.post(VIDEOS + "/select-topic", json={"id": source}).is_success
    assert runtime.store.one("SELECT COUNT(*) AS n FROM remotion_video_jobs")["n"] == 0
    url = BASE + "/" + item["id"]
    body = item["body"]
    body["sections"][0].update(code="print(1)", diagram=["输入", "处理"], caption="结构图")
    patch = {"revision": 1, "body": body}
    body["title"] = "http://192.168.1.2"
    assert not client.put(url, json=patch).is_success
    body["title"] = "修订正文"
    assert client.put(url, json=patch).json()["revision"] == 2
    assert not client.put(url, json=patch).is_success
    assert client.get(url + "?revision=1").json()["body"]["title"] == "写一篇架构介绍"
    assert client.get(url).json()["body"]["title"] == "修订正文"
    client.put(BASE + "/policy", json={"auto_publish_enabled": True}).raise_for_status()
    assert runtime.articles.grant()
    assert not runtime.remotion_skill.policy().auto_publish_enabled
    runtime.account.display_account_id = lambda: "second"
    assert not client.get(url).is_success
    assert not runtime.articles.grant()
    runtime.account.display_account_id = lambda: "writer"
    client.delete(VIDEOS + "/opportunities/" + source).raise_for_status()
    assert client.get(url).json()["body"] is None
    assert client.get(BASE).json()["articles"][0]["title"] == "原素材已不可用"
    assert not client.post(url + "/review", json={"revision": 2}).is_success


def test_chat_and_schedule_use_public_topics_and_live_grant(studio):
    from types import SimpleNamespace

    from tuber_studio.agent.skills.creation.article_tools import WorkspaceRequest
    from tuber_studio.agent.tasks.delegation import TASK_TOOL_PROFILES, private_tools

    assert TASK_TOOL_PROFILES["article_creation"] == ("article_workspace",)

    client, runtime, source = studio
    service = runtime.articles
    req = SimpleNamespace(scope=runtime.tasks.scope())
    tool = runtime.tasks.tools["article_workspace"]
    assert "article_workspace" not in private_tools(runtime.tasks.tools, [{"tool": "authorized_inbox_text"}])
    ideas = client.portal.call(tool.run, req, WorkspaceRequest(action="ideas"))
    assert any(t["id"] == source for t in ideas["topics"])
    article = begin(client, source)
    assert (
        client.portal.call(tool.run, req, WorkspaceRequest(action="read", identity=article["id"])) == article
    )
    req.scope = ["different"]
    with pytest.raises(ValueError):
        client.portal.call(tool.run, req, WorkspaceRequest(action="read", identity=article["id"]))
    assert service.used(runtime.video_evolution.scope()) == {source}


def test_reopened_grant_does_not_submit_an_inflight_article(studio):
    from tuber_studio.agent.skills.creation.articles import ArticlePolicy
    from tuber_studio.core.articles import Article, Section

    client, runtime, source = studio
    transport = runtime.account.article_client = OpenClient()
    service = runtime.articles
    service.configure(ArticlePolicy(auto_publish_enabled=True))

    async def revoke(*args):
        service.configure(ArticlePolicy(auto_publish_enabled=False))
        service.configure(ArticlePolicy(auto_publish_enabled=True))
        return Article(
            title="系统介绍",
            summary="公开摘要" * 60,
            category=12,
            collection=7,
            sections=[Section(heading="架构", text="已核实的公开说明" * 50)],
        )

    service.infer = revoke
    article = client.portal.call(service.create_for_schedule, service.source(source), lambda: True)
    assert article["state"] == "draft" and not transport.calls


class OpenClient:
    account_id = "writer"
    scopes = {"ATC_BASE"}
    supports_ai_declaration = True
    article_categories = {12}
    article_collections = {7}

    def __init__(self):
        self.calls = []

    async def add_article(self, payload, *, ai_generated, request_key, before_send):
        before_send()
        assert ai_generated and payload["list_id"] == 7
        self.calls.append(request_key)
        raise TimeoutError()

    async def read_article_status(self, **kwargs):
        return {
            "state": "visible",
            "account_id": "writer",
            "article_id": "123",
            "metrics": {"reads": 21},
            "events": [
                {
                    "event_id": "abc",
                    "resource": "article",
                    "article_id": "123",
                    "author_id": "writer",
                    "kind": "reply",
                    "root_id": "root",
                    "parent_id": "root",
                    "text": "确有新问题",
                    "occurred_at": 45,
                }
            ],
        }


def test_article_uncertain_then_reconcile_once(studio):
    client, runtime, source = studio
    transport = runtime.account.article_client = OpenClient()
    article = begin(client, source)
    service = runtime.articles
    service.infer = AsyncMock(return_value=ArticleCheck(ready=True, reason="已核实文稿"))
    body = article["body"]
    body.update(summary="摘要" * 110, category=12, collection=7)
    url = BASE + "/" + article["id"]
    client.put(url, json={"revision": 1, "body": body}).raise_for_status()
    rev = {"revision": 2}
    assert client.post(url + "/review", json=rev).json()["state"] == "reviewed"
    receipt = client.post(url + "/submit", json=rev)
    assert receipt.is_success, receipt.text
    assert receipt.json()["state"] == "unknown"
    assert not client.post(url + "/submit", json=rev).is_success
    for _ in range(2):
        recovered = client.post(url + "/reconcile")
        assert recovered.is_success, recovered.text
        assert recovered.json()["state"] == "visible" and recovered.json()["metrics"] == {"reads": 21}
        assert len([e for e in recovered.json()["events"] if e["kind"] == "reply"]) == 1
    assert len(transport.calls) == 1


def test_article_automatic_grant_not_inherited(studio):
    client, runtime, source = studio
    service = runtime.articles
    transport = runtime.account.article_client = OpenClient()
    client.put(BASE + "/policy", json={"auto_publish_enabled": True}).raise_for_status()
    from tuber_studio.core.articles import Article, Section

    body = Article(
        title="系统介绍",
        summary="摘要" * 110,
        category=12,
        collection=7,
        sections=[Section(heading="架构", text="说明" * 120)],
    )
    service.infer = AsyncMock(side_effect=[body, ArticleCheck(ready=True, reason="已核实")])
    result = client.portal.call(service.create_for_schedule, service.source(source), lambda: True)
    assert result["state"] == "unknown" and len(transport.calls) == 1
    assert not runtime.video_evolution.opportunities(unused=True)
