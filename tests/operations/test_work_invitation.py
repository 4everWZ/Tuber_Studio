"""A verified mention invites inspection of the original work, independent of identity."""

import json
import time

import pytest

from tests.support.fake_bilibili import BV
from tests.support.operations_helpers import browsing as browsing
from tuber_studio.core.errors import PlatformReadError
from tuber_studio.core.store import editable_character
from tuber_studio.operations.inbox.comment_events import attempt_event


async def replay_invitation(
    browsing,
    *,
    resource="video",
    author="300",
    nested=False,
    text="@小鱼",
    native=True,
    public_text="",
    images=None,
    generate=None,
    video=BV,
    oid="42",
):
    browsing.store.replace_character(
        editable_character(browsing.runtime.character)
        | {
            "bilibili_owner": {"uid": "300", "name": "搭档"},
        }
    )
    await browsing.configure(
        {
            "mentions_enabled": True,
            "mention_reply_enabled": True,
            "inbox_enabled": True,
            "reply_enabled": True,
            "reply_auto_publish": False,
        }
    )
    await browsing.preflight(for_automation=False)
    config = browsing.configured() | {"interaction_only": True}
    row, _ = browsing.repo.create_round(
        "100", browsing.runtime.character, config, 0, True, source_pipeline="inbox"
    )
    root = "501" if nested else "502"
    target = {
        "resource_type": resource,
        "oid": oid,
        "type": {"dynamic": 17, "article": 12, "video": 1}[resource],
        "root": root,
        "parent": "502",
    }
    if resource == "video":
        target["bvid"] = video
    if resource == "dynamic":
        target["dynamic_id"] = oid
    kind = "mention" if native else "reply"
    event = target | {
        "account_id": "100",
        "kind": kind,
        "sender_uid": author,
        "comment_id": "502",
        "source_text": text,
    }
    item = {
        "comment_id": "502",
        "thread_id": root,
        "platform_user_id": author,
        "display_name": "来客",
        "content": text,
        "mentions": [{"uid": "100", "name": text[1:]}] if native else [],
        "parent_comment_id": "501" if nested else "",
        "parent_verified": True,
    }
    items = (
        [
            {
                "comment_id": "501",
                "thread_id": root,
                "platform_user_id": "400",
                "display_name": "楼主",
                "content": "注意杯底的气泡",
            }
        ]
        if nested
        else []
    ) + [item]

    async def read(_event):
        return {
            "account_id": "100",
            "resource_type": resource,
            "target": target.copy(),
            "source": {"comment_id": "502", "author_uid": author, "text": text},
            "items": items,
            "public_text": public_text,
            "_work_images": images or [],
        }

    calls = []

    async def respond(messages, schema, **kwargs):
        calls.append(messages[-1]["content"])
        if generate:
            return await generate(messages, schema, **kwargs)
        return {"action": "skip", "reason": "no_interest", "explanation": "没有想补充的"}

    browsing.adapter.read_public_thread = read
    browsing.runtime.operation_llm.generate_json = respond
    browsing.store.execute(
        "INSERT INTO browsing_events VALUES('source','100',?,'502',?,'received',?,NULL,?)",
        (kind, time.time(), json.dumps(event), time.time()),
    )
    await attempt_event(
        browsing,
        browsing.store.one("SELECT * FROM browsing_events WHERE id='source'"), row, {"failures": 0, "lock_wait_seconds": 0}
    )
    assert not browsing.adapter.sent and not browsing.store.one("SELECT 1 FROM operation_send_items")
    return calls, browsing.store.one("SELECT status,error FROM browsing_events WHERE id='source'")


@pytest.mark.parametrize("author", ["300", "404"])
@pytest.mark.parametrize("nested", [False, True])
async def test_real_excerpt_before_decision_for_every_sender(browsing, author, nested):
    calls, event = await replay_invitation(browsing, author=author, nested=nested)
    assert event["status"] == "skipped" and len(calls) == 1
    assert "加盐之后，鸡蛋浮了起来。" in calls[0]
    assert ("注意杯底的气泡" in calls[0]) == nested
    assert not browsing.intents()


