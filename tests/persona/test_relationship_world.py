"""Check real inbound boundaries, owner growth, reversible linkage and room-local mood."""

import json
from types import SimpleNamespace

from tuber_studio.core.models import Event
from tuber_studio.persona.context.branch_helpers import sanitize_relationship
from tuber_studio.persona.memory import relationships
from tuber_studio.persona.memory.relationships import Relationships
from tuber_studio.persona.runtime.bootstrap import schedule_runtime_post_turn
from tuber_studio.persona.runtime.models import CandidateBelief, ObserverResult, SemanticEvent
from tuber_studio.persona.runtime.rules_loader import load_fsm_rules


def test_distinct_sessions_grow_without_replaying_a_receipt_or_exposing_axes(store, monkeypatch):
    rel = Relationships(store)
    actor = store.character()["id"], "mock", "42"
    now = 1_000_000.0
    monkeypatch.setattr(relationships.time, "time", lambda: now)
    scope = {"account_id": "a"}
    rel.observe(*actor, "same", "comment:secret-id", "谢谢！", **scope)
    now += 1000
    rel.observe(*actor, "same", "comment:new", "好喜欢！", **scope)
    assert rel.world_view(*actor, **scope)["verified_sessions"] == 1
    for index in range(10):
        now += 1900
        rel.observe(*actor, "same", f"receipt:{index}", f"谢谢第{index}次讲解", **scope)
    view = rel.world_view(*actor, **scope)
    assert view["tier"] == "ACQUAINTANCE" and view["verified_sessions"] == 11
    assert view["axes"]["trust"] > 0 and view["axes"]["familiarity"] > 0
    assert view["sources"][0]["channel"] == "comment_reply"
    assert "secret-id" not in str(view) and "谢谢" not in str(view)
    now += 3600
    rel = Relationships(store)
    rel.observe(*actor, "same", "comment:secret-id", "谢谢！", **scope)
    assert rel.world_view(*actor, **scope) == view
    assert rel.world_view(*actor, account_id="b")["verified_sessions"] == 0
    assert rel.world_view(*actor[:2], "other", **scope)["tier"] == "STRANGER"
    prompt = rel.prompt_directive_view(*actor, **scope)
    for output in (prompt, sanitize_relationship(view)):
        assert output["cues"] == view["cues"]
        assert not {"verified_sessions", "axes", "trust", "friction", "sources", "affinity"} & set(output)


def test_owner_corrections_and_agreements_need_source_evidence_and_survive_restarts(store, monkeypatch):
    rel = Relationships(store)
    now = 1_000_000.0
    monkeypatch.setattr(relationships.time, "time", lambda: now)
    actor = store.character()["id"], "studio", "owner"
    scope = {"account_id": "a", "owner": True}
    assert rel.world_view(*actor, **scope)["tier"] == "FAMILIAR"
    accepted = []

    def observe(source, kind, quote, text):
        rel.apply_semantic_events(
            *actor, "owner", [
                SemanticEvent(event_type=kind, confidence=0.99, evidence=quote, source_id="forged", channel="live"),
            ], account_id="a", channel="owner_chat", source_id=source, user_text=text, on_accepted=accepted.append,
        )

    observe("s0", "AGREEMENT_KEPT", "已经兑现", "明天再说")
    assert not accepted and not rel.world_view(*actor, **scope)["sources"]
    observe("s1", "CORRECTION_RECEIVED", "记错了", "你记错了，时间是周末。")
    assert "纠正" in str(rel.world_view(*actor, **scope)["cues"])
    observe("s2", "AGREEMENT_MADE", "约好了", "那就约好了！")
    pending = rel.world_view(*actor, **scope)
    assert pending["axes"]["trust"] == 0 and pending["axes"]["familiarity"] > 0
    assert "约定" in str(pending["cues"])
    observe("s3", "AGREEMENT_KEPT", "你兑现了承诺", "你兑现了承诺，做得好。")
    assert accepted[-1].source_id == "s3" and accepted[-1].channel == "owner_chat"
    complete = rel.world_view(*actor, **scope)
    assert complete["axes"]["trust"] > 0 and "兑现" in str(complete["cues"])
    assert "约定" not in str(rel.world_view(*actor, account_id="a")["cues"])
    rel = Relationships(store)
    now += 2400
    observe("s3", "AGREEMENT_KEPT", "你兑现了承诺", "你兑现了承诺，做得好。")
    assert len(accepted) == 3 and rel.world_view(*actor, **scope) == complete
    for i in range(2):
        now += 300
        observe(f"negative:{i}", "HOSTILE_ATTACK", "去死", "去死")
    wary = rel.world_view(*actor, **scope)
    assert wary["owner"] and wary["tier"] == "WARY" and wary["axes"]["friction"] > 0


