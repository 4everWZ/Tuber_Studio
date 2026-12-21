"""Editorial choices and cooldowns across everyday and scheduled dynamics."""

import json
import time
from types import SimpleNamespace

import pytest

from tests.support.operations_helpers import browsing as browsing
from tests.support.operations_helpers import service as service
from tuber_studio.core.errors import SendLimitReached
from tuber_studio.core.store import dump
from tuber_studio.infra.inference.responses_provider import FunctionCall, ResponseTurn
from tuber_studio.infra.platforms.bilibili.urls import comment_href
from tuber_studio.operations.channels.comments.timeline import observe_thread
from tuber_studio.operations.channels.dynamics import publisher
from tuber_studio.operations.channels.dynamics.dedup import (
    filter_auto_dynamic_sources,
    guard_auto_dynamic,
    recent_consumed_source_ids,
)
from tuber_studio.operations.channels.dynamics.publisher import _publication_point
from tuber_studio.operations.channels.dynamics.turns import (
    _format_dynamic_sources,
    _verify_draft_sources,
    unbound_source_review,
)
from tuber_studio.operations.kernel.public_expression import reserve_expression


def test_closeout_projects_action_without_attributing_a_public_reply_to_its_recipient():
    event = {"type": "closeout_event", "text": "鼓点在隧道里接成了轮唱", "reference": {"author_name": "另一位听众"}}
    reply, liked, watched = (
        _format_dynamic_sources([event | {"event_kind": kind}])
        for kind in ("public_reply", "confirmed_like", "watched_video")
    )
    assert "已公开回复的讨论" in reply and "另一位听众" not in reply
    assert "点赞对象" in liked and "另一位听众" not in liked
    assert "观看素材" in watched and "另一位听众" in watched
    assert all(event["text"] in context for context in (reply, liked, watched))


def _skip():
    return ResponseTurn("skip", (FunctionCall("skip-call", "decide_dynamic_editorial", {
        "decision": "wait", "reason": "还没想好", "source_ids": [], "angle": "",
        "opening_approach": "", "next_evaluation_seconds": 1800,
    }),), "", {})


def _editorial_draft(source_ids=(), *, reason="独立发现", angle="分享本次具体观察"):
    return ResponseTurn("editorial-draft", (FunctionCall("ed-call", "decide_dynamic_editorial", {
        "decision": "draft", "reason": reason, "source_ids": list(source_ids), "angle": angle,
        "opening_approach": "", "next_evaluation_seconds": 1800,
    }),), "", {})


@pytest.mark.parametrize("change,error", [
    ({"source_id": "unread"}, "ID 不在本次获准取材中"),
    ({"source_excerpt": "原素材没有这句话"}, "素材原文片段未能核对"),
    ({"caption_excerpt": "正文没有这句话"}, "正文对应片段未能核对"),
])
def test_source_diagnostics_distinguish_material_and_caption(change, error):
    source = {"id": "read", "text": "鸡蛋浮起来了"}
    caption = "加盐后鸡蛋漂到水面。"
    claim = {"source_id": source["id"], "source_excerpt": source["text"], "caption_excerpt": "漂到水面"} | change
    with pytest.raises(ValueError, match=error):
        _verify_draft_sources({"content": caption, "sources": [claim]}, caption, {source["id"]: source})


def test_repeated_quote_in_same_comment_projection_needs_only_one_binding():
    video = "BV00TEST1234"
    quote = "水里的光斑一直晃到山洞深处"
    sources = [
        {"id": "original", "type": "public_comment", "text": quote, "source_url": comment_href(video, "42")},
        {"id": "actual_reply", "type": "published_reply", "text": "这一段的打光很特别",
         "source_url": comment_href(video), "original_comment": {"id": "42"}},
        {"id": "separate_reply", "type": "published_reply", "text": "我倒回去了两遍",
         "source_url": comment_href(video), "original_comment": {"id": "52"}},
    ]
    caption = f"「{quote}」，我忍不住多看了一会儿。"
    assert unbound_source_review(caption, sources, ["actual_reply"]) is None
    assert "未绑定" in unbound_source_review(caption, sources, ["separate_reply"])


@pytest.mark.parametrize("case", ["quote", "link", "unbound_at", "bound", "association", "common", "holiday", "other_link", "manual",
                                  "legacy_quote", "legacy_bound"])
