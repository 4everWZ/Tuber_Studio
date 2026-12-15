"""Tests for dynamics public_observation_sources, recall integration, and promote_observation_to_dynamic_draft."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from tuber_studio.core.observations import ObservationItem
from tuber_studio.operations.channels.dynamics import Dynamics
from tuber_studio.operations.channels.dynamics.materials import dynamic_model_material, source_links
from tuber_studio.operations.channels.dynamics.observation_sources import public_observation_sources
from tuber_studio.operations.channels.dynamics.turns import _verify_draft_sources
from tuber_studio.operations.facade import promote_observation_to_dynamic_draft
from tuber_studio.persona.control_specs import fictional_life_enabled
from tuber_studio.persona.memory import recall as recall_memory
from tuber_studio.persona.memory.observations import ObservationLedger


def _make_dynamics(settings, store, *, account_id: str = "900") -> Dynamics:
    account = SimpleNamespace(
        adapter=object(),
        credential_lock=asyncio.Lock(),
        credentials={},
        credentials_configured=True,
        display_account_id=lambda: account_id,
    )
    comments = SimpleNamespace(account=account)
    runtime = SimpleNamespace(operation_llm=SimpleNamespace(), generation_lock=asyncio.Lock())
    runtime.offline_generation = lambda _lane: runtime.generation_lock
    service = Dynamics(settings, store, runtime, comments, account=account)
    service.operations.configure({"enabled": True}, account_id=account_id, character=store.character())
    return service


def _seed_items(store, *, character_id: str, account_id: str = "900") -> ObservationLedger:
    ledger = ObservationLedger(store)
    ledger.record_many([
        ObservationItem(
            id="obs_followup_1",
            source_plugin_id="bilibili_sightings",
            kind="own_post_followup",
            scope="public",
            fictional=False,
            title="观众在动态下留言夸配色",
            plain_fact="观众「海风」在我的动态下评论：「这套浅蓝色配色看着好清爽！」",
            evidence={
                "comment_id": "100200300",
                "dynamic_id": "44556677",
                "root_id": "44556677",
                "author_uid": "55501",
                "author_name": "海风",
                "verbatim_excerpt": "这套浅蓝色配色看着好清爽！",
                "source_url": "https://t.bilibili.com/44556677#reply100200300",
            },
            self_relevance=0.88,
            novelty=0.85,
            surface_policy="proactive_eligible",
            dedup_key="followup:44556677:100200300",
            occurred_at=1765680010.0,
            observed_at=1765680010.0,
            character_id=character_id,
            account_id=account_id,
            tags=["own_post_followup"],
        ),
        ObservationItem(
            id="obs_sys_1",
            source_plugin_id="system_evolution",
            kind="system_evolution",
            scope="public",
            fictional=False,
            title="解锁了直播互动新能力",
            plain_fact="现在直播的时候也能更自然地跟着弹幕接歌和互动了。",
            evidence={"change_key": "milestone:m_live_duet"},
            self_relevance=0.85,
            novelty=0.90,
            surface_policy="proactive_eligible",
            dedup_key="sys_evo:milestone:m_live_duet",
            occurred_at=1765680020.0,
            observed_at=1765680020.0,
            character_id=character_id,
            account_id=account_id,
            tags=["live"],
        ),
        ObservationItem(
            id="obs_rel_1",
            source_plugin_id="ai_feeds",
            kind="official_release",
            scope="public",
            fictional=False,
            title="DeepSeek: DeepSeek-R2 Released",
            plain_fact="DeepSeek 官方发布了 R2 版本，长上下文和推理能力都有提升。",
            evidence={"url": "https://github.com/deepseek-ai/DeepSeek-V3/releases/tag/v2.0"},
            self_relevance=0.78,
            novelty=0.82,
            surface_policy="silent_store",
            dedup_key="official_release:deepseek:r2",
            occurred_at=1765680030.0,
            observed_at=1765680030.0,
            character_id=character_id,
            account_id=account_id,
            tags=["ai"],
        ),
        ObservationItem(
            id="obs_owner_1",
            source_plugin_id="operator_drop",
            kind="operator_drop",
            scope="owner",
            fictional=False,
            title="号主私下安排",
            plain_fact="周末记得备份本地配置，不要发到公开动态里。",
            evidence={},
            self_relevance=0.90,
            novelty=0.90,
            surface_policy="digest_only",
            dedup_key="owner:private_note",
            occurred_at=1765680040.0,
            observed_at=1765680040.0,
            character_id=character_id,
            account_id=account_id,
        ),
        ObservationItem(
            id="obs_fict_1",
            source_plugin_id="fictional_life",
            kind="fictional_story",
            scope="public",
            fictional=True,
            title="虚构日常散步",
            plain_fact="今天午后在虚构码头散步看到一只海鸥。",
            evidence={"fictional": True},
            self_relevance=0.45,
            novelty=0.60,
            surface_policy="digest_only",
            dedup_key="fictional:gull",
            occurred_at=1765680050.0,
            observed_at=1765680050.0,
            character_id=character_id,
            account_id=account_id,
        ),
    ])
    return ledger


def test_public_observation_sources_isolates_owner_and_fictional_and_wires_dynamics(settings, store):
    assert fictional_life_enabled(store) is False
    char_id = store.character()["id"]
    ledger = _seed_items(store, character_id=char_id, account_id="900")
    dynamics = _make_dynamics(settings, store, account_id="900")

    sources = public_observation_sources(
        store,
        character_id=char_id,
        account_id="900",
        bound_ids=("obs:obs_owner_1", "obs:obs_fict_1", "obs:obs_followup_1"),
    )
    ids = [src["id"] for src in sources]
    assert set(ids) == {"obs:obs_followup_1", "obs:obs_sys_1", "obs:obs_rel_1"}
    assert "obs:obs_owner_1" not in ids
    assert "obs:obs_fict_1" not in ids
    assert all(src["fictional"] is False and src["type"] == "public_observation" for src in sources)

    followup_src = next(src for src in sources if src["id"] == "obs:obs_followup_1")
    assert followup_src["observation_kind"] == "own_post_followup"
    assert followup_src["source_url"] == "https://t.bilibili.com/44556677#reply100200300"
    assert followup_src["participants"] == [{"uid": "55501", "name": "海风"}]
    assert followup_src["reference"]["comment_id"] == "100200300"
    assert source_links(followup_src) == ["https://t.bilibili.com/44556677#reply100200300"]

    # Dynamics._sources & recall_memory.search_public seamlessly discover obs:<id> items.
    dyn_sources = dynamics._sources()
    assert any(s["id"] == "obs:obs_followup_1" for s in dyn_sources)
    assert not any(s["id"] in {"obs:obs_owner_1", "obs:obs_fict_1"} for s in dyn_sources)

    recalled = recall_memory.search_public(dynamics, recall_memory.RecallQuery(source_id="obs:obs_followup_1"))
    assert [item["id"] for item in recalled["items"]] == ["obs:obs_followup_1"]
    model_mat = dynamic_model_material(recalled["items"][0])
    assert model_mat["observation_kind"] == "own_post_followup"
    assert model_mat["source_url"] == "https://t.bilibili.com/44556677#reply100200300"

    # Verbatim excerpt verification accepts obs:<id> citations.
    verified = _verify_draft_sources(
        {
            "content": "刚才海风夸这套浅蓝色配色看着好清爽！好开心。",
            "sources": [
                {
                    "source_id": "obs:obs_followup_1",
                    "source_excerpt": "这套浅蓝色配色看着好清爽！",
                    "caption_excerpt": "这套浅蓝色配色看着好清爽！",
                }
            ],
        },
        "刚才海风夸这套浅蓝色配色看着好清爽！好开心。",
        {"obs:obs_followup_1": followup_src},
    )
    assert verified[0].source_id == "obs:obs_followup_1"

    # Archiving hides the source from future queries.
    assert ledger.archive("obs_rel_1") is True
    after_archive = {s["id"] for s in dynamics._sources()}
    assert "obs:obs_rel_1" not in after_archive


def test_promote_observation_to_dynamic_draft_creates_pending_review_only(settings, store):
    char_id = store.character()["id"]
    ledger = _seed_items(store, character_id=char_id, account_id="900")
    dynamics = _make_dynamics(settings, store, account_id="900")
    # Even if auto_publish is enabled on dynamics policy, promotion must ONLY create pending_review.
    store.set("dynamic_policy", {"enabled": True, "auto_publish": True})

    with pytest.raises(PermissionError):
        promote_observation_to_dynamic_draft(
            dynamics, store, observation_id="obs_owner_1", character_id=char_id, account_id="900"
        )
    with pytest.raises(PermissionError):
        promote_observation_to_dynamic_draft(
            dynamics, store, observation_id="obs_fict_1", character_id=char_id, account_id="900"
        )

    for obs_id in ("obs_followup_1", "obs_sys_1", "obs_rel_1"):
        draft = promote_observation_to_dynamic_draft(
            dynamics, store, observation_id=obs_id, character_id=char_id, account_id="900"
        )
        assert draft["status"] == "pending_review"
        assert draft["source_id"] == f"obs:{obs_id}"
        assert draft["post"]["manual"] is True
        assert dynamics._valid_sources(draft["post"]) is True

    # Idempotent re-promotion returns existing pending_review draft.
    repeat = promote_observation_to_dynamic_draft(
        dynamics, store, observation_id="obs_sys_1", character_id=char_id, account_id="900"
    )
    assert repeat["status"] == "pending_review"

    # Archiving the observation invalidates _valid_sources on the draft.
    ledger.archive("obs_sys_1")
    assert dynamics._valid_sources(repeat["post"]) is False
