"""Unit tests for PersonaControlProvider, SQLite session overrides, self_model scene modes, and l2_bridge."""

from __future__ import annotations

import json

import pytest

from tests.support.stores import STARTUP_MIGRATIONS
from tuber_studio.agent.chat import l2_bridge
from tuber_studio.agent.control import ControlAuditStore, ControlPlaneEngine, ControlRegistry
from tuber_studio.core.config import ROOT
from tuber_studio.core.control_plane import ControlBatch, ControlOp
from tuber_studio.core.store import Store
from tuber_studio.persona.assets.meme_harvester import HarvesterConfigUpdate
from tuber_studio.persona.characters.performance import Performance
from tuber_studio.persona.control_specs import (
    DEFAULT_SCENE_MODE,
    PERSONA_INTERNAL_ONLY_FIELDS,
    PERSONA_SCENE_MODE_KEY,
    VALID_SCENE_MODES,
    PersonaControlProvider,
    active_persona_overrides,
    base_scene_mode,
    clear_persona_overrides,
    effective_performance,
    effective_scene_mode,
    sanitize_public_memory_text,
)
from tuber_studio.persona.runtime import normalize_scene_mode
from tuber_studio.persona.self_model import (
    SCENE_MODE_CALIBRATIONS,
    build_metacognitive_profile,
    build_self_model_system_message,
    render_self_model_prompt,
)


def _engine(runtime) -> ControlPlaneEngine:
    registry = ControlRegistry(runtime, providers=[PersonaControlProvider()])
    audit = ControlAuditStore(runtime.store)
    return ControlPlaneEngine(registry, audit)


def test_persona_specs_and_model_field_coverage():
    provider = PersonaControlProvider()
    assert provider.domain == "persona"
    specs = provider.specs()
    targets = {spec.target for spec in specs}
    assert {
        "scene_mode",
        "always_on_activity_enabled",
        "memory_dreaming_enabled",
        "voice.profile",
        "pets.enabled",
        "pets.selected_asset_id",
        "memory.owner.save",
        "memory.owner.update",
        "memory.owner.delete",
        "memory.public.save",
        "memory.public.update",
        "memes.harvester.comment_harvest_enabled",
        "memes.harvester.default_sync_interval_hours",
        "memes.harvester.meme_inbox_limit_mib",
        "memes.harvester.meme_inbox_max_items",
        "memes.sync_sources",
        "overrides.clear",
    }.issubset(targets)

    bound = {spec.model_binding for spec in specs if spec.model_binding}
    internal_only = provider.internal_only_fields()
    assert internal_only == PERSONA_INTERNAL_ONLY_FIELDS
    for model_cls in (Performance, HarvesterConfigUpdate):
        for field_name in model_cls.model_fields:
            key = f"{model_cls.__name__}.{field_name}"
            assert key in bound or (key in internal_only and internal_only[key].strip())

    for spec in specs:
        if spec.target.startswith("memory.public."):
            assert spec.risk_tier == "T1"
        else:
            assert spec.risk_tier == "T0"