async def test_dynamic_review_for_explicit_citation_without_binding(browsing, monkeypatch, case):
    dynamics = browsing.dynamics
    account = "100"
    dynamics.account.display_account_id = lambda: account
    dynamics.account.credentials = {"sessdata": "test", "csrf": "test"}
    char = dynamics._character()
    dynamics.operations.configure({"enabled": True}, account_id=account, character=char)
    resource, other = "BV00TEST1234", "BV00TEST1235"
    quote = "海底探照灯一开，仿佛龙宫街上挂满了灯笼"
    for video, cid, text in ((resource, "42", quote), (resource, "43", quote), (other, "52", "好耶"),
                             (other, "53", "祝大家圣诞节快乐")):
        observe_thread(dynamics.store, {"account_id": account, "character_id": char["id"], "round_id": "read"}, video,
                       [{"comment_id": cid, "user_id": "20", "username": f"实验员{cid}", "text": text}], via="test")
    source_id = f"comment:{resource}:42:42"
    caption = f"有人留言「{quote}」，我已经想好排场了。"
    claims = []
    if case == "link":
        caption = "好想看看这段龙宫表演 " + comment_href(resource, "42")
    elif case == "unbound_at":
        caption = "@实验员42 我想起龙宫的灯笼了。"
    elif case in {"bound", "association", "other_link", "legacy_bound"}:
        claims = [{"source_id": source_id, "source_excerpt": quote, "caption_excerpt": quote}]
        if case == "association":
            caption += "我倒回去看了两遍，感觉尾巴都要伸进水里当探照灯了。"
        if case == "other_link":
            caption += "，顺便贴个别的故事 " + comment_href(other, "52")
    elif case == "common":
        caption = "「好耶」，我的窗帘被风吹得像刚拆开的旗子。"
    elif case == "holiday":
        caption = "「祝大家圣诞节快乐」，今天想把围巾系成蝴蝶结。"
    sends = []

    async def respond(inputs, **options):
        prompt = json.dumps(inputs, ensure_ascii=False)
        assert source_id in prompt and quote in prompt and options["tool_choice"] == "required"
        if any(tool["name"] == "decide_dynamic_editorial" for tool in options["tools"]):
            return _editorial_draft([source_id] if claims else [])
        return ResponseTurn("draft", (FunctionCall("draft", "submit_dynamic_draft", {
            "content": caption, "sources": claims,
        }),), "", {})

    monkeypatch.setattr(browsing.sends, "enqueue", lambda *args: sends.append(args))
    if case.startswith("legacy_"):
        async def decide(messages, schema, *, max_tokens):
            assert quote in messages[1]["content"]
            if "decision" in (schema.get("properties") or {}):
                return {"decision": "draft", "reason": "想聊聊这件趣事", "source_ids": [source_id] if claims else [],
                        "angle": "分享龙宫灯笼趣事", "opening_approach": "", "next_evaluation_seconds": 1800}
            return {"action": "post", "reason": "想聊聊这件趣事", "content": caption,
                    "source_ids": [source_id] if claims else [], "next_evaluation_seconds": 1800}

        monkeypatch.setattr(dynamics.runtime, "operation_responses", None, raising=False)
        monkeypatch.setattr(dynamics.runtime, "responses_client", None, raising=False)
        monkeypatch.setattr(dynamics.runtime.operation_llm, "generate_json", decide)
    else:
        dynamics.runtime.operation_responses = SimpleNamespace(create=respond)
    await dynamics.set_policy({"enabled": True})
    decision = await dynamics.evaluate(manual=case == "manual")
    assert decision["post_id"], decision
    post = dynamics._post(decision["post_id"])
    assert post["content"] == caption
    if case in {"quote", "link", "unbound_at", "manual", "other_link", "legacy_quote"}:
        assert not sends and post["status"] == "pending_review" and "未绑定" in post["error"]
    else:
        assert sends == [("dynamics", post["id"])] and not post["error"]
        assert post["source_ids"] == ([source_id] if claims else [])