@pytest.mark.parametrize("resource", ["article", "dynamic"])
async def test_post_body_and_floor_together(browsing, resource):
    calls, event = await replay_invitation(
        browsing, resource=resource, nested=True, public_text="只在原作品里出现"
    )
    assert event["status"] == "skipped" and len(calls) == 1
    assert "只在原作品里出现" in calls[0] and "注意杯底的气泡" in calls[0]


async def test_unavailable_video_is_not_polite_closure(browsing):
    browsing.adapter.no_subtitles = True
    calls, event = await replay_invitation(browsing)
    assert not calls and "未读到原作" in event["error"]
    assert not browsing.intents()


async def test_typed_name_does_not_start_video_reader(browsing):
    await replay_invitation(browsing, native=False)
    assert not any(c[0] in {"metadata", "subtitles"} for c in browsing.adapter.calls)


async def test_restricted_work_retries_without_generation(browsing):
    async def restricted(video):
        assert video == BV
        raise PlatformReadError.restricted(412)

    browsing.adapter.video_metadata = restricted
    calls, event = await replay_invitation(browsing)
    assert not calls and not browsing.intents()
    assert event["status"] == "received" and json.loads(event["error"])["next_at"] > time.time()


async def test_picture_only_dynamic_keeps_floor_and_hides_fetch_url(browsing):
    from tests.operations.test_comment_materials import IMAGE, gif_bytes

    class Visual:
        def capabilities(self):
            return {"images": True, "max_frames": 2, "max_pixels": 64, "max_bytes": 6000, "version": "v1"}

        async def analyze_comment_images(self, task, frames, *, deadline):
            return ["红色图形", "蓝色图形"]

        async def close(self):
            pass

    async def read_image(url):
        assert url == IMAGE
        return gif_bytes()

    browsing.replace_visual_provider(Visual())
    browsing.adapter.read_comment_image = read_image
    calls, _ = await replay_invitation(
        browsing, resource="dynamic", nested=True, images=[{"kind": "image", "url": IMAGE}],
    )
    assert len(calls) == 1 and "红色图形" in calls[0] and "注意杯底的气泡" in calls[0]
    assert IMAGE not in calls[0]


@pytest.mark.parametrize("resource", ["video", "dynamic", "article"])
async def test_invitation_can_also_yield_a_reply_under_the_original(browsing, resource):
    async def generate(messages, schema, **kwargs):
        return {
            "action": "reply_public",
            "reason": "specific_detail",
            "text": "盐溶解后水的密度变大，同样排开一杯水，浮力就更大。",
            "explanation": "解释浮起的原因",
            "interaction": {"novelty": True, "evidence": "鸡蛋浮了起来", "contribution": "盐水的密度提高了"},
        }

    calls, event = await replay_invitation(
        browsing, resource=resource, nested=True, public_text="加盐之后，鸡蛋浮了起来。" if resource != "video" else "",
        generate=generate, author="404",
    )
    assert calls and event["status"] == "drafted", event
    intent, = browsing.intents()
    assert intent["kind"] == "reply_public"
    assert intent["target"]["parent"] == "502" and intent["target"]["root"] == "501"
    assert intent["target"]["resource_type"] == resource
    if resource != "video":
        from tuber_studio.operations.discovery.publication.verification import verify_reply_source

        await verify_reply_source(browsing.publication, intent["target"], "100")
        original = browsing.adapter.read_public_thread

        async def changed(event):
            return await original(event) | {"public_text": "作品被编辑过"}

        browsing.adapter.read_public_thread = changed
        with pytest.raises(PlatformReadError, match="原作正文或配图已变化"):
            await verify_reply_source(browsing.publication, intent["target"], "100")