async def test_scene_mode_persistent_session_restart_clear_and_self_model(settings, runtime):
    engine = _engine(runtime)
    provider = PersonaControlProvider()

    assert DEFAULT_SCENE_MODE == "chat"
    assert effective_scene_mode(runtime.store) == "chat"
    assert active_persona_overrides(runtime.store)["active"] is False
    assert normalize_scene_mode("casual") == "chat"
    assert normalize_scene_mode("daily") == "chat"

    # Legacy alias persistent inputs normalize cleanly into canonical "chat"
    for legacy_mode in ("casual", "daily"):
        receipt_legacy = await engine.commit_batch(
            runtime,
            ControlBatch(
                scope="persistent",
                ops=[ControlOp(domain="persona", target="scene_mode", value=legacy_mode)],
            ),
            request_id=f"req-scene-legacy-{legacy_mode}",
        )
        assert receipt_legacy.status == "applied"
        assert runtime.store.get(PERSONA_SCENE_MODE_KEY) == "chat"
        assert base_scene_mode(runtime.store) == "chat"
        assert effective_scene_mode(runtime.store) == "chat"

    # Persistent transitions across work -> game update base scene_mode
    receipt_work = await engine.commit_batch(
        runtime,
        ControlBatch(
            scope="persistent",
            ops=[ControlOp(domain="persona", target="scene_mode", value="work")],
        ),
        request_id="req-scene-work",
    )
    assert receipt_work.status == "applied"
    assert base_scene_mode(runtime.store) == "work"
    assert effective_scene_mode(runtime.store) == "work"

    batch_persist = ControlBatch(
        scope="persistent",
        ops=[ControlOp(domain="persona", target="scene_mode", value="game")],
    )
    receipt_persist = await engine.commit_batch(runtime, batch_persist, request_id="req-scene-persist")
    assert receipt_persist.status == "applied"
    assert runtime.store.get(PERSONA_SCENE_MODE_KEY) == "game"
    assert base_scene_mode(runtime.store) == "game"
    assert effective_scene_mode(runtime.store) == "game"

    # Session override overrides base without mutating base, and survives Store reopen
    batch_session = ControlBatch(
        scope="session",
        ops=[
            ControlOp(domain="persona", target="scene_mode", value="radio"),
            ControlOp(domain="persona", target="pets.enabled", value=False),
        ],
    )
    receipt_session = await engine.commit_batch(runtime, batch_session, request_id="req-scene-session")
    assert receipt_session.status == "applied"
    assert base_scene_mode(runtime.store) == "game"
    assert effective_scene_mode(runtime.store) == "radio"
    assert effective_performance(runtime.store)["pets_enabled"] is False
    assert runtime.pets.state("whale")["pets_enabled"] is True

    # Simulate process restart by opening a fresh Store on the same SQLite DB
    seeds = json.loads((ROOT / "config/characters.json").read_text(encoding="utf-8"))
    reopened = Store(settings.runtime / "test.sqlite3", seeds, migrations=STARTUP_MIGRATIONS)
    try:
        assert base_scene_mode(reopened) == "game"
        assert effective_scene_mode(reopened) == "radio"
        assert effective_performance(reopened)["pets_enabled"] is False
        ov = active_persona_overrides(reopened)
        assert ov["active"] is True
        assert ov["flat_overrides"] == {"scene_mode": "radio", "pets.enabled": False}
    finally:
        reopened.close()

    # Clearing overrides restores base values
    cleared = await provider.clear_overrides(runtime)
    assert cleared["active"] is False
    assert effective_scene_mode(runtime.store) == "game"
    assert effective_performance(runtime.store)["pets_enabled"] is True

    # Verify all scene modes calibrate self_model & l2_bridge cleanly (zero dynamic leaks in Layer 0)
    char = runtime.character
    for mode in VALID_SCENE_MODES:
        canonical = normalize_scene_mode(mode)
        assert canonical in SCENE_MODE_CALIBRATIONS
        label, _ = SCENE_MODE_CALIBRATIONS[canonical]
        profile = build_metacognitive_profile(char, channel="owner_chat", scene=mode)
        rendered = render_self_model_prompt(profile, character=char)
        assert "角色：Aqua" in rendered
        for banned in ("尖锐傲娇", "毒舌", "高傲", "工坊号主", "认知主权"):
            assert banned not in rendered

        msg = build_self_model_system_message(char, channel="owner_chat", scene_mode=mode)
        assert f"({canonical})" in msg["content"]

    # Wire into l2_bridge.build_owner_system_prefix when scene is None, backwards-compatible without store
    clear_persona_overrides(runtime.store)
    runtime.store.set(PERSONA_SCENE_MODE_KEY, "gaming")
    prefix_with_store = l2_bridge.build_owner_system_prefix(char, "req-1", "开黑吗", store=runtime.store)
    assert len(prefix_with_store) == 1
    assert "开黑" in prefix_with_store[0]["content"]

    # Explicit scene overrides store scene_mode; omitting store stays backwards-compatible
    prefix_explicit = l2_bridge.build_owner_system_prefix(
        char, "req-2", "晚安", scene="radio", store=runtime.store
    )
    assert "深夜电台" in prefix_explicit[0]["content"]
    prefix_legacy = l2_bridge.build_owner_system_prefix(char, "req-3", "你好")
    assert prefix_legacy[0]["role"] == "system" and "Aqua" in prefix_legacy[0]["content"]


async def test_voice_profile_validation_switch_and_undo(runtime):
    engine = _engine(runtime)
    before_voice = runtime.character["voice_profile"]
    target_voice = "whale_sample_v1" if before_voice != "whale_sample_v1" else "neutral_reference"

    # Unknown voice is rejected cleanly
    bad_batch = ControlBatch(
        scope="persistent",
        ops=[ControlOp(domain="persona", target="voice.profile", value="nonexistent_voice_999")],
    )
    with pytest.raises(ValueError, match="未知音色"):
        await engine.commit_batch(runtime, bad_batch, request_id="req-voice-bad")

    # Commercial mode rejects non-commercial voice
    runtime.settings.data["commercial_mode"] = True
    try:
        with pytest.raises(ValueError, match="商业"):
            await engine.commit_batch(
                runtime,
                ControlBatch(
                    scope="persistent",
                    ops=[ControlOp(domain="persona", target="voice.profile", value=target_voice)],
                ),
                request_id="req-voice-commercial",
            )
    finally:
        runtime.settings.data["commercial_mode"] = False

    # Valid switch persists and supports undo
    receipt = await engine.commit_batch(
        runtime,
        ControlBatch(
            scope="persistent",
            ops=[ControlOp(domain="persona", target="voice.profile", value=target_voice)],
        ),
        request_id="req-voice-ok",
    )
    assert receipt.status == "applied"
    assert runtime.character["voice_profile"] == target_voice
    assert receipt.undoable is True

    undo = await engine.undo_batch(runtime, receipt.batch_id)
    assert undo.status == "undone"
    assert runtime.character["voice_profile"] == before_voice


