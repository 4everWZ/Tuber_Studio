"""End-to-end at the Studio HTTP boundary. All external reads are synthetic."""

import time

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.support.operations_helpers import ControlledPlatform
from tests.support.video_production import ready, script
from tuber_studio.app import create_app
from tuber_studio.core.activity import ActivityContext
from tuber_studio.core.plugins import PluginMeta
from tuber_studio.core.store import dump
from tuber_studio.infra.platforms.bilibili import video_feedback
from tuber_studio.infra.platforms.bilibili.video_upload import verify_bilibili_video_publication

ROOT = "/api/v1/operations/videos"


@pytest.fixture
def studio(settings, monkeypatch):
    app = create_app(settings, adapter=ControlledPlatform())
    rt = app.state.runtime
    rt.remotion_skill.planner_fn = script
    monkeypatch.setattr(rt.account, "display_account_id", lambda: "100")
    with TestClient(app, headers={"Authorization": "Bearer " + settings.admin_token}) as client:
        yield client, rt


def add(client, topic="一张纸能折几次"):
    response = client.post(
        ROOT + "/opportunities", json={"topic": topic, "evidence": "纸厚零点一毫米，层数每次翻倍。"}
    )
    assert response.is_success, response.text
    return next(t for t in response.json()["opportunities"] if t["topic"] == topic)


def select(client, topic):
    response = client.post(ROOT + "/select-topic", json={"id": topic["id"]})
    assert response.is_success, response.text
    return response.json()["job"]


def test_same_topic_one_job_scoped_retraction_and_gate(studio, monkeypatch):
    client, rt = studio
    topic = add(client)
    assert topic == add(client)
    assert topic in client.get(ROOT).json()["opportunities"]
    job = select(client, topic)
    assert job["plan"]["sources"][0]["source_id"] == topic["id"]
    assert job["id"] == select(client, topic)["id"]
    ready(rt, job["id"])
    url = ROOT + "/" + job["id"]
    view = client.get(url).json()["job"]
    review = dict(
        expected_content_hash=view["content_hash"],
        version=view["review"]["version"],
        decision="approved",
        narrative=True,
        audio=True,
        visuals=True,
    )
    assert client.post(url + "/review", json=review | {"audio": False}).status_code == 422
    accepted = client.post(url + "/review", json=review)
    assert accepted.is_success, accepted.text
    assert accepted.json()["job"]["review"]["deliverable"]
    assert not accepted.json()["job"]["publication_gate"]["can_auto_publish"]
    assert client.post(url + "/publish", json={"approved": True}).status_code == 409
    with monkeypatch.context() as mp:
        mp.setattr(rt.account, "display_account_id", lambda: "200")
        assert client.get(url + "/evolution").status_code == 409
        assert topic not in client.get(ROOT).json()["opportunities"]
        assert client.delete(ROOT + "/opportunities/" + topic["id"]).status_code == 409
    assert client.delete(ROOT + "/opportunities/" + topic["id"]).is_success
    assert client.post(ROOT + "/select-topic", json={"id": topic["id"]}).status_code == 409
    assert "撤回" in client.get(url).json()["job"]["publication_gate"]["reason"]
    rejected = client.post(url + "/generate", json={})
    assert rejected.status_code == 400 and "撤回" in rejected.text
    assert client.get(url + "/evolution").json()["factors"] == []


def test_blind_one_change_applied_without_mutating_policy_or_leaking_review_notes(studio):
    client, rt = studio
    job = ready(rt, select(client, add(client))["id"])
    url = ROOT + "/" + job["id"]
    before = rt.remotion_skill.policy()
    body = dict(
        factor="line_pause_seconds",
        value=0.65,
        hypothesis="停半拍再解释",
        expected_content_hash=job["content_hash"],
    )
    assert client.post(url + "/experiments", json=body | {"factor": "title"}).status_code == 409
    assert client.post(url + "/experiments", json=body | {"value": 7}).status_code == 409
    fork = client.post(url + "/experiments", json=body)
    assert fork.is_success, fork.text
    other = fork.json()["job"]
    assert other["plan"] == job["plan"] | {"line_pause_seconds": 0.65}
    assert client.post(url + "/experiments", json=body).json()["job"]["id"] == other["id"]
    assert not client.get(url + "/evolution").json()["experiments"][0]["can_vote"]
    ready(rt, other["id"], b"variant")
    trial = client.get(url + "/evolution").json()["experiments"][0]
    assert trial["can_vote"]
    a = client.get(trial["a_url"]).content
    b = client.get(trial["b_url"]).content
    assert {a, b} == {b"encoded", b"variant"}
    vote = {"choice": "a" if a == b"variant" else "b", "note": "这段私下审片意见不能出现在后续视频"}
    endpoint = url + "/experiments/" + trial["id"] + "/vote"
    result = client.post(endpoint, json=vote)
    assert result.is_success, result.text
    assert result.json()["experiments"][0]["winner_job_id"] == other["id"]
    assert client.post(endpoint, json=vote).status_code == 409
    after = select(client, add(client, "另一种折法"))
    assert after["plan"]["line_pause_seconds"] == 0.65
    assert vote["note"] not in str(after)
    assert rt.remotion_skill.policy() == before