async def test_daily_thought_can_stand_alone_skip_or_revisit_without_repeating(service):
    service.account.display_account_id = lambda: "injected-test-account"
    await service.set_policy({"enabled": True, "auto_publish": False, "min_post_interval_seconds": 0})
    first = "潮水凉得像刚拆开的薄荷糖。"
    follow_up = "薄荷糖化了，才发现我想念的是拆开糖纸那一声。"
    replies = iter([
        _editorial_draft([], reason="薄荷糖潮水随想", angle="潮水凉得像薄荷糖"),
        ResponseTurn("first", (), first, {}),
        _editorial_draft([], reason="薄荷糖潮水随想", angle="潮水凉得像薄荷糖"),
        ResponseTurn("repeat", (), first[:-1] + "！", {}),
        _skip(),
        _editorial_draft([], reason="薄荷糖后续感受", angle="想念拆开糖纸那一声"),
        ResponseTurn("follow-up", (), follow_up, {}),
    ])

    async def respond(inputs, **_):
        assert first not in json.dumps(inputs, ensure_ascii=False)
        return next(replies)

    service.runtime.operation_responses = SimpleNamespace(create=respond)
    decisions = []
    for _ in range(4):
        service.store.set("dynamic_schedule", {"next_evaluation_at": 0, "backoff_until": None, "last_error": None})
        decisions.append(await service.evaluate())
    assert [item["action"] for item in decisions] == ["post", "wait", "wait", "post"]
    assert "相同正文" in decisions[1]["reason"]
    assert decisions[2]["continuation"]["state"] == "deferred"
    drafts = service.store.all("SELECT content,source_ids,status FROM dynamic_posts ORDER BY id")
    assert [(row["content"], json.loads(row["source_ids"]), row["status"]) for row in drafts] == [
        (first, [], "pending_review"), (follow_up, [], "pending_review"),
    ]
    assert not service.sent


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("manual", [False, True])
async def test_recent_activity_does_not_reintroduce_consumed_video_material(browsing, monkeypatch, native, manual):
    dynamics = browsing.dynamics
    account = "100"
    dynamics.account.display_account_id = lambda: account
    dynamics.account.credentials = {"sessdata": "test", "csrf": "test"}
    char = dynamics._character()
    dynamics.operations.configure({"enabled": True}, account_id=account, character=char)
    video, title = "BV00TEST1234", "深蓝洼地的灯笼鱼录像"
    source_id = f"video:{video}"
    now = time.time() - 60
    material = {"metadata": {"bvid": video, "title": title, "parts": [{"cid": "1", "page": 1}]},
                "parts": [{"cid": "1", "segments": [{"start": 2, "text": "水里的光斑一直晃到山洞深处"}]}]}
    dynamics.store.execute(
        "INSERT INTO browsing_video_progress(account_id,character_id,bvid,material,decisions,read_state,updated_at) "
        "VALUES(?,?,?,?,'[]','complete',?)", (account, char["id"], video, dump(material), now),
    )
    source, = [item for item in dynamics._sources() if item["id"] == source_id]
    dynamics.store.execute(
        "INSERT INTO dynamic_posts(character_id,character_version,model,content,status,receipt,created_at,"
        "published_at,updated_at,source_ids,sources,account_id) VALUES(?,?,'m','旧文','published',?,?,?,?,?,?,?)",
        (char["id"], char["version"], dump({"dynamic_id": "12345"}), now, now, now, dump([source_id]), dump([source]), account),
    )
    dynamics.store.execute(
        "INSERT INTO sessions(id,character_id,character_version,started_at,summary) VALUES(?,?,?,?,?)",
        ("public-live", char["id"], char["version"], now - 3600, "直播已完成"),
    )
    packet = []

    async def respond(inputs, **kwargs):
        packet.append(json.dumps(inputs, ensure_ascii=False))
        if manual:
            return ResponseTurn("skip", (FunctionCall("skip-call", "skip_reply", {"reason": "还没想好"}),), "", {})
        return _skip()

    async def decide(messages, schema, **kwargs):
        packet.append(json.dumps(messages, ensure_ascii=False))
        if "decision" in (schema.get("properties") or {}):
            return {"decision": "wait", "reason": "没想好", "source_ids": [], "angle": "",
                    "opening_approach": "", "next_evaluation_seconds": 1800}
        return {"action": "wait", "reason": "没想好", "content": "", "source_ids": [], "next_evaluation_seconds": 1800}

    if native:
        dynamics.runtime.operation_responses = SimpleNamespace(create=respond)
    else:
        monkeypatch.setattr(dynamics.runtime, "operation_responses", None, raising=False)
        monkeypatch.setattr(dynamics.runtime, "responses_client", None, raising=False)
        monkeypatch.setattr(dynamics.runtime.operation_llm, "generate_json", decide)
    await dynamics.set_policy({"enabled": True, "min_post_interval_seconds": 0})
    decision = await dynamics.evaluate(manual=manual, topic=title if manual else "")
    assert decision["action"] == "wait" and not decision["post_id"]
    assert len(packet) == 1 and (title in packet[0]) == manual
    assert "最近完整观看" not in packet[0]
    assert "最近直播" in packet[0]


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("attribution", [False, True])
async def test_model_draft_uses_source_content_and_keeps_credit_separate(browsing, monkeypatch, native, attribution):
    dynamics = browsing.dynamics
    account, video = "100", "BV00TEST1234"
    dynamics.account.display_account_id = lambda: account
    dynamics.account.credentials = {"sessdata": "test", "csrf": "test"}
    char = dynamics._character()
    dynamics.operations.configure({"enabled": True}, account_id=account, character=char)
    author = "海底煮饭实验员"
    quote = "鱼片切得厚一点，口感就会变得像虾滑"
    observe_thread(dynamics.store, {"account_id": account, "character_id": char["id"], "round_id": "read"}, video,
                   [{"comment_id": "42", "user_id": "20", "username": author, "text": quote}], via="test")
    source_id = f"comment:{video}:42:42"
    point = "原来口感还可以靠厚度来调，豆腐是不是也行？"
    caption = (f"{author}在评论里提到鱼片切厚些会有弹性。" if attribution else "") + point
    sends = []
    for remote, old_caption in (("101", "刚刷到一个水母视频，想起灯塔。"),
                                ("102", "刚刷到一个书评，想推荐这个故事。")):
        dynamics.store.execute(
            "INSERT INTO dynamic_posts(character_id,character_version,account_id,content,status,receipt,published_at,created_at) "
            "VALUES(?,?,?,?,'published',?,?,?)", (char["id"], char["version"], account, old_caption,
                                                dump({"dynamic_id": remote}), time.time() - 200, time.time() - 200),
        )

    async def respond(inputs, **options):
        packet = json.dumps(inputs, ensure_ascii=False)
        source_block, _, credit_block = packet.partition("出处署名资料")
        assert quote in source_block and author not in source_block
        assert author in credit_block and "可邀请参与话题的当事人" not in packet
        assert '\\"opening_reuse\\": {\\"sample\\": 2, \\"repeated\\": 1}' in packet
        assert "刚刷到一个" not in packet
        if any(tool["name"] == "decide_dynamic_editorial" for tool in options["tools"]):
            return _editorial_draft([source_id], reason="独立发现", angle="厚度能改变口感")
        return ResponseTurn("draft", (FunctionCall("draft", "submit_dynamic_draft", {
            "content": caption,
            "sources": [{"source_id": source_id, "source_excerpt": quote, "caption_excerpt": point}],
        }),), "", {})

    async def decide(messages, schema, **_):
        payload = json.loads(messages[1]["content"])
        assert quote in dump(payload["public_sources"]) and author not in dump(payload["public_sources"])
        assert payload["source_credits"] == [{"source_id": source_id, "role": "原素材作者", "name": author}]
        assert "invitation_options" not in payload
        assert payload["role_rhythm"]["opening_reuse"] == {"sample": 2, "repeated": 1}
        assert "刚刷到一个" not in messages[1]["content"]
        if "decision" in (schema.get("properties") or {}):
            return {"decision": "draft", "reason": "独立发现", "source_ids": [source_id],
                    "angle": "厚度能改变口感", "opening_approach": "", "next_evaluation_seconds": 1800}
        return {"action": "post", "reason": "独立发现", "content": caption, "source_ids": [source_id],
                "points": [{"text": point, "source_ids": [source_id]}], "next_evaluation_seconds": 1800}

    if native:
        dynamics.runtime.operation_responses = SimpleNamespace(create=respond)
    else:
        monkeypatch.setattr(dynamics.runtime, "operation_responses", None, raising=False)
        monkeypatch.setattr(dynamics.runtime, "responses_client", None, raising=False)
        monkeypatch.setattr(dynamics.runtime.operation_llm, "generate_json", decide)
    monkeypatch.setattr(browsing.sends, "enqueue", lambda *args: sends.append(args))
    await dynamics.set_policy({"enabled": True, "min_post_interval_seconds": 0, "max_posts_per_day": 0})
    decision = await dynamics.evaluate()
    post = dynamics._post(decision["post_id"])
    assert sends == [("dynamics", post["id"])] and not post["error"]
    assert post["content"] == caption and post["mentions"] == []
    assert post["sources"][0]["reference"]["author_name"] == author
    assert _publication_point(post) == (point, source_id, False)