def test_linking_shares_relationship_without_claims_and_reverses_on_forget(store):
    character = store.character()
    char = character["id"]
    rel = Relationships(store)
    rel.bind_channels(SimpleNamespace(private_actors=lambda card: (("a", "17"), ("b", "29"))))
    kwargs = {"character": character, "private_owner": "desk", "account_id": "verified"}
    actor = char, "a", "17"
    alt = char, "b", "29"
    rel.apply_semantic_events(
        *actor, "shared name", [SemanticEvent(event_type="HOSTILE_ATTACK", confidence=1)],
        source_id="dm:71", channel="direct_message", account_id="verified", candidate_beliefs=[
            CandidateBelief(claim="我住在码头旁边", confidence=1, explicit_user_stated=True),
        ],
    )
    assert rel.world_view(*alt, **kwargs)["axes"]["friction"] > 0
    assert rel.world_view(char, "b", "17", **kwargs)["axes"]["friction"] == 0
    assert rel.world_view(*alt, **(kwargs | {"private_owner": None}))["axes"]["friction"] == 0
    assert rel.world_view(*alt, **(kwargs | {"account_id": "other"}))["axes"]["friction"] == 0
    assert "码头" in str(rel.prompt_directive_view(*actor, **kwargs, channel="direct_message"))
    assert "码头" not in str(rel.prompt_directive_view(*alt, **kwargs, channel="direct_message"))
    assert "码头" not in str(rel.view(*actor, account_id="verified"))
    assert "码头" not in str(rel.world_view(*actor, **kwargs))
    rel.apply_audience_opt_out("verified", *actor, enabled=False, source_id="forget")
    assert not rel.world_view(*actor, **kwargs)["enabled"]
    assert rel.world_view(*alt, **kwargs)["axes"]["friction"] == 0
    rel.apply_audience_opt_out("verified", *actor, enabled=True, source_id="again")
    assert rel.world_view(*alt, **kwargs)["axes"]["friction"] == 0


def test_no_draft_input_or_stale_observation_and_duplicate_belief_is_not_independent(runtime, monkeypatch):
    runtime.store.set("browsing_policy", {"autonomous_window": {"enabled": False}})
    runtime.operations.configure({"enabled": True}, account_id="100", character=runtime.character)
    queue = []
    monkeypatch.setattr(runtime.persona_runtime.observer, "schedule_post_turn", lambda **kw: queue.append(kw))
    actor = runtime.character["id"], "mock", "17"
    params = {
        "character_id": actor[0], "platform": "mock", "uid": "17", "account_id": "a",
        "user_text": "你今天搭了个新棚子？", "assistant_text": "没有送达的草稿", "channel": "direct_message",
    }
    result = ObserverResult(
        events=[SemanticEvent(event_type="WARM_ACKNOWLEDGEMENT", confidence=1)],
        candidate_beliefs=[CandidateBelief(claim="在海边")],
    )
    schedule_runtime_post_turn(runtime, **params, source_id="dm:stale")
    assert queue[-1]["assistant_text"] == ""
    rel = runtime.relationships
    rel.apply_audience_opt_out("a", *actor, enabled=False, source_id="forget")
    rel.apply_audience_opt_out("a", *actor, enabled=True, source_id="restore")
    queue[-1]["on_result"](result)
    assert not rel.state_for(*actor, account_id="a").beliefs
    assert runtime.persona_runtime.affect.get_snapshot(f"a:{actor[0]}:mock:17").valence == 0
    for source in ("dm:1", "dm:1"):
        schedule_runtime_post_turn(runtime, **params, source_id=source)
        queue[-1]["on_result"](result)
    belief, = rel.state_for(*actor, account_id="a").beliefs
    assert belief.status == "candidate" and belief.evidence_count == 1
    schedule_runtime_post_turn(runtime, **params, source_id="dm:2")
    queue[-1]["on_result"](result)
    assert rel.state_for(*actor, account_id="a").beliefs[0].status == "verified"
    assert not rel.prompt_directive_view(*actor, account_id="a")["verified_beliefs"]


async def test_live_topic_admission_decay_room_isolation_and_no_last_viewer_penalty(runtime):
    runtime.settings.data["queue_limit"] = 2
    await runtime.control("start")
    rel = runtime.relationships
    scope = runtime.live.session_id, runtime.character["id"], "bilibili", "room"
    try:
        for i in range(5):
            event = Event(
                event_id=f"e{i}", platform=scope[2], platform_user_id=f"viewer{i}", room_id=scope[3],
                text="你的尾巴怎么这么大" + ("？" if i % 2 else "呀"),
            )
            assert (await runtime.live.submit(event, verified_account_id="a"))["status"] == "queued"
            if i == 1:
                assert (await runtime.live.submit(event, verified_account_id="a"))["status"] == "duplicate"
                overflow = event.model_copy(update={"event_id": "overflow", "platform_user_id": "other"})
                assert (await runtime.live.submit(overflow, verified_account_id="a"))["status"] == "dropped"
                assert not rel.live_topic_cue(*scope, account_id="a")
                runtime.settings.data["queue_limit"] = 5
            if i == 2:
                assert "有点烦" in rel.live_topic_cue(*scope, account_id="a")
        msg = event.model_dump(mode="json")
        msg["metadata"] = {"_live_account": "a"}
        projected = runtime.world_state.live_context(runtime.character, scope[0], msg)
        assert "相当不耐烦" in projected["room_mood"]
        assert "viewer" not in json.dumps(projected, ensure_ascii=False)
        assert not rel.live_topic_cue(*scope, account_id="b")
        assert not rel.live_topic_cue(*scope[:3], "other", account_id="a")
        assert rel.state_for(scope[1], scope[2], "viewer4", account_id="a").axes.friction == 0
        later = relationships.time.time() + 3 * load_fsm_rules().affect_decay.half_life_seconds.annoyance
        assert not rel.live_topic_cue(*scope, account_id="a", now=later)
    finally:
        await runtime.control("stop")