def test_feedback_rejects_wrong_author_deduplicates_and_informs_next_pitch(studio, monkeypatch):
    client, rt = studio
    job = ready(rt, select(client, add(client))["id"])
    url = ROOT + "/" + job["id"] + "/feedback/refresh"
    assert client.post(url).status_code == 409
    bvid = "BV1000000001"
    rt.remotion_skill._update_job(job["id"], status="published", receipt_json=dump({"bvid": bvid, "aid": 42}))
    rt.store.execute(
        "INSERT INTO comments(video_id,comment_id,content,platform_user_id,imported_at) VALUES(?,?,?,?,?)",
        (bvid, "1", "如果换成更薄的纸呢", "200", time.time()),
    )
    row = {
        "bvid": bvid,
        "aid": 42,
        "owner": {"mid": "200"},
        "stat": {"view": 32, "like": 0, "coin": -1, "share": False},
    }

    async def read(receipt, account_id, **kwargs):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"code": 0, "data": row}))
        ) as fake:
            return await verify_bilibili_video_publication(receipt, account_id, client=fake, **kwargs)

    monkeypatch.setattr(video_feedback, "verify_bilibili_video_publication", read)
    assert client.post(url).status_code == 409
    row["owner"]["mid"] = "100"
    result = client.post(url)
    assert result.is_success, result.text
    assert result.json()["feedback"][0]["metrics"] == {"view": 32, "like": 0}
    assert len(client.post(url).json()["feedback"]) == 1
    row["stat"]["view"] = 44
    monkeypatch.setattr(
        "tuber_studio.agent.skills.remotion_publication.verify_bilibili_video_publication", read
    )
    assert client.post(ROOT + "/" + job["id"] + "/publish/recheck").is_success
    assert len(client.get(ROOT + "/" + job["id"] + "/evolution").json()["feedback"]) == 2
    assert len(client.post(url).json()["feedback"]) == 2
    leads = [t for t in client.get(ROOT).json()["opportunities"] if t["kind"] == "feedback"]
    assert len(leads) == 1 and "更薄" in leads[0]["topic"]
    assert select(client, leads[0])["plan"]["sources"][0]["source_id"] == leads[0]["id"]


async def test_agenda_selects_independent_topic_and_contains_source_failure(runtime, monkeypatch):
    rt = runtime
    await rt.agenda.close()
    monkeypatch.setattr(rt.remotion_skill, "_account_id", lambda: "100")
    rt.remotion_skill.planner_fn = script

    class Broken:
        meta = PluginMeta(domain="video_topic", id="broken", name="断开的来源")

        def topics(self, *_):
            raise RuntimeError

    reg = rt.plugins.get_registry("video_topic")
    reg.register(Broken())
    from tuber_studio.agent.skills.creation.models import Brief

    rt.video_evolution.add_brief(Brief(topic="纸张实验", evidence="用同一种纸比较两次不同的折法"))
    ctx = ActivityContext(
        account_id="100",
        character_id=rt.character["id"],
        character_version=rt.character["version"],
        now=time.time(),
        timezone="Asia/Taipei",
        allowed=True,
        fixed=True,
        occurrence="no-live",
    )
    plugin = rt.plugins.get_registry("activity").get("video")
    assert plugin.inspect(ctx).phase == "planning"
    await plugin.advance(ctx)
    assert (await plugin._task).ok
    (job,) = rt.remotion_skill.list_jobs()
    assert job["title"] == "纸张实验" and job["status"] == "script_planned"
    assert next(h for h in reg.list_health() if h.plugin_id == "broken").status == "degraded"
    assert rt.live.state == "stopped" and plugin.inspect(ctx).phase == "preparing"


