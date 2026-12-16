"""Tests for FSM-based relationship tiers, cooldowns, legacy migration, and tiered storage."""

from tuber_studio.persona.memory import relationships as relationships
from tuber_studio.persona.memory.relationships import (
    Relationships,
    detect_negative_sentiment,
    detect_positive_sentiment,
    is_familiar,
)
from tuber_studio.persona.runtime import CandidateBelief, SemanticEvent


def test_detect_negative_sentiment():
    assert detect_negative_sentiment("主播真下饭，好菜啊") == -12
    assert detect_negative_sentiment("真无聊，退订了，关播吧") == -12
    assert detect_negative_sentiment("弱智主播真恶心死了") == -30
    assert detect_negative_sentiment("今天唱得太棒啦！") == 0
    assert detect_negative_sentiment("晚上吃什么呀？") == 0
    assert detect_positive_sentiment("晚上吃什么呀？") == 5
    assert detect_positive_sentiment("今天真是太可爱啦") == 15
    assert detect_positive_sentiment("超喜欢！今天这期视频科普讲得真棒，一直支持你做下去！") == 25


def test_relationship_stages_and_is_familiar():
    assert Relationships.stage("HOSTILE") == "宿敌"
    assert Relationships.stage("WARY") == "戒备"
    assert Relationships.stage("STRANGER") == "陌生"
    assert Relationships.stage("ACQUAINTANCE") == "认识"
    assert Relationships.stage("FAMILIAR") == "熟悉"
    assert Relationships.stage("CLOSE") == "亲近"
    # Legacy int fallback
    assert Relationships.stage(-80) == "宿敌"
    assert Relationships.stage(-30) == "戒备"
    assert Relationships.stage(0) == "陌生"
    assert Relationships.stage(40) == "认识"
    assert Relationships.stage(70) == "熟悉"
    assert Relationships.stage(95) == "亲近"

    for tier in ("HOSTILE", "WARY", "STRANGER", "ACQUAINTANCE", "FAMILIAR", "CLOSE"):
        hint = Relationships.strategy_hint(tier)
        assert hint
        for leaked in ("大肥鱼", "胖鱼", "小鲸鱼", "Aqua", "叫 Aqua", "宿主"):
            assert leaked not in hint

    assert is_familiar({"tier": "STRANGER"}) is False
    assert is_familiar({"tier": "ACQUAINTANCE"}) is False
    assert is_familiar({"tier": "FAMILIAR"}) is True
    assert is_familiar({"tier": "CLOSE"}) is True
    assert is_familiar(59) is False
    assert is_familiar(60) is True