def _watch(browsing, video, title, start):
    scope = (browsing.account, browsing.runtime.character["id"])
    browsing.store.execute(
        "INSERT INTO browsing_rounds(id,account_id,character_id,preview,status,config,created_at) "
        "VALUES(?,?,?,0,'completed','{}',?)", (video, *scope, start),
    )
    browsing.store.execute(
        "INSERT INTO browsing_video_progress(account_id,character_id,bvid,material,decisions,updated_at,read_state) "
        "VALUES(?,?,?,?,'[]',?,'viewed')",
        (*scope, video, dump({"metadata": {"bvid": video, "title": title, "owner": "实验员"}}), start + 30),
    )
    browsing.store.execute(
        "INSERT INTO browsing_tasks(id,round_id,bvid,status,payload,material_key,updated_at) "
        "VALUES(?,?,?,'selected',?,'preserved-material',?)",
        (video, video, video, dump({"task_kind": "new_video"}), start + 30),
    )


async def _closeout(browsing, start, video=None, title=None, *, mode="review"):
    schedule = await browsing.schedules.create({
        "kind": "duration", "duration_minutes": 30, "scope_discovery": False,
        "closeout": {"dynamic_mode": mode, "video_mode": "off"},
    }, now=start)
    if video:
        _watch(browsing, video, title, start)
    await browsing.schedules.tick(now=start + 1800)
    if worker := browsing.schedules.closeouts._worker:
        await worker
    return browsing.schedules.closeouts.list(schedule["id"])[0]


async def test_closeout_keeps_liked_comment_material_but_omits_empty_like_receipt(browsing, monkeypatch):
    browsing.bilibili_account.credentials = {"sessdata": "sess", "csrf": "csrf"}
    await browsing.configure({"discovery_enabled": False, "inbox_enabled": True, "top_level_enabled": True})
    browsing.store.set("dynamic_policy", {"enabled": True, "auto_publish": True,
                                           "min_post_interval_seconds": 0, "max_posts_per_day": 0})
    start, video = time.time() - 1800, "BV00TEST1234"
    schedule = await browsing.schedules.create({
        "kind": "duration", "duration_minutes": 30, "scope_discovery": False,
        "closeout": {"dynamic_mode": "automatic", "video_mode": "off"},
    }, now=start)
    account, char = browsing.account, browsing.runtime.character
    browsing.store.execute(
        "INSERT INTO browsing_rounds(id,account_id,character_id,preview,status,config,created_at) "
        "VALUES('likes',?,?,0,'completed','{}',?)", (account, char["id"], start),
    )
    quote, author = "鱼片切厚一点就像加过蛋白的虾滑", "做饭的实验员"
    target = {"bvid": video, "parent": "42", "recipient": "301",
              "source_discussion": {"source": {"comment_id": "42", "author_uid": "301", "author_name": author, "text": quote}}}
    for identity, kind, payload in (("fish-like", "comment_like", target),
                                     ("video-like", "video_like", {"bvid": "BV00TEST1235", "title": "只有标题的点赞"})):
        browsing.store.execute(
            "INSERT INTO browsing_intents(id,account_id,character_id,source_key,round_id,kind,status,receipt,target,created_at,updated_at) "
            "VALUES(?,?,?,?,'likes',?,'published',?,?,?,?)",
            (identity, account, char["id"], identity, kind, dump({"code": 0}), dump(payload), start + 30, start + 30),
        )
    older_video = "BV00TEST1236"
    older_source = {"id": f"video:{older_video}", "type": "watched_video", "fictional": False,
                    "video": {"bvid": older_video, "title": "已经分享过的旧主题"}}
    browsing.store.execute(
        "INSERT INTO dynamic_posts(character_id,character_version,account_id,content,status,receipt,created_at,"
        "published_at,updated_at,source_ids,sources) VALUES(?,?,?,'以前的动态','published',?,?,?,?,?,?)",
        (char["id"], char["version"], account, dump({"dynamic_id": "12345"}), start + 60, start + 60, start + 60,
         dump([older_source["id"]]), dump([older_source])),
    )
    source_id = f"confirmed_like:{video}:42"
    point = "用厚度改变弹性，好想试试豆腐片。"
    sent = []

    async def respond(inputs, **options):
        packet = json.dumps(inputs, ensure_ascii=False)
        assert source_id in packet and quote in packet and "只有标题的点赞" not in packet
        assert "已经分享过的旧主题" not in packet
        assert "排班到点只给你一次分享机会" not in packet
        if any(tool["name"] == "decide_dynamic_editorial" for tool in options["tools"]):
            return _editorial_draft([source_id], reason="厚度影响弹性", angle="试想拿豆腐片做对比")
        return ResponseTurn("draft", (FunctionCall("draft", "submit_dynamic_draft", {
            "content": point,
            "sources": [{"source_id": source_id, "source_excerpt": quote, "caption_excerpt": point}],
        }),), "", {})

    async def publish(_, text, *, before_send):
        before_send()
        sent.append(text)
        return {"dynamic_id": "100001"}

    monkeypatch.setattr(browsing.runtime, "operation_responses", SimpleNamespace(create=respond), raising=False)
    monkeypatch.setattr(publisher, "publish_text", publish)
    await browsing.schedules.tick(now=start + 1800)
    if worker := browsing.schedules.closeouts._worker:
        await worker
    run = browsing.schedules.closeouts.list(schedule["id"])[0]
    assert run["dynamic_id"], (run["dynamic_status"], run["last_error"])
    post = browsing.dynamics._post(run["dynamic_id"])
    assert sent == [point + "\n\n原评论：" + comment_href(video, "42")] and not post["error"]
    assert post["status"] == "published"
    assert post["content"] == point and post["mentions"] == []
    assert [source["id"] for source in post["sources"][0]["events"]] == [source_id]
    assert _publication_point(post) == (point, source_id, False)
    assert browsing.store.one("SELECT contribution,evidence FROM public_expression_claims") == {
        "contribution": point, "evidence": source_id,
    }
    with pytest.raises(ValueError, match="其他公开场合已表达过这个观点"):
        browsing.operations.reserve(account, char, "same-comment-point", "comments", admission_hook=lambda token: reserve_expression(
            browsing.store, token, account=account, character=char["id"], resource=video,
            text="看来厚度影响弹性，等会儿拿豆腐片试试。", contribution=point,
        ))
    assert source_id in recent_consumed_source_ids(browsing.store, account_id=account, character_id=char["id"])
    ordinary = {"id": f"comment:{video}:42:42", "type": "public_comment", "text": quote,
                "reference": {"resource": video, "comment_id": "42"}}
    fresh = ordinary | {"id": f"comment:{video}:43:43", "reference": {"resource": video, "comment_id": "43"}}
    consumed = recent_consumed_source_ids(browsing.store, account_id=account, character_id=char["id"])
    assert filter_auto_dynamic_sources([ordinary, fresh], consumed_ids=consumed) == [fresh]