def test_cross_session_ordinary_familiarity_no_spam_fading_experiences_and_privacy(store, monkeypatch):
    rel = Relationships(store)
    char = store.character()["id"]
    now = 2_000_000.0
    monkeypatch.setattr(relationships.time, "time", lambda: now)

    # 1. Same-session spam does NOT equal multiple encounters or pollute account_relations/users
    for idx in range(20):
        now += 5
        rel.observe_live("sess-1", char, "bilibili", "regular-1", "同名水友", f"ev-s1-{idx}", f"今天好开心呀第{idx}句", account_id="900")
    imp_s1 = rel.live_impression(char, "bilibili", "regular-1", account_id="900", now=now)
    assert imp_s1["distinct_sessions"] == 1
    assert imp_s1["effective_familiarity"] == 0.0
    assert rel.live_view("sess-1", char, "bilibili", "regular-1", account_id="900", now=now)["tier"] == "STRANGER"
    assert not store.all("SELECT * FROM account_relations")
    assert not store.all("SELECT * FROM users")

    # 2. Distinct sessions build genuine familiarity without any gifts
    for sess_idx in range(2, 6):
        rel.clear_live()
        now += 86400
        rel.observe_live(
            f"sess-{sess_idx}", char, "bilibili", "regular-1", "同名水友",
            f"ev-s{sess_idx}", f"又来看播啦，超喜欢今天这期第{sess_idx}场！", account_id="900",
        )
    imp_regular = rel.live_impression(char, "bilibili", "regular-1", account_id="900", now=now)
    assert imp_regular["distinct_sessions"] == 5
    assert imp_regular["effective_familiarity"] >= 0.45
    assert imp_regular["band"] == "familiar"
    assert rel.live_view("sess-5", char, "bilibili", "regular-1", account_id="900", now=now)["tier"] == "ACQUAINTANCE"
    world_reg = rel.world_view(char, "bilibili", "regular-1", account_id="900", channel="live", now=now)
    assert world_reg["tier"] == "ACQUAINTANCE"
    assert any("熟悉" in cue for cue in world_reg["cues"])

    # 3. Same display_name with a different UID stays completely isolated
    assert rel.live_impression(char, "bilibili", "other-same-name", account_id="900", now=now) == {}
    assert rel.live_view("sess-5", char, "bilibili", "other-same-name", account_id="900", now=now)["tier"] == "STRANGER"

    # 4. Verifiable meaningful shared experience survives long-absence fading
    rel.record_live_experience(
        "sess-5", char, "bilibili", "regular-1",
        source_id="live_exp:sess-5:win-1", kind="draw_guess_won",
        summary="同名水友 猜中了谜底「珊瑚灯塔」", account_id="900", now=now,
    )
    long_later = now + 95 * 86400
    imp_faded = rel.live_impression(char, "bilibili", "regular-1", account_id="900", now=long_later)
    assert imp_faded["faded"] is True
    assert imp_faded["effective_familiarity"] < 0.12
    assert imp_faded["band"] == "faded"
    assert any("珊瑚灯塔" in exp["summary"] for exp in imp_faded["shared_experiences"])

    # 5. Unbind / different account isolates impressions immediately
    assert rel.live_impression(char, "bilibili", "regular-1", account_id="other-acct", now=now) == {}
    assert rel.live_impression(char, "bilibili", "regular-1", account_id="", now=now) == {}

    # 6. Memory switch OFF hides impressions and stops new accumulation
    store.set(f"memory_preference:900:{char}", {"enabled": False, "revision": 1})
    assert rel.live_impression(char, "bilibili", "regular-1", account_id="900", now=now) == {}
    rel.observe_live("sess-6", char, "bilibili", "regular-1", "同名水友", "ev-s6", "记忆关着的时候聊一句", account_id="900")
    store.set(f"memory_preference:900:{char}", {"enabled": True, "revision": 2})
    assert rel.live_impression(char, "bilibili", "regular-1", account_id="900", now=now)["distinct_sessions"] == 5

    # 7. Viewer opt-out / forget erases impression and shared experiences permanently
    rel.apply_audience_opt_out("900", char, "bilibili", "regular-1", enabled=False, source_id="forget-cmd")
    assert rel.live_impression(char, "bilibili", "regular-1", account_id="900", now=now) == {}
    rel.apply_audience_opt_out("900", char, "bilibili", "regular-1", enabled=True, source_id="remember-cmd")
    assert rel.live_impression(char, "bilibili", "regular-1", account_id="900", now=now) == {}
