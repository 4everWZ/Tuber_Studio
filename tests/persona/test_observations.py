"""Unit tests for L2 ObservationPolicy, ObservationLedger, SaliencyGate, and PersonaControlProvider bindings."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from tuber_studio.agent.control import ControlAuditStore, ControlPlaneEngine, ControlRegistry
from tuber_studio.core.control_plane import ControlBatch, ControlOp
from tuber_studio.core.observations import ObservationItem
from tuber_studio.persona.control_specs import PersonaControlProvider
from tuber_studio.persona.memory.observations import (
    ObservationLedger,
    ObservationPolicy,
    SaliencyGate,
    observation_policy,
    save_observation_policy,
)


def _make_item(**overrides) -> ObservationItem:
    now = overrides.pop("now", 1700000000.0)
    payload = {
        "id": "obs_1",
        "source_plugin_id": "system_evolution",
        "kind": "system_evolution",
        "scope": "public",
        "fictional": False,
        "title": "衣橱新添了一套日常造型",
        "plain_fact": "我的衣橱里新添了一套冬日围巾造型，画日常图的时候可以换着用了。",
        "evidence": {"change_key": "outfits:winter"},
        "self_relevance": 0.80,
        "novelty": 0.85,
        "surface_policy": "proactive_eligible",
        "dedup_key": "sys_evo:winter_outfit",
        "occurred_at": now,
        "observed_at": now,
        "character_id": "whale",
        "account_id": "acct_1",
        "tags": ["wardrobe"],
    }
    payload.update(overrides)
    return ObservationItem(**payload)


async def test_observation_policy_persistence_and_control_plane_roundtrip(store):
    default_policy = observation_policy(store)
    assert default_policy.enabled is True
    assert default_policy.ai_feeds_poll_hours == 6
    assert default_policy.proactive_min_relevance == pytest.approx(0.72)

    saved = save_observation_policy(store, {"ai_feeds_poll_hours": 12, "proactive_min_relevance": 0.85})
    assert saved.ai_feeds_poll_hours == 12
    assert observation_policy(store).proactive_min_relevance == pytest.approx(0.85)

    with pytest.raises(ValidationError):
        ObservationPolicy(ai_feeds_poll_hours=0)
    with pytest.raises(ValidationError):
        ObservationPolicy(proactive_min_relevance=1.5)

    provider = PersonaControlProvider()
    runtime = SimpleNamespace(store=store, character=store.character("whale"))
    engine = ControlPlaneEngine(ControlRegistry(runtime, providers=[provider]), ControlAuditStore(store))

    batch = ControlBatch(
        ops=[
            ControlOp(domain="persona", target="observations.ai_feeds_enabled", value=False),
            ControlOp(domain="persona", target="observations.ai_feeds_poll_hours", value=24),
            ControlOp(domain="persona", target="observations.proactive_min_relevance", value=0.65),
        ],
        scope="persistent",
    )
    receipt = await engine.commit_batch(runtime, batch, request_id="req-obs-policy")
    assert receipt.status == "applied"
    assert provider.read_value(runtime, "observations.ai_feeds_enabled", scope="persistent") is False
    assert provider.read_value(runtime, "observations.ai_feeds_poll_hours", scope="persistent") == 24
    assert provider.read_value(
        runtime, "observations.proactive_min_relevance", scope="persistent"
    ) == pytest.approx(0.65)

    undo = await engine.undo_batch(runtime, receipt.batch_id)
    assert undo.status == "undone"
    assert provider.read_value(runtime, "observations.ai_feeds_enabled", scope="persistent") is True
    assert provider.read_value(runtime, "observations.ai_feeds_poll_hours", scope="persistent") == 12

    with pytest.raises(ValueError, match="不支持作用域"):
        await engine.commit_batch(
            runtime,
            ControlBatch(
                ops=[ControlOp(domain="persona", target="observations.enabled", value=False)],
                scope="session",
            ),
            request_id="req-obs-session-deny",
        )


def test_observation_ledger_dedup_isolation_and_archive(store):
    ledger = ObservationLedger(store)

    pub_whale = _make_item(id="obs_pub_w", dedup_key="shared_key", character_id="whale", account_id="acct_1")
    first = ledger.record(pub_whale)
    assert first["inserted"] is True
    assert first["item"]["scope"] == "public"

    # Duplicate (character_id, account_id, dedup_key) is idempotently ignored
    dup = ledger.record(
        _make_item(id="obs_pub_w_2", dedup_key="shared_key", character_id="whale", account_id="acct_1")
    )
    assert dup["inserted"] is False
    assert dup["item"]["id"] == "obs_pub_w"

    # Different character/account gets its own isolated record
    other_char = ledger.record(
        _make_item(id="obs_pub_other", dedup_key="shared_key", character_id="other_char", account_id="acct_2")
    )
    assert other_char["inserted"] is True

    # Owner-scoped item and fictional item
    owner_item = _make_item(
        id="obs_owner",
        source_plugin_id="operator_drop",
        kind="operator_drop",
        scope="owner",
        title="号主私下笔记",
        plain_fact="明天要记得整理直播歌单。",
        dedup_key="owner_note_1",
        surface_policy="digest_only",
    )
    fictional_item = _make_item(
        id="obs_fict",
        source_plugin_id="fictional_life",
        kind="fictional_story",
        scope="public",
        fictional=True,
        title="在海边捡贝壳",
        plain_fact="今天午后在虚构海湾散步时捡到一枚蓝色贝壳。",
        dedup_key="fict_1",
        surface_policy="digest_only",
    )
    many = ledger.record_many([owner_item, fictional_item])
    assert [r["inserted"] for r in many] == [True, True]

    # query_public strictly excludes owner, fictional (by default), and other character/account
    pub_rows = ledger.query_public(character_id="whale", account_id="acct_1")
    assert [r["id"] for r in pub_rows] == ["obs_pub_w"]

    pub_with_fict = ledger.query_public(character_id="whale", account_id="acct_1", include_fictional=True)
    assert {r["id"] for r in pub_with_fict} == {"obs_pub_w", "obs_fict"}

    # query_owner preserves exact scope per row
    owner_rows = ledger.query_owner(character_id="whale", account_id="acct_1")
    scopes_by_id = {r["id"]: r["scope"] for r in owner_rows}
    assert scopes_by_id == {"obs_pub_w": "public", "obs_owner": "owner"}

    assert ledger.archive("obs_pub_w") is True
    assert ledger.archive("obs_pub_w") is False
    assert ledger.query_public(character_id="whale", account_id="acct_1") == []

    # Cursor and snapshot persistence
    assert ledger.get_cursor("ai_feeds", "whale:acct_1") == {}
    ledger.set_cursor("ai_feeds", "whale:acct_1", {"last_poll_at": 1234.5}, updated_at=1234.5)
    assert ledger.get_cursor("ai_feeds", "whale:acct_1")["last_poll_at"] == pytest.approx(1234.5)

    assert ledger.get_evolution_snapshot("whale:acct_1") is None
    ledger.save_evolution_snapshot("whale:acct_1", {"model_display_name": "Omni-4"}, updated_at=time.time())
    assert ledger.get_evolution_snapshot("whale:acct_1") == {"model_display_name": "Omni-4"}


def test_observation_ledger_rejects_fictional_mismatch_and_secrets(store):
    ledger = ObservationLedger(store)

    with pytest.raises(ValidationError):
        ObservationItem(
            id="bad_fict_1",
            source_plugin_id="system_evolution",
            kind="system_evolution",
            scope="public",
            fictional=True,
            title="不能把虚构标给系统演化",
            plain_fact="测试",
            self_relevance=0.5,
            novelty=0.5,
            dedup_key="bad_1",
            occurred_at=1.0,
            observed_at=1.0,
        )

    with pytest.raises(ValidationError):
        ObservationItem(
            id="bad_fict_2",
            source_plugin_id="fictional_life",
            kind="fictional_story",
            scope="public",
            fictional=False,
            title="虚构故事必须标 fictional",
            plain_fact="测试",
            self_relevance=0.5,
            novelty=0.5,
            dedup_key="bad_2",
            occurred_at=1.0,
            observed_at=1.0,
        )

    private_v4 = ".".join(["192", "168", "10", "5"])
    tailnet_host = "studio-node." + "ts." + "net"
    sk_token = "sk-" + "proj-abc1234567890xyz"
    bearer_tok = "Bearer " + "eyJhbGciOiJIUzI1NiJ9.payload.sig"

    bad_payloads = [
        {"plain_fact": f"密钥是 {sk_token}"},
        {"plain_fact": f"Authorization: {bearer_tok}"},
        {"plain_fact": f"本地网关在 http://{private_v4}:8080"},
        {"plain_fact": "Tailnet 节点 100.64.0.42 已上线"},
        {"evidence": {"endpoint": f"https://{tailnet_host}/v1"}},
    ]
    for idx, extra in enumerate(bad_payloads):
        item = _make_item(id=f"secret_{idx}", dedup_key=f"secret_{idx}", **extra)
        with pytest.raises(ValueError):
            ledger.record(item)


def test_saliency_gate_blocks_silent_and_digest_only_and_ranks_highlights():
    policy = ObservationPolicy(proactive_min_relevance=0.72)

    silent_high = _make_item(
        id="silent_high",
        kind="official_release",
        surface_policy="silent_store",
        self_relevance=0.99,
        dedup_key="k_silent",
    )
    digest_high = _make_item(
        id="digest_high",
        kind="watched_video_highlight",
        surface_policy="digest_only",
        self_relevance=0.95,
        dedup_key="k_digest",
    )
    proactive_low = _make_item(
        id="pro_low",
        surface_policy="proactive_eligible",
        self_relevance=0.60,
        dedup_key="k_pro_low",
    )
    proactive_ok = _make_item(
        id="pro_ok",
        surface_policy="proactive_eligible",
        self_relevance=0.80,
        dedup_key="k_pro_ok",
    )

    assert SaliencyGate.is_proactive_eligible(silent_high, policy=policy) is False
    assert SaliencyGate.is_proactive_eligible(digest_high, policy=policy) is False
    assert SaliencyGate.is_proactive_eligible(proactive_low, policy=policy) is False
    assert SaliencyGate.is_proactive_eligible(proactive_ok, policy=policy) is True
    assert (
        SaliencyGate.is_proactive_eligible(proactive_ok, policy=policy, recently_surfaced_keys={"k_pro_ok"})
        is False
    )
    assert SaliencyGate.is_proactive_eligible(proactive_ok, policy=ObservationPolicy(enabled=False)) is False

    filtered = SaliencyGate.filter_proactive(
        [silent_high, digest_high, proactive_low, proactive_ok],
        policy=policy,
    )
    assert [item.id for item in filtered] == ["pro_ok"]

    # Digest highlights priority: system_evolution > own_post_followup > watched_video_highlight > high official_release > operator_drop
    op_drop = _make_item(
        id="op_1",
        kind="operator_drop",
        scope="owner",
        surface_policy="digest_only",
        self_relevance=0.88,
        dedup_key="k_op",
    )
    followup = _make_item(
        id="fu_1",
        kind="own_post_followup",
        surface_policy="proactive_eligible",
        self_relevance=0.84,
        dedup_key="k_fu",
    )
    rel_high = _make_item(
        id="rel_1",
        kind="official_release",
        surface_policy="silent_store",
        self_relevance=0.82,
        dedup_key="k_rel",
    )
    sys_evo = _make_item(
        id="evo_1",
        kind="system_evolution",
        surface_policy="proactive_eligible",
        self_relevance=0.78,
        dedup_key="k_evo",
    )
    watched = _make_item(
        id="watch_1",
        kind="watched_video_highlight",
        surface_policy="digest_only",
        self_relevance=0.76,
        dedup_key="k_watch",
    )
    ranked = SaliencyGate.select_digest_highlights([op_drop, rel_high, watched, followup, sys_evo], limit=5)
    assert [item.id for item in ranked] == ["evo_1", "fu_1", "watch_1", "rel_1", "op_1"]