async def test_closeout_keeps_event_provenance_and_can_skip_even_with_new_material(browsing, monkeypatch):
    browsing.bilibili_account.credentials = {"sessdata": "sess", "csrf": "csrf"}
    await browsing.configure({"discovery_enabled": False, "inbox_enabled": True, "top_level_enabled": True})
    browsing.store.set("dynamic_policy", {"enabled": True, "auto_publish": False, "min_post_interval_seconds": 0})
    prompts = []
    first = "《盐水实验》里那颗蛋终于浮起来了，我也跟着松了口气。"

    async def respond(inputs, **options):
        if any(tool["name"] == "decide_dynamic_editorial" for tool in options["tools"]):
            prompts.append(json.dumps(inputs, ensure_ascii=False))
            return _editorial_draft([f"watch:{video}"]) if len(prompts) == 1 else _skip()
        return ResponseTurn("first", (FunctionCall("draft", "submit_dynamic_draft", {
            "content": first,
            "sources": [{"source_id": f"watch:{video}", "source_excerpt": "盐水实验", "caption_excerpt": "盐水实验"}],
        }),), "", {})

    monkeypatch.setattr(browsing.runtime, "operation_responses", SimpleNamespace(create=respond), raising=False)
    start = time.time() - 10800
    video = "BV1d8pU6xEZX"
    run = await _closeout(browsing, start, video, "盐水实验")
    assert run["dynamic_id"], run
    post = browsing.dynamics._post(run["dynamic_id"])
    assert [event["id"] for event in post["sources"][0]["events"]] == [f"watch:{video}"]
    browsing.store.execute(
        "UPDATE dynamic_posts SET status='published',receipt=?,published_at=? WHERE id=?",
        (dump({"dynamic_id": "88123"}), start + 1900, post["id"]),
    )
    unchanged = await _closeout(browsing, start + 3600)
    assert unchanged["dynamic_status"] == "skipped" and len(prompts) == 1
    skipped = await _closeout(browsing, start + 7200, "BV1HVsm6KEWp", "糖水实验")
    assert skipped["dynamic_status"] == "skipped" and not skipped["dynamic_id"]
    assert len(prompts) == 2
    assert "近期已发布动态" in prompts[-1] and "相关分享记录" in prompts[-1]
    assert f"watch:{video}" in prompts[-1] and first not in prompts[-1]
    assert browsing.store.one("SELECT COUNT(*) AS n FROM dynamic_posts")["n"] == 1