def test_interest_material_rechecked_for_video_after_interest_withdrawal(studio):
    from tuber_studio.operations.channels.comments.timeline import observe_thread

    client, rt = studio
    observe_thread(
        rt.store, {"account_id": "100", "character_id": rt.character["id"], "round_id": "read"},
        "BV00TEST1234", [{"comment_id": "42", "user_id": "20", "username": "测试", "text": "窗台的纸鲸吹成了小扇子"}],
        via="test",
    )
    interests = "/api/v1/persona/interests"
    item = next(row for row in client.get(interests).json() if row["source_id"].startswith("comment:"))
    action = interests + "/" + item["id"] + "/actions"
    assert client.post(action, json={"expected_version": 0, "action": "save", "operation_id": "save"}).is_success
    topic = next(row for row in client.get(ROOT).json()["opportunities"] if row["id"] == "interest:" + item["id"])
    job = select(client, topic)
    assert client.post(action, json={"expected_version": 1, "action": "drop", "operation_id": "drop"}).is_success
    assert topic not in client.get(ROOT).json()["opportunities"]
    blocked = client.post(ROOT + "/" + job["id"] + "/generate", json={})
    assert blocked.status_code == 400 and "来源已变化" in blocked.text


def test_public_sources_rechecked_after_visibility_change(studio):
    from tuber_studio.persona.control_overrides import PERSONA_FICTIONAL_LIFE_ENABLED_KEY

    client, rt = studio
    char = rt.character
    private = "个人私密采访中的完整秘密内容"
    rt.unified_memory.add_memory(private, scope="owner", character_id=char["id"])
    public = rt.unified_memory.add_memory(
        "想拍一段雨滴落在水面的画面", scope="public", character_id=char["id"]
    )
    rt.store.set(PERSONA_FICTIONAL_LIFE_ENABLED_KEY, True)
    rt.store.execute(
        "INSERT INTO fictional_life_events VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            "life-1",
            "100",
            char["id"],
            char["version"],
            "今天在虚构小店里做了一盏小灯",
            time.time(),
            "{}",
            1,
            0,
            1,
        ),
    )
    shelf = client.get(ROOT).json()["opportunities"]
    assert private not in str(shelf)
    assert (
        client.post(ROOT + "/opportunities", json={"topic": "问题", "evidence": private}).status_code == 409
    )
    story = next(item for item in shelf if item["kind"] == "story")
    memory = next(item for item in shelf if item["kind"] == "memory")
    assert "虚构" in story["source_label"]
    jobs = [select(client, item) for item in (story, memory)]
    rt.fictional_life.set_visibility(
        "life-1", account_id="100", character_id=char["id"], public_allowed=False
    )
    rt.unified_memory.delete_memory(public["id"])
    changed = client.get(ROOT).json()["opportunities"]
    assert story not in changed and memory not in changed
    for job in jobs:
        with pytest.raises(ValueError):
            rt.video_evolution.assert_sources(job)


def test_blind_vote_rejects_replaced_file_and_script_drift(studio):
    client, rt = studio
    job = ready(rt, select(client, add(client))["id"])
    url = ROOT + "/" + job["id"]
    body = dict(
        factor="line_pause_seconds",
        value=0.55,
        hypothesis="留出呼吸间隔",
        expected_content_hash=job["content_hash"],
    )
    other = client.post(url + "/experiments", json=body).json()["job"]
    ready(rt, other["id"], b"variant")
    trial = client.get(url + "/evolution").json()["experiments"][0]
    assert trial["can_vote"]
    path, _ = rt.remotion_skill.resolve_job_media(other["id"], "video")
    path.write_bytes(b"replacement")
    endpoint = url + "/experiments/" + trial["id"] + "/vote"
    assert client.post(endpoint, json={"choice": "b", "note": "有变化"}).status_code == 409
    assert client.get(trial["a_url"]).status_code == 409
    rt.remotion_skill.update_job_plan(other["id"], {"title": "改成另外一个开头"})
    ready(rt, other["id"], b"variant")
    assert not client.get(url + "/evolution").json()["experiments"][0]["can_vote"]


async def test_director_can_choose_or_decline_but_cannot_import_new_evidence(runtime, monkeypatch):
    from tuber_studio.agent.skills.creation.models import Brief

    rt = runtime
    await rt.agenda.close()
    editor = rt.video_evolution
    editor.add_brief(Brief(topic="气泡", evidence="两只水杯的光线方向不同"))
    editor.add_brief(Brief(topic="折纸", evidence="层数是二的幂"))
    slate = editor.opportunities()
    selected = next(t for t in slate if t.topic == "气泡")
    reply = dict(
        id=selected.id,
        question="气泡为什么发亮？",
        development="先看两只杯子的反光差异",
        audience="辨别光源的位置",
        reason="同一杯水在不同光线下的变化值得演示",
        video_mode="explainer",
    )

    async def director(*args, **kwargs):
        return reply

    monkeypatch.setattr(rt.operation_llm, "generate_json", director)
    assert (await editor.choose(slate)).id == selected.id
    reply["id"] = ""
    assert not (await editor.choose(slate)).id
    clips = [topic.model_copy(update={"clip_id": str(i)}) for i, topic in enumerate(slate)]
    monkeypatch.setattr(rt.remotion_skill, "environment_status", lambda: {"omni_llm": {"ready": True}})
    assert not (await editor.choose(clips)).id
    monkeypatch.setattr(rt.remotion_skill, "environment_status", lambda: {"omni_llm": {"ready": False}})
    assert (await editor.choose(clips)).id == clips[0].id
    reply["id"] = "made_up"
    with pytest.raises(ValueError, match="绑定"):
        await editor.choose(slate)
    assert not rt.remotion_skill.list_jobs()


