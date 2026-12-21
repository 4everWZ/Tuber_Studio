"""Public owner notification follows the ordinary video-comment intent and receipt."""

import pytest

from tests.support.fake_bilibili import BV
from tests.support.fake_comment_assignment import Channel, bind_studio
from tests.support.fake_providers import ControlledModel
from tuber_studio.app import create_app
from tuber_studio.core.errors import UnknownPublication
from tuber_studio.infra.inference.responses_provider import FunctionCall, ResponseTurn
from tuber_studio.operations.channels.comments.owner_share import owner_share_candidate
from tuber_studio.operations.kernel.models import ResponseDecision


@pytest.fixture
async def studio(settings, monkeypatch):
    platform = Channel()
    state = create_app(settings, adapter=platform).state
    await state.runtime.open()
    bind_studio(state, platform, monkeypatch)
    state.runtime.operation_llm = ControlledModel()
    browsing = state.browsing
    await browsing.configure({"top_level_enabled": True, "top_level_auto_publish": True,
                              "autonomous_window": {"enabled": False}, "max_replies_per_video": 0})
    await browsing.preflight(for_automation=False)
    try:
        yield browsing, platform
    finally:
        await browsing.close()
        await state.runtime.close()
        await platform.close()
        state.store.close()


async def _draft(browsing, monkeypatch, *, enabled=True, mention=True, alias=False, native=True):
    await browsing.configure({"public_owner_mentions_enabled": enabled})
    row, _ = browsing.repo.create_round(browsing.account, browsing.runtime.character,
                                         browsing.policy(), browsing.operations.policy()["epoch"], True)
    quote = "盐水里鸡蛋浮起来了"
    material = {"metadata": await browsing.adapter.video_metadata(BV), "coverage": "all_available_cc",
                "parts": [{"cid": "11", "segments": [{"id": "0", "start": 0, "end": 10,
                                                       "text": quote}], "coverage": {"complete": True}}]}
    key, _ = await browsing.evidence._store(material)
    name, uid = ("分身", "21") if alias else ("号主", "20")
    text = "盐水这个浮力实验好直观！" + (f" @{name}" if mention else "")
    requests = [{"label": f"@{name}", "account": uid}] if mention else []
    topic = {"relation": "independent", "reason": "具体浮力细节", "evidence_id": "0", "quote": quote}
    packet = []

    if native:
        async def respond(input, **kwargs):
            packet.extend(input)
            return ResponseTurn("reply", (FunctionCall("call", "submit_video_comment", {
                "content": text, "topic": topic, "mentions": requests,
            }),), "", {})
        monkeypatch.setattr(browsing.runtime.operation_llm, "create", respond)
    else:
        async def respond(messages, schema, *, max_tokens):
            packet.extend(messages)
            return {"action": "reply_public", "reason": "specific_detail", "text": text,
                    "evidence_ids": ["0"], "topic": topic, "mentions": requests}
        monkeypatch.setattr(browsing.runtime.operation_llm, "generate_json", respond)
    decision = await browsing.decisions._response(row, material, {}, {"0"}, "top_level", {"lock_wait_seconds": 0})
    # Simulate the saved main-decision checkpoint independently of the in-memory response object.
    browsing.repo.save_content_progress(row, material, [])
    browsing.repo.save_main_decision(row, BV, decision)
    saved = browsing.repo.content_progress(row, BV)["main_decision"]
    restored_selection = saved.pop("_mention_selection", {})
    restored = ResponseDecision.model_validate(saved)
    restored._mention_selection = restored_selection
    result = browsing.publication._intent(row, "top_level", {"type": 1, "oid": "42", "bvid": BV,
                                                               "root": "0", "parent": "0"},
                                          restored, [key], restored.evidence_ids)
    return row, result, packet


@pytest.mark.parametrize("native", [True, False])
async def test_public_owner_share_binds_real_uid_and_verifies_receipt(studio, monkeypatch, native):
    browsing, platform = studio
    calls = []
    original = platform.public_profile

    async def profile(uid):
        calls.append(uid)
        return await original(uid)

    monkeypatch.setattr(platform, "public_profile", profile)
    row, intent, packet = await _draft(browsing, monkeypatch, native=native)
    assert "具体趣味值得让号主看到" in str(packet)
    assert intent["target"]["owner_share"] == {"uid": "20", "name": "号主"}
    assert intent["target"]["mentions"][0]["uid"] == "20" and calls == ["20"]
    assert not owner_share_candidate(browsing, row, browsing.runtime.character, BV)
    browsing.review(intent["id"], "approve")
    result = await browsing.publish(intent["id"])
    assert result["status"] == "published" and len(platform.sent) == 1
    assert platform.sent[0][0]["mentions"][0]["uid"] == "20"
    assert calls == ["20", "20"] and platform.reads == 1
    assert not owner_share_candidate(browsing, row, browsing.runtime.character, BV)


@pytest.mark.parametrize("enabled,mention,alias", [(False, True, False), (True, False, False), (True, True, True)])
async def test_public_owner_share_is_optional_and_owner_alias_cannot_bypass(studio, monkeypatch, enabled, mention, alias):
    browsing, platform = studio
    row, intent, packet = await _draft(browsing, monkeypatch, enabled=enabled, mention=mention, alias=alias)
    assert not intent["target"].get("owner_share")
    assert not intent["target"].get("mentions")
    assert bool(intent["target"].get("pending_mentions")) == mention
    assert not platform.sent
    assert ("具体趣味值得让号主看到" in str(packet)) == enabled


async def test_revocation_during_public_owner_share_submission_keeps_draft(studio, monkeypatch):
    browsing, platform = studio
    _, intent, _ = await _draft(browsing, monkeypatch)
    browsing.review(intent["id"], "approve")

    async def revoke():
        await browsing.configure({"public_owner_mentions_enabled": False})

    platform.before_submit = revoke
    with pytest.raises(ValueError, match="公开提及号主"):
        await browsing.publish(intent["id"])
    assert not platform.sent and not platform.reads
    assert browsing.store.one("SELECT status FROM browsing_intents WHERE id=?", (intent["id"],))["status"] == "approved"


async def test_unconfirmed_public_owner_mention_is_never_resent(studio, monkeypatch):
    browsing, platform = studio
    _, intent, _ = await _draft(browsing, monkeypatch)
    browsing.review(intent["id"], "approve")
    platform.confirmed = False
    with pytest.raises(UnknownPublication):
        await browsing.publish(intent["id"])
    assert browsing.store.one("SELECT status FROM browsing_intents WHERE id=?", (intent["id"],))["status"] == "publish_uncertain"
    assert len(platform.sent) == 1
    with pytest.raises((ValueError, UnknownPublication)):
        await browsing.publish(intent["id"])
    assert len(platform.sent) == 1