@pytest.mark.parametrize("case", ["unbound", "selected", "none", "gesture", "association", "omitted_link"])
async def test_closeout_cites_selected_events_before_automatic_delivery(browsing, monkeypatch, case):
    browsing.bilibili_account.credentials = {"sessdata": "sess", "csrf": "csrf"}
    await browsing.configure({"discovery_enabled": False, "inbox_enabled": True, "top_level_enabled": True})
    browsing.store.set("dynamic_policy", {"enabled": True, "auto_publish": True})
    start = time.time() - 1800
    earlier, current = "BV1HVsm6KEWp", "BV1d8pU6xEZX"
    caption = "《盐水实验》提醒我先把盐溶完。"
    if case == "unbound":
        caption += "另外，《星空观测》也挺好看。"
    if case == "association":
        caption += "前几天看《星空观测》也是这心情。最难的是别急着伸手，得等它自己清楚起来。"
    if case == "gesture":
        caption += "我倒回去看了两遍，差点把尾巴伸进杯子里。"
    if case == "omitted_link":
        caption += "\n" + comment_href(current)
    sent = []

    async def respond(inputs, **options):
        packet = json.dumps(inputs, ensure_ascii=False)
        assert f"watch:{current}" in packet and f"watch:{earlier}" in packet
        assert "观看素材" in packet
        assert options["tool_choice"] == "required"
        if any(tool["name"] == "decide_dynamic_editorial" for tool in options["tools"]):
            selected = [f"watch:{current}"] if case in {"selected", "gesture", "association", "unbound", "omitted_link"} else []
            if case == "association":
                selected.append(f"watch:{earlier}")
            return _editorial_draft(selected)
        if case == "unbound":
            return ResponseTurn("raw", (), caption, {})
        sources = [{"source_id": f"watch:{current}", "source_excerpt": "盐水实验",
                    "caption_excerpt": "盐水实验"}] if case in {"selected", "gesture", "association"} else []
        if case == "association":
            sources.append({"source_id": f"watch:{earlier}", "source_excerpt": "星空观测", "caption_excerpt": "星空观测"})
        return ResponseTurn("draft", (FunctionCall("draft", "submit_dynamic_draft", {
            "content": caption, "sources": sources,
        }),), "", {})

    async def publish(post_id, **kwargs):
        sent.append(post_id)
        return browsing.dynamics._post(post_id)

    monkeypatch.setattr(browsing.runtime, "operation_responses", SimpleNamespace(create=respond), raising=False)
    monkeypatch.setattr(browsing.dynamics, "publish", publish)
    schedule = await browsing.schedules.create({
        "kind": "duration", "duration_minutes": 30, "scope_discovery": False,
        "closeout": {"dynamic_mode": "automatic", "video_mode": "off"},
    }, now=start)
    _watch(browsing, earlier, "星空观测", start - 3600)
    _watch(browsing, current, "盐水实验", start)
    await browsing.schedules.tick(now=start + 1800)
    if worker := browsing.schedules.closeouts._worker:
        await worker
    run = browsing.schedules.closeouts.list(schedule["id"])[0]
    if case == "none":
        assert run["dynamic_status"] == "skipped" and not run["dynamic_id"] and not sent
        return
    post = browsing.dynamics._post(run["dynamic_id"])
    assert post["content"] == caption
    if case in {"unbound", "omitted_link"}:
        diagnostic = "回执" if case == "unbound" else "未绑定"
        assert run["dynamic_status"] == "review" and diagnostic in post["error"]
        assert not post["attempted_at"] and not sent
    else:
        assert sent == [post["id"]] and not post["error"]
        expected = {f"watch:{current}": "盐水实验"}
        if case == "association":
            expected[f"watch:{earlier}"] = "星空观测"
        assert {event["id"] for event in post["sources"][0]["events"]} == set(expected)
        assert post["presentation"]["points"] == [
            {"source_ids": [key], "text": text} for key, text in expected.items()
        ]
        assert browsing.store.one("SELECT COUNT(*) AS n FROM browsing_video_progress")["n"] == 2


@pytest.mark.parametrize("action", ["mention", "image", "edit", "approve", "reject", "reopen", "cancel"])
async def test_quota_retry_does_not_reauthorize_a_closeout_taken_over_by_the_operator(browsing, monkeypatch, action):
    browsing.bilibili_account.credentials = {"sessdata": "sess", "csrf": "csrf"}
    await browsing.configure({"discovery_enabled": False, "inbox_enabled": True, "top_level_enabled": True})
    browsing.store.set("dynamic_policy", {"enabled": True, "auto_publish": True})
    dynamics = browsing.dynamics
    start = time.time() - 1800
    caption = "《盐水实验》里漂起来的蛋，把 @小林 也看愣了。"
    calls = []

    async def respond(inputs, **options):
        if any(tool["name"] == "decide_dynamic_editorial" for tool in options["tools"]):
            return _editorial_draft(["watch:BV1d8pU6xEZX"])
        return ResponseTurn("first", (FunctionCall("draft", "submit_dynamic_draft", {
            "content": caption,
            "sources": [{"source_id": "watch:BV1d8pU6xEZX", "source_excerpt": "盐水实验", "caption_excerpt": "盐水实验"}],
        }),), "", {})

    def quota(*args, **kwargs):
        if not calls:
            return
        raise SendLimitReached("稍后重试", start + 3600)

    publish = dynamics.publish

    async def track_publish(post_id, **kwargs):
        calls.append(post_id)
        return await publish(post_id, **kwargs)

    monkeypatch.setattr(browsing.runtime, "operation_responses", SimpleNamespace(create=respond), raising=False)
    monkeypatch.setattr(dynamics, "_quota", quota)
    monkeypatch.setattr(dynamics, "publish", track_publish)
    run = await _closeout(browsing, start, "BV1d8pU6xEZX", "盐水实验", mode="automatic")
    closeouts = browsing.schedules.closeouts
    schedule = closeouts._row(run["id"])["schedule_id"]
    post_id = run["dynamic_id"]
    assert run["dynamic_status"] == "pending" and calls == [post_id]
    if action == "mention":
        offset = caption.index("@小林")
        selection = {
            "mentions": [{"uid": "20", "name": "小林", "start": offset, "end": offset + 3}],
            "pending_mentions": [],
        }
        dynamics.review(post_id, "edit", mention_selection=selection)
    elif action == "image":
        dynamics.memes = SimpleNamespace(
            require_usage=lambda *_, **__: {
                "sha256": "a" * 64, "mime_type": "image/png", "bytes": 128, "usage_scope": "all_channels",
            },
            pin=lambda *_: None, release=lambda *_, **__: None,
        )
        dynamics.review(post_id, "edit", meme_id="test-image")
    elif action == "edit":
        dynamics.review(post_id, "edit", text="《盐水实验》里漂起来的蛋，居然晃了好一会儿。")
    elif action == "reopen":
        dynamics.review(post_id, "reject")
        dynamics.review(post_id, "edit", text=caption)
    elif action == "cancel":
        closeouts.cancel(schedule)
    else:
        dynamics.review(post_id, action)
    saved = dynamics._post(post_id)
    await browsing.schedules.tick(now=start + 3601)
    if worker := closeouts._worker:
        await worker
    result = closeouts.list(schedule)[0]
    assert calls == [post_id]
    assert result["dynamic_status"] == {"cancel": "cancelled", "reject": "rejected"}.get(action, "review")
    assert result["dynamic_id"] == post_id
    after = dynamics._post(post_id)
    assert (after["status"], after["review_key"]) == (saved["status"], saved["review_key"])
    assert not after["attempted_at"] and not after["receipt"]


