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
from tuber_studio.operations.channels.dynamics.dedup import (
    filter_auto_dynamic_sources,
    guard_auto_dynamic,
    recent_consumed_source_ids,
)
from tuber_studio.operations.channels.dynamics.turns import _format_dynamic_sources, _verify_draft_sources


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


@pytest.mark.parametrize("caption,review", [
    ("我倒回去看了两遍，终于对上了。", True),
    ("我又听了 3 次。", True),
    ("“我看了两遍”是作者的原话。", False),
    ("鼓手敲了三次，我想再看两遍。", False),
    ("我觉得他看了两遍。", False),
])
def test_watch_material_does_not_establish_personal_playback_counts(service, caption, review):
    item = {"id": "one", "type": "watched_video"}
    data = {"action": "post", "content": caption, "source_ids": ["one"]}
    def check(material):
        return guard_auto_dynamic(service.store, data, account_id="acct", character_id="role", sources=[material])
    assert bool(check(item).get("source_review")) == review
    assert not check(item | {"type": "fictional_life_event", "fictional": True}).get("source_review")
    assert not check(item | {"id": "other"}).get("source_review")


@pytest.mark.parametrize("linked", [True, False])
def test_automatic_roundup_needs_a_shared_point_between_unrelated_resources(service, linked):
    sources = [
        {"type": "public_comment", "id": str(n), "reference": {"resource": "second" if n == 2 else "first"}}
        for n in range(3)
    ]
    points = [{"source_ids": [str(n)], "text": text} for n, text in enumerate(("鼓声", "隧道", "礼堂"))]
    data = {"action": "post", "content": "鼓声真脆。隧道比礼堂的回声慢。" if linked else "鼓声真脆。隧道好长。礼堂开门了。",
            "source_ids": ["0", "1", "2"], "points": points}
    def check():
        return guard_auto_dynamic(service.store, data, account_id="a", character_id="c", sources=sources)
    assert bool(check().get("source_review")) == (not linked)
    sources[2]["reference"]["resource"] = "first"
    assert not check().get("source_review")


def _skip():
    return ResponseTurn("skip", (FunctionCall("skip-call", "skip_reply", {"reason": "还没想好"}),), "", {})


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


async def test_daily_thought_can_stand_alone_skip_or_revisit_without_repeating(service):
    service.account.display_account_id = lambda: "injected-test-account"
    await service.set_policy({"enabled": True, "auto_publish": False, "min_post_interval_seconds": 0})
    first = "潮水凉得像刚拆开的薄荷糖。"
    follow_up = "薄荷糖化了，才发现我想念的是拆开糖纸那一声。"
    replies = iter([
        ResponseTurn("first", (), first, {}),
        ResponseTurn("repeat", (), first[:-1] + "！", {}),
        _skip(),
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


async def test_closeout_keeps_event_provenance_and_can_skip_even_with_new_material(browsing, monkeypatch):
    browsing.bilibili_account.credentials = {"sessdata": "sess", "csrf": "csrf"}
    await browsing.configure({"discovery_enabled": False, "inbox_enabled": True, "top_level_enabled": True})
    browsing.store.set("dynamic_policy", {"enabled": True, "auto_publish": False})
    prompts = []
    first = "《盐水实验》里那颗蛋终于浮起来了，我也跟着松了口气。"

    async def respond(inputs, **_):
        prompts.append(json.dumps(inputs, ensure_ascii=False))
        return ResponseTurn("first", (FunctionCall("draft", "submit_dynamic_draft", {
            "content": first,
            "sources": [{"source_id": f"watch:{video}", "source_excerpt": "盐水实验", "caption_excerpt": "盐水实验"}],
        }),), "", {}) if len(prompts) == 1 else _skip()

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


@pytest.mark.parametrize("case", ["unbound", "selected", "none", "count", "roundup"])
async def test_closeout_cites_selected_events_before_automatic_delivery(browsing, monkeypatch, case):
    browsing.bilibili_account.credentials = {"sessdata": "sess", "csrf": "csrf"}
    await browsing.configure({"discovery_enabled": False, "inbox_enabled": True, "top_level_enabled": True})
    browsing.store.set("dynamic_policy", {"enabled": True, "auto_publish": True})
    start = time.time() - 1800
    earlier, current = "BV1HVsm6KEWp", "BV1d8pU6xEZX"
    caption = "《盐水实验》提醒我先把盐溶完。"
    if case in {"unbound", "roundup"}:
        caption += "另外，《星空观测》也挺好看。"
    if case == "count":
        caption += "我盯着看了两遍才反应过来。"
    sent = []

    async def respond(inputs, **options):
        packet = json.dumps(inputs, ensure_ascii=False)
        assert f"watch:{current}" in packet and f"watch:{earlier}" in packet
        assert "观看素材" in packet
        assert options["tool_choice"] == "required"
        if case == "unbound":
            return ResponseTurn("raw", (), caption, {})
        sources = [{"source_id": f"watch:{current}", "source_excerpt": "盐水实验",
                    "caption_excerpt": "盐水实验"}] if case in {"selected", "count", "roundup"} else []
        if case == "roundup":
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
    if case in {"unbound", "count", "roundup"}:
        assert run["dynamic_status"] == "review"
        assert {"unbound": "回执", "count": "次数", "roundup": "共同观点"}[case] in post["error"]
        assert not post["attempted_at"] and not sent
    else:
        assert sent == [post["id"]] and not post["error"]
        assert [event["id"] for event in post["sources"][0]["events"]] == [f"watch:{current}"]
        assert post["presentation"]["points"] == [{"source_ids": [f"watch:{current}"], "text": "盐水实验"}]


@pytest.mark.parametrize("action", ["mention", "image", "edit", "approve", "reject", "reopen", "cancel"])
async def test_quota_retry_does_not_reauthorize_a_closeout_taken_over_by_the_operator(browsing, monkeypatch, action):
    browsing.bilibili_account.credentials = {"sessdata": "sess", "csrf": "csrf"}
    await browsing.configure({"discovery_enabled": False, "inbox_enabled": True, "top_level_enabled": True})
    browsing.store.set("dynamic_policy", {"enabled": True, "auto_publish": True})
    dynamics = browsing.dynamics
    start = time.time() - 1800
    caption = "《盐水实验》里漂起来的蛋，把 @小林 也看愣了。"
    calls = []

    async def respond(inputs, **_):
        return ResponseTurn("first", (FunctionCall("draft", "submit_dynamic_draft", {
            "content": caption,
            "sources": [{"source_id": "watch:BV1d8pU6xEZX", "source_excerpt": "盐水实验", "caption_excerpt": "盐水实验"}],
        }),), "", {})

    def quota(*args, **kwargs):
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