async def test_pets_enabled_and_selected_asset_id(runtime):
    engine = _engine(runtime)
    options = await runtime.pets.options("whale")
    flower = next(item for item in options["items"] if item["title"] == "花花")

    # Persistent select + persistent visibility toggle
    receipt = await engine.commit_batch(
        runtime,
        ControlBatch(
            scope="persistent",
            ops=[
                ControlOp(domain="persona", target="pets.selected_asset_id", value=flower["asset_id"]),
                ControlOp(domain="persona", target="pets.enabled", value=False),
            ],
        ),
        request_id="req-pets-persist",
    )
    assert receipt.status == "applied"
    state = runtime.pets.state("whale")
    assert state["selected_asset_id"] == flower["asset_id"]
    assert state["pets_enabled"] is False

    # Reset to default asset with null and re-enable in session scope
    reset_receipt = await engine.commit_batch(
        runtime,
        ControlBatch(
            scope="persistent",
            ops=[ControlOp(domain="persona", target="pets.selected_asset_id", value=None)],
        ),
        request_id="req-pets-reset",
    )
    assert reset_receipt.status == "applied"
    assert runtime.pets.state("whale")["selected_asset_id"] is None

    # Invalid asset id is rejected; session scope is rejected for selected_asset_id
    with pytest.raises(ValueError):
        await engine.commit_batch(
            runtime,
            ControlBatch(
                scope="persistent",
                ops=[ControlOp(domain="persona", target="pets.selected_asset_id", value="missing_asset_id")],
            ),
            request_id="req-pets-bad-asset",
        )
    with pytest.raises(ValueError, match="不支持作用域"):
        engine.preview_batch(
            runtime,
            ControlBatch(
                scope="session",
                ops=[ControlOp(domain="persona", target="pets.selected_asset_id", value=flower["asset_id"])],
            ),
        )


async def test_owner_memory_t0_and_public_memory_t1_sanitized_preview(runtime):
    engine = _engine(runtime)
    provider = PersonaControlProvider()

    # T0 owner memory save -> update -> delete executes immediately
    save_receipt = await engine.commit_batch(
        runtime,
        ControlBatch(
            scope="persistent",
            ops=[
                ControlOp(
                    domain="persona",
                    target="memory.owner.save",
                    value={"content": "老板晚上喜欢喝乌龙茶", "tags": ["饮品"]},
                )
            ],
        ),
        request_id="req-owner-save",
    )
    assert save_receipt.max_risk_tier == "T0"
    owner_items = runtime.unified_memory.list_memories(scope="owner", character_id="whale")
    assert len(owner_items) == 1
    assert owner_items[0]["content"] == "老板晚上喜欢喝乌龙茶"
    assert runtime.unified_memory.list_memories(scope="public", character_id="whale") == []

    mem_id = owner_items[0]["id"]
    await engine.commit_batch(
        runtime,
        ControlBatch(
            scope="persistent",
            ops=[
                ControlOp(
                    domain="persona",
                    target="memory.owner.update",
                    value={"memory_id": mem_id, "content": "老板晚上喜欢喝热乌龙茶"},
                )
            ],
        ),
        request_id="req-owner-update",
    )
    assert runtime.unified_memory.get(mem_id)["content"] == "老板晚上喜欢喝热乌龙茶"

    await engine.commit_batch(
        runtime,
        ControlBatch(
            scope="persistent",
            ops=[ControlOp(domain="persona", target="memory.owner.delete", value={"memory_id": mem_id})],
        ),
        request_id="req-owner-delete",
    )
    assert runtime.unified_memory.get(mem_id) is None

    # T1 public memory sanitization preview strips private fragments deterministically
    raw_public = (
        "号主真名叫张三，B站UID:12345678，文件在 C:\\Users\\alice\\notes.txt，"
        "内网 https://private.local/doc ，邮箱 test@example.com ，其实我最喜欢星露谷钓鱼攻略。"
    )
    sanitized = sanitize_public_memory_text(raw_public, runtime=runtime)
    for leaked in ("张三", "12345678", "alice", "notes.txt", "private.local", "test@example.com"):
        assert leaked not in sanitized
    assert "星露谷钓鱼攻略" in sanitized

    preview_str = provider.preview_value(
        runtime,
        "memory.public.save",
        {"content": raw_public, "tags": ["游戏"]},
        scope="persistent",
    )
    assert preview_str == sanitized

    # Preview via ControlPlaneEngine requires T1 confirmation (does not write during preview)
    pub_batch = ControlBatch(
        scope="persistent",
        ops=[
            ControlOp(
                domain="persona",
                target="memory.public.save",
                value={"content": raw_public, "tags": ["游戏"]},
            )
        ],
    )
    preview = engine.preview_batch(runtime, pub_batch)
    assert preview.max_risk_tier == "T1"
    assert runtime.unified_memory.list_memories(scope="public", character_id="whale") == []

    # After confirmation, sanitized text is written to public scope ONLY
    pub_receipt = await engine.commit_batch(runtime, pub_batch, request_id="req-pub-save")
    assert pub_receipt.max_risk_tier == "T1"
    pub_items = runtime.unified_memory.list_memories(scope="public", character_id="whale")
    assert len(pub_items) == 1
    assert pub_items[0]["content"] == sanitized
    assert runtime.unified_memory.list_memories(scope="owner", character_id="whale") == []

    # Credentials or purely private content are rejected
    with pytest.raises(ValueError, match="凭据"):
        sanitize_public_memory_text("我的密钥是 sk-1234567890abcdef", runtime=runtime)
    with pytest.raises(ValueError, match="可公开"):
        sanitize_public_memory_text("UID: 99887766 https://example.com/priv", runtime=runtime)