def test_cooldown_tracks_every_selected_comment_not_just_displayed_links(service):
    char = service.store.character()
    scope = {"account_id": "scope", "character_id": char["id"]}
    video = "BV1d8pU6xEZX"
    events = [{"id": f"public_reply:{video}:{rpid}"} for rpid in (111, 222)]
    snapshot = {
        "id": "operations-closeout:run", "type": "operations_closeout",
        "events": [*events, {"id": f"watch:{video}"}], "references": events[:1],
    }
    now = time.time()
    service.store.execute(
        "INSERT INTO dynamic_posts(character_id,character_version,model,content,status,receipt,created_at,"
        "published_at,updated_at,source_ids,sources,account_id) VALUES(?,?,'m','旧文','published',?,?,?,?,?,?,?)",
        (char["id"], char["version"], dump({"dynamic_id": "999"}), now - 8 * 86400, now, now,
         dump([snapshot["id"]]), dump([snapshot]), scope["account_id"]),
    )
    consumed = recent_consumed_source_ids(service.store, **scope)
    assert not recent_consumed_source_ids(service.store, account_id="other", character_id=char["id"])
    replies = [
        {"id": f"reply:browsing:{i}", "type": "published_reply", "receipt_id": str(rpid),
         "reference": {"resource": video}}
        for i, rpid in enumerate((111, 222, 333))
    ]
    pool = [*replies, {"id": f"video:{video}"}, {"id": "dynamic:999"}]
    assert filter_auto_dynamic_sources(pool, consumed_ids=consumed) == [replies[2]]
    data = {"action": "post", "content": "想起了那颗浮起来的蛋。", "source_ids": [replies[1]["id"]]}
    assert guard_auto_dynamic(service.store, data, **scope, sources=pool)["action"] == "wait"
    follow_up = {**data, "source_ids": [replies[1]["id"], replies[2]["id"]]}
    assert guard_auto_dynamic(service.store, follow_up, **scope, sources=pool) == follow_up