def test_comparison_cannot_mix_voice_inputs_or_template_versions(studio):
    client, rt = studio
    base = ready(rt, select(client, add(client))["id"])
    url = ROOT + "/" + base["id"]
    variant = client.post(
        url + "/experiments",
        json={
            "factor": "line_pause_seconds",
            "value": 0.72,
            "hypothesis": "换气是否更自然",
            "expected_content_hash": base["content_hash"],
        },
    ).json()["job"]
    ready(rt, variant["id"], b"comparison")
    rt.remotion_skill._update_job(variant["id"], manifest_json=dump({"voice_key": "different-voice"}))
    assert not client.get(url + "/evolution").json()["experiments"][0]["can_vote"]


async def test_passing_on_a_slate_does_not_consume_first_source(runtime, monkeypatch):
    from tuber_studio.agent.skills.creation.models import Brief, EditorialChoice

    rt = runtime
    await rt.agenda.close()
    skill = rt.remotion_skill
    monkeypatch.setattr(skill, "_account_id", lambda: "100")
    skill.planner_fn = script
    editor = rt.video_evolution
    editor.add_brief(Brief(topic="昨天的纸船", evidence="观察不同纸张的吸水速度"))
    original = next(item for item in editor.opportunities() if item.topic == "昨天的纸船")
    plugin = rt.plugins.get_registry("activity").get("video")
    ctx = ActivityContext(
        account_id="100",
        character_id=rt.character["id"],
        character_version=rt.character["version"],
        now=time.time(),
        timezone="Asia/Taipei",
        allowed=True,
        fixed=False,
        occurrence="",
    )

    async def abstain(_):
        return EditorialChoice(id="", question="", development="", audience="", reason="今天先不做")

    monkeypatch.setattr(editor, "choose", abstain)
    await plugin.advance(ctx)
    assert (await plugin._task).ok
    assert not plugin.inspect(ctx).demand
    fixed = ctx.model_copy(update={"occurrence": "next", "fixed": True})
    assert original in plugin._next(fixed)[0].topics
    editor.add_brief(Brief(topic="今天的冰块", evidence="比较不同表面的融化速度"))
    fresh = ctx.model_copy(update={"now": time.time()})
    assert original in plugin._next(fresh)[0].topics
    assert not skill.list_jobs()


def test_planner_memory_audit_survives_rewrite_fork_restart_and_preference_change(studio):
    from tuber_studio.agent.skills.remotion_video import RemotionVideoSkill

    client, rt = studio
    skill = rt.remotion_skill
    scope = rt.video_evolution.scope().key()
    item = rt.unified_memory.add_memory("今天观察了一张纸的切面", scope="public", character_id=scope[1])
    packets = []

    def observe(messages, schema, packet):
        packets.append(packet)
        return script(messages, schema, packet)

    skill.planner_fn = observe
    result = client.post(ROOT + "/plan", json={"topic": "纸张切面"})
    assert result.is_success, result.text
    assert packets[0]["public_memories"][0]["id"] == item["id"]
    key = result.json()["job"]["id"]
    assert "public_saved" not in result.text
    # The model paraphrased the source without including its ID in the returned script.
    assert item["id"] not in str(skill.get_job(key)["plan"])
    job = skill.update_job_plan(key, {"summary": "更新后的梗概"})["job"]
    fork = skill.fork_plan(job, job["plan"])
    for identity in (key, fork["job_id"]):
        ready(rt, identity)
        assert not skill.review_state(skill.get_job(identity))["source_error"]
    rt.daily_memory.set_preference(scope, False)
    rt.daily_memory.set_preference(scope, True)
    restarted = RemotionVideoSkill(rt, rt.store)
    for identity in (key, fork["job_id"]):
        assert "记忆设置" in restarted.publication_gate(restarted.get_job(identity))["reason"]
        view = client.get(ROOT + "/" + identity).json()["job"]
        assert not rt.video_evolution.factors(skill.get_job(identity))
        assert "记忆设置" in view["review"]["source_error"]
        assert not view["publication_gate"]["can_auto_publish"]