async def test_memes_harvester_fields_and_sync_sources(runtime, monkeypatch):
    engine = _engine(runtime)
    batch = ControlBatch(
        scope="persistent",
        ops=[
            ControlOp(domain="persona", target="memes.harvester.comment_harvest_enabled", value=False),
            ControlOp(domain="persona", target="memes.harvester.default_sync_interval_hours", value=24),
            ControlOp(domain="persona", target="memes.harvester.meme_inbox_limit_mib", value=256),
            ControlOp(domain="persona", target="memes.harvester.meme_inbox_max_items", value=120),
        ],
    )
    receipt = await engine.commit_batch(runtime, batch, request_id="req-harvester-cfg")
    assert receipt.status == "applied"
    cfg = runtime.meme_harvester.full_config()
    assert cfg["comment_harvest_enabled"] is False
    assert cfg["default_sync_interval_hours"] == 24
    assert cfg["meme_inbox_limit_mib"] == 256
    assert cfg["meme_inbox_max_items"] == 120

    # Undo restores previous harvester config
    undo = await engine.undo_batch(runtime, receipt.batch_id)
    assert undo.status == "undone"
    restored = runtime.meme_harvester.full_config()
    assert restored["comment_harvest_enabled"] is True
    assert restored["default_sync_interval_hours"] == 12

    # memes.sync_sources succeeds and sanitizes upstream errors without leaking raw exceptions
    async def fake_sync_all():
        return {"sources": [{"source_id": "s1", "status": "ok"}], "queue": {"queued": 3}}

    monkeypatch.setattr(runtime.meme_harvester, "sync_all", fake_sync_all)
    sync_ok = await engine.commit_batch(
        runtime,
        ControlBatch(scope="persistent", ops=[ControlOp(domain="persona", target="memes.sync_sources", value=True)]),
        request_id="req-sync-ok",
    )
    assert sync_ok.diffs[0].after == {
        "ok": True,
        "synced_count": 1,
        "error_count": 0,
        "total_sources": 1,
        "queued": 3,
    }

    async def fake_sync_boom(source_id: str):
        raise RuntimeError(f"secret internal traceback /home/user/{source_id}")

    monkeypatch.setattr(runtime.meme_harvester, "sync_source", fake_sync_boom)
    sync_err = await engine.commit_batch(
        runtime,
        ControlBatch(
            scope="persistent",
            ops=[ControlOp(domain="persona", target="memes.sync_sources", value={"source_id": "s_bad"})],
        ),
        request_id="req-sync-err",
    )
    after_err = sync_err.diffs[0].after
    assert after_err["ok"] is False
    assert "secret internal" not in json.dumps(after_err, ensure_ascii=False)
    assert "/home/user" not in json.dumps(after_err, ensure_ascii=False)