async def test_native_dynamic_uses_authorized_public_state_and_delivered_habits_without_private_leaks(browsing):
    from tuber_studio.persona.interaction import Interaction

    dynamics = browsing.dynamics
    account = "100"
    dynamics.account.display_account_id = lambda: account
    dynamics.account.credentials = {"sessdata": "test", "csrf": "test"}
    char = dynamics._character()
    dynamics.operations.configure({"enabled": True}, account_id=account, character=char)
    now = time.time()

    with dynamics.store.db:
        dynamics.store.db.execute(
            "INSERT INTO always_on_goals(id,character_id,account_id,title,domain,status,created_at,updated_at) "
            "VALUES('priv-goal',?,?, '号主私有秘密企划', 'private', 'active', ?, ?)",
            (char["id"], account, now - 60, now - 60),
        )
        dynamics.store.db.execute(
            "INSERT INTO game_milestones(account_id,character_id,game_id,milestone_key,scope,summary,status,occurred_at,created_at,updated_at) "
            "VALUES(?,?, '星露谷', 'gm-pub', 'public', '春天种好了第一批防风草', 'confirmed', ?, ?, ?)",
            (account, char["id"], now - 120, now - 120, now - 120),
        )
        dynamics.store.db.execute(
            "INSERT INTO game_milestones(account_id,character_id,game_id,milestone_key,scope,summary,status,occurred_at,created_at,updated_at) "
            "VALUES(?,?, '星露谷', 'gm-priv', 'owner', '号主私密游戏进度', 'confirmed', ?, ?, ?)",
            (account, char["id"], now - 30, now - 30, now - 30),
        )
        dynamics.store.db.execute(
            "INSERT INTO sessions(id,character_id,character_version,started_at,summary) VALUES(?,?,?,?,?)",
            ("pub-live-1", char["id"], char["version"], now - 1800, "晚间公开直播"),
        )
        # Confirmed delivered public dynamics (prose must not leak; opening_reuse count should be passed).
        for remote, caption in (
            ("701", "刚刷到一个深海纪录片，镜头太稳了。"),
            ("702", "刚刷到一个手工木雕，细节惊艳。"),
        ):
            dynamics.store.db.execute(
                "INSERT INTO dynamic_posts(character_id,character_version,account_id,content,status,receipt,published_at,created_at) "
                "VALUES(?,?,?,?,'published',?,?,?)",
                (char["id"], char["version"], account, caption, dump({"dynamic_id": remote}), now - 300, now - 300),
            )
        # Unpublished draft must never leak into prompt or counts.
        dynamics.store.db.execute(
            "INSERT INTO dynamic_posts(character_id,character_version,account_id,content,status,created_at) "
            "VALUES(?,?,?,'绝密未发布草稿内容','pending_review',?)",
            (char["id"], char["version"], account, now - 30),
        )

    interaction = Interaction(dynamics.store)
    public_outcome = interaction.decide(
        channel="comments",
        account=account,
        character=char["id"],
        thread="t1",
        actor="viewer1",
        event="ev-pub-1",
        text="这刀工怎么样？",
        reply="就像尺子量过一样整齐。",
        resource="BV00TEST1234",
        defer=True,
    )
    interaction.confirm(public_outcome.id, public_body="就像尺子量过一样整齐。")
    private_outcome = interaction.decide(
        channel="dm",
        account=account,
        character=char["id"],
        thread="dm-owner",
        actor="owner",
        event="ev-priv-1",
        text="私密日程提醒",
        reply="就像昨天私聊说好的暗号一样？",
        defer=True,
    )
    interaction.confirm(private_outcome.id)  # Private DM never passes public_body.

    captured: list[list[dict]] = []

    async def respond(inputs, **_):
        captured.append(inputs)
        return _skip()

    dynamics.runtime.operation_responses = SimpleNamespace(create=respond)
    await dynamics.set_policy({"enabled": True, "min_post_interval_seconds": 0, "max_posts_per_day": 0})
    decision = await dynamics.evaluate(manual=False)
    assert decision["action"] == "wait"
    assert len(captured) == 1
    packet = json.dumps(captured[0], ensure_ascii=False)
    system_text = captured[0][0]["content"]

    # Structure checks: no duplicate catchphrase promotion, no stranger Q&A skill, no isomorphic exemplars.
    assert "常用词" not in system_text
    assert "关系阶段技能" not in system_text
    assert "初次见面" not in system_text
    assert "刚刷到个" not in system_text
    assert "关系(陌生)" not in packet

    # Authorized public state & delivered aggregate habits are present.
    assert "最近直播" in packet
    assert "星露谷" in packet
    assert '\\"opening_reuse\\": {\\"sample\\": 2, \\"repeated\\": 1}' in packet
    assert '\\"recent_style_counts\\":' in packet
    assert '\\"analogy\\": 1' in packet
    assert '\\"question_ending\\": 0' in packet

    # Privacy checks: zero owner goals, owner milestones, unpublished drafts, private DM prose, or old dynamic/reply prose.
    for secret in (
        "号主私有秘密企划",
        "号主私密游戏进度",
        "绝密未发布草稿内容",
        "私密日程提醒",
        "暗号",
        "深海纪录片",
        "手工木雕",
        "尺子量过",
    ):
        assert secret not in packet


def test_sanitized_comparison_input_builder_supports_aqua_and_custom_oc():
    from evaluations.operations.dynamic_prompt_inputs import build_comparison_packets, load_character_card

    aqua_packets = build_comparison_packets(load_character_card())
    assert set(aqua_packets) == {"video_and_comment", "standalone_thought", "targeted_audience", "legacy_structured"}

    broadcast_msgs = aqua_packets["video_and_comment"]["openai_messages"]
    assert "常用词" not in broadcast_msgs[0]["content"]
    assert "关系阶段技能" not in broadcast_msgs[0]["content"]
    assert "刚刷到个" not in broadcast_msgs[0]["content"]
    assert "关系(陌生)" not in broadcast_msgs[1]["content"]
    assert "最近直播" in broadcast_msgs[1]["content"]
    assert "opening_reuse" in broadcast_msgs[2]["content"]
    assert "recent_style_counts" in broadcast_msgs[2]["content"]
    assert len(aqua_packets["video_and_comment"]["responses_input"]) == len(broadcast_msgs)

    targeted_msgs = aqua_packets["targeted_audience"]["openai_messages"]
    assert "关系阶段技能：熟悉" in targeted_msgs[0]["content"]
    assert "关系(熟悉)" in targeted_msgs[1]["content"]

    custom_oc = {
        "id": "oc-lantern",
        "version": 1,
        "name": "灯灯",
        "self_description": "我是港口值夜班的灯塔守望员灯灯。",
        "speaking_style": "轻快随口，偶尔带一句「灯灯」，爱观察海风与船影。",
        "core": {"identity": "港口灯塔守望员", "stance": "守住真实观察，不瞎编海况。"},
        "style": {"instructions": "轻快随口", "catchphrases": ["灯灯", "亮灯啦"]},
        "rules": [],
        "lore": [],
    }
    oc_packets = build_comparison_packets(custom_oc)
    oc_sys = oc_packets["standalone_thought"]["openai_messages"][0]["content"]
    assert "灯灯" in oc_sys and "Aqua" not in oc_sys
    assert "常用词" not in oc_sys
    assert "可按语境偶用：亮灯啦" in oc_sys
    assert "关系阶段技能" not in oc_sys