def test_fsm_observe_cooldown_legacy_migration_and_zero_raw_affinity(store, monkeypatch):
    relations = Relationships(store)
    character = store.character()
    args = (character["id"], "bilibili", "user_hostile_1", "黑粉头子")

    now = [1_000_000.]
    monkeypatch.setattr(relationships.time, "time", lambda: now[0])
    initial = relations.view(*args)
    assert initial["tier"] == "STRANGER"
    assert initial["stage"] == "陌生"
    assert initial["strategy_hint"]
    assert "affinity" not in initial

    # Mild negative remark -> TROLL_BAIT (-0.12 trust)
    view1 = relations.observe(*args, "comment:h1", "主播真菜，别叫了", account_id="900")
    assert "affinity" not in view1
    assert view1["tier"] == "STRANGER"

    # Severe toxic remark inside 120s cooldown for HOSTILE_ATTACK is not cooled yet (different event_type),
    # then a second HOSTILE_ATTACK inside 120s cooldown IS suppressed until cooldown expires.
    view2 = relations.observe(*args, "comment:h2", "垃圾主播去死吧弱智", account_id="900")
    assert view2["tier"] == "WARY"
    state_mid = relations.state_for(character["id"], "bilibili", "user_hostile_1", account_id="900")
    trust_before_cd = state_mid.axes.trust

    relations.observe(*args, "comment:h2-cd", "今天只想让你去死", account_id="900")
    state_during_cd = relations.state_for(character["id"], "bilibili", "user_hostile_1", account_id="900")
    assert state_during_cd.axes.trust == trust_before_cd

    now[0] += 125
    for idx in range(5):
        now[0] += 125
        relations.observe(*args, f"comment:h{idx + 3}", f"垃圾主播去死吧 {idx}", account_id="900")
    hostile_view = relations.view(*args, account_id="900")
    assert hostile_view["tier"] == "HOSTILE"
    assert hostile_view["stage"] == "宿敌"

    # Slow-path observer writeback + prompt_directive_view
    applied = relations.apply_semantic_events(
        character["id"],
        "bilibili",
        "user_hostile_1",
        "黑粉头子",
        [SemanticEvent(event_type="BOUNDARY_RESPECTED", confidence=0.9)],
        account_id="900",
        source_id="obs:1",
        candidate_beliefs=[
            CandidateBelief(subject="viewer", claim="喜欢看实况", confidence=0.95, explicit_user_stated=True)
        ],
    )
    assert len(applied["verified_beliefs"]) == 1
    directive = relations.prompt_directive_view(character["id"], "bilibili", "user_hostile_1", account_id="900")
    assert set(directive) >= {"tier", "stage", "strategy_hint", "nickname", "verified_beliefs"}
    assert "affinity" not in directive and "axes" not in directive

    # Legacy SQLite row auto-converts via migrate_legacy_affinity
    legacy_uid = store.ensure_user("bilibili", "legacy_72", "老朋友")
    store.execute(
        "INSERT OR REPLACE INTO account_relations VALUES(?,?,?,?)",
        ("900", character["id"], legacy_uid, '{"affinity": 72, "nickname": "老王"}'),
    )
    migrated = relations.view(character["id"], "bilibili", "legacy_72", account_id="900")
    assert migrated["tier"] == "FAMILIAR"
    assert migrated["stage"] == "熟悉"
    assert migrated["nickname"] == "老王"
    assert "affinity" not in migrated


def test_tiered_storage_transient_vs_persisted(store, monkeypatch):
    relations = Relationships(store)
    character_id = store.character()["id"]
    scope = ("s1", character_id, "bilibili")
    args = (*scope, "viewer")
    now = [1_000_000.]
    monkeypatch.setattr(relationships.time, "time", lambda: now[0])
    v1 = relations.observe_live(*args, "鱼宝", "live:1", "今晚吃啥啊", account_id="900")
    assert v1["tier"] == "STRANGER" and "affinity" not in v1
    assert relations.live_view(*args, account_id="900")["tier"] == "STRANGER"
    assert relations.live_view(*args, account_id="901")["tier"] == "STRANGER"
    assert not store.all("SELECT * FROM account_relations")
    assert not store.all("SELECT * FROM users")
    now[0] += 11
    relations.observe_live(*args, "鱼宝", "live:1", "今晚吃啥啊", account_id="900")
    relations.observe_live(*args, "鱼宝", "live:2", "花了100", account_id="900", support=True)
    relations.clear_live()
    assert relations.view(character_id, "bilibili", "viewer", account_id="900")["tier"] == "STRANGER"
    assert len(store.all("SELECT * FROM account_relation_events")) == 1


def test_transient_lru_ttl_and_signed_bounds(store, monkeypatch):
    relations = Relationships(store)
    scope = ("s1", store.character()["id"], "bilibili")
    now = [1_000_000.]
    monkeypatch.setattr(relationships.time, "time", lambda: now[0])
    monkeypatch.setattr(relationships, "LIVE_SCORE_LIMIT", 2)
    for uid in ("u1", "u2"):
        relations.observe_live(*scope, uid, "同名", "live:1", "去死", account_id="900", delta=-60)
    now[0] += 125
    relations.observe_live(*scope, "u1", "同名", "live:1b", "滚出去吧", account_id="900", delta=-60)
    assert relations.live_view(*scope, "u1", account_id="900")["tier"] == "WARY"
    relations.observe_live(*scope, "u3", "同名", "live:1", "打招呼啦", account_id="900", delta=60)
    assert relations.live_view(*scope, "u2", account_id="900")["tier"] == "STRANGER"
    assert relations.live_view(*scope, "u3", account_id="900")["tier"] == "STRANGER"
    now[0] += relationships.LIVE_SCORE_TTL
    assert relations.live_view(*scope, "u1", account_id="900")["tier"] == "STRANGER"
    assert not store.all("SELECT * FROM account_relations")

