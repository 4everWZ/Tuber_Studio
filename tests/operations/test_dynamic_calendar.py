"""The calendar offers a source even with fictional life off. It never commands a publication."""
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from tests.support.builders import browsing as browsing
from tuber_studio.infra.inference.responses_provider import FunctionCall, ResponseTurn
from tuber_studio.operations.channels.dynamics import attachments, observation_sources
from tuber_studio.persona.control_specs import PERSONA_FICTIONAL_LIFE_ENABLED_KEY
from tuber_studio.persona.memory.recall import RecallQuery, search_public


@pytest.mark.parametrize("case", ["skip", "disable", "tomorrow", "unbound"])
async def test_calendar_is_optional_and_revalidated_before_posting(browsing, monkeypatch, case):
    service = browsing.dynamics
    service.account.display_account_id = lambda: "100"
    service.account.credentials = {"sessdata": "test", "csrf": "test"}
    service.operations.configure({"enabled": True}, account_id="100", character=service._character())
    service.store.set(PERSONA_FICTIONAL_LIFE_ENABLED_KEY, False)
    clock = datetime(2026, 12, 24, 17, tzinfo=UTC)
    monkeypatch.setattr(observation_sources, "datetime", SimpleNamespace(now=lambda tz: clock))
    sends = []
    monkeypatch.setattr(browsing.sends, "enqueue", lambda *args: sends.append(args))
    event, = [s for s in search_public(service, RecallQuery())["items"] if s["type"] == "calendar_opportunity"]
    assert event["calendar"]["date"] == "2026-12-25" and event["calendar"]["source"].startswith("https://")
    assert not event["fictional"] and "圣诞节" in event["text"]
    caption = "圣诞帽往左一歪，我的耳朵总算自由了。"

    async def respond(inputs, **options):
        prompt = json.dumps(inputs, ensure_ascii=False)
        assert event["id"] in prompt and "圣诞节" in prompt
        assert options["tool_choice"] == "required"
        if case == "unbound":
            return ResponseTurn("raw", (), caption, {})
        if case == "skip":
            action = FunctionCall("pass", "skip_reply", {"reason": "defer", "explanation": "先睡会儿"})
        else:
            action = FunctionCall("draft", "submit_dynamic_draft", {
                "content": caption, "sources": [{"source_id": event["id"],
                                                 "source_excerpt": "圣诞节", "caption_excerpt": "圣诞帽"}],
            })
        return ResponseTurn("fixture", (action,), "", {})

    service.runtime.operation_responses = SimpleNamespace(create=respond)
    decision = await service.evaluate(manual=True)
    assert not sends
    if case == "skip":
        assert decision["action"] == "wait" and not decision["post_id"]
        return
    assert decision["post_id"], decision.get("error")
    post = service._post(decision["post_id"])
    if case == "unbound":
        assert post["status"] == "pending_review" and "回执" in post["error"]
        return
    assert service._valid_sources(post) and post["status"] == "pending_review"
    assert service._outgoing_text(post, caption) == caption
    visual = []
    monkeypatch.setattr(attachments, "queue_image", lambda runtime, channel, post, context, *a, **kw: visual.extend(context))
    service._queue_image(post, None)
    assert visual == [{key: event[key] for key in ("id", "type", "text", "fictional", "observed_at")}]
    if case == "disable":
        service.runtime.plugins.get_registry("observation").set_enabled("business_calendar", False)
    else:
        clock = datetime(2026, 12, 25, 17, tzinfo=UTC)
    assert not service._valid_sources(post)
    with pytest.raises(ValueError, match="来源"):
        service.review(post["id"], "approve")
    assert not sends


def test_life_precedes_illustration_and_only_selected_material_reaches_artist(monkeypatch):
    from tuber_studio.operations.channels.dynamics.inspiration import current_context

    event = {"id": "day", "type": "calendar_opportunity", "text": "夏至", "fictional": False}
    story = {"id": "story", "type": "fictional_life_event", "text": "天还没黑就散步", "fictional": True}
    videos = [{"id": str(n), "type": "watched_video"} for n in range(12)]
    assert current_context([*videos, event, story]) == [event, story]
    requests = []
    monkeypatch.setattr(attachments, "queue_image", lambda _, channel, post, context, text, **kw:
                        requests.append((context, text)))
    for activity in ("走到桥边天还亮着。", "楼下的花终于开了。"):
        post = {"content": activity, "sources": [dict(story, private="hidden")],
                "context_sources": [event], "operator_topic": "internal", "meme_id": "same-image"}
        attachments.DynamicsAttachmentsMixin._queue_image(SimpleNamespace(runtime=None), post, None)
    assert requests == [([story], "走到桥边天还亮着。"), ([story], "楼下的花终于开了。")]
