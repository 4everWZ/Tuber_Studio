"""Unit tests for L2 persona embodiment, wardrobe, visual self-anchor, and control specs."""

from __future__ import annotations

import hashlib
import io
import json
from types import SimpleNamespace

import pytest
from PIL import Image
from pydantic import ValidationError

from tests.support.stores import STARTUP_MIGRATIONS
from tuber_studio.agent.control import ControlAuditStore, ControlPlaneEngine, ControlRegistry
from tuber_studio.core.config import ROOT
from tuber_studio.core.control_plane import ControlBatch, ControlOp
from tuber_studio.core.store import Store
from tuber_studio.persona.characters.embodiment import (
    DEFAULT_VISUAL_SELF_ANCHOR_ENABLED,
    PERSONA_VISUAL_SELF_ANCHOR_KEY,
    EmbodimentService,
    EmbodimentStatePatch,
    OutfitCreateRequest,
    OutfitUpdateRequest,
    VisualSelfAnchorSettings,
    save_visual_self_anchor_enabled,
    visual_self_anchor_enabled,
)
from tuber_studio.persona.characters.references import DEFAULTS
from tuber_studio.persona.context.tree import (
    build_base_node,
    estimate_messages_tokens,
    estimate_tokens,
)
from tuber_studio.persona.control_specs import (
    PersonaControlProvider,
    active_persona_overrides,
    clear_persona_overrides,
    effective_embodiment_state,
)
from tuber_studio.persona.self_model import (
    build_metacognitive_profile,
    character_blacklist_terms,
    render_self_model_prompt,
)


def _png_bytes(size: tuple[int, int] = (640, 480), color: str = "navy") -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, "PNG")
    return buf.getvalue()


def _jpeg_bytes(size: tuple[int, int] = (512, 512), color: str = "teal") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG")
    return buf.getvalue()


def _seed_whale_defaults(settings, monkeypatch) -> tuple[bytes, bytes]:
    q_bytes = _png_bytes((600, 600), "royalblue")
    m_bytes = _png_bytes((720, 960), "midnightblue")
    defaults_dir = settings.runtime / "private-artifacts" / "artwork-defaults"
    defaults_dir.mkdir(parents=True, exist_ok=True)
    (defaults_dir / "Q_original.png").write_bytes(q_bytes)
    (defaults_dir / "original.png").write_bytes(m_bytes)
    monkeypatch.setitem(DEFAULTS, "q", ("Q_original.png", hashlib.sha256(q_bytes).hexdigest()))
    monkeypatch.setitem(DEFAULTS, "mature", ("original.png", hashlib.sha256(m_bytes).hexdigest()))
    return q_bytes, m_bytes


def test_seeding_idempotency_custom_characters_and_exact_state_shape(settings, store, monkeypatch):
    q_bytes, m_bytes = _seed_whale_defaults(settings, monkeypatch)
    q_sha = hashlib.sha256(q_bytes).hexdigest()
    m_sha = hashlib.sha256(m_bytes).hexdigest()

    svc = EmbodimentService(settings, store)
    # Second construction is idempotent
    svc_again = EmbodimentService(settings, store)

    state = svc_again.get_state("whale")
    assert set(state.keys()) == {
        "character_id",
        "physical_traits",
        "active_form",
        "active_outfit_id",
        "active_outfit",
        "visual_self_anchor_enabled",
        "default_references",
        "outfits",
    }
    assert state["character_id"] == "whale"
    assert state["active_form"] == "q"
    assert state["active_outfit_id"] == "default_q_maid"
    assert state["visual_self_anchor_enabled"] is True
    assert "hair" in state["physical_traits"] and "tail" in state["physical_traits"]
    assert state["default_references"]["q"]["sha256"] == q_sha
    assert state["default_references"]["mature"]["sha256"] == m_sha

    by_id = {item["outfit_id"]: item for item in state["outfits"]}
    assert set(by_id.keys()) == {"default_q_maid", "default_mature_outfit"}

    q_outfit = by_id["default_q_maid"]
    assert set(q_outfit.keys()) == {
        "outfit_id",
        "name",
        "form_variant",
        "description",
        "visual_guidance",
        "adapter_id",
        "adapter_scale",
        "trigger_words",
        "reference_mode",
        "is_builtin",
        "reference_available",
        "reference_source",
        "reference_sha256",
        "preview_url",
        "thumbnail_url",
    }
    assert q_outfit["is_builtin"] is True
    assert q_outfit["form_variant"] == "q"
    assert q_outfit["reference_available"] is True
    assert q_outfit["reference_source"] == "default"
    assert q_outfit["reference_sha256"] == q_sha
    assert (
        q_outfit["preview_url"]
        == f"/api/v1/persona/embodiment/whale/outfits/default_q_maid/reference?sha256={q_sha}"
    )
    assert q_outfit["thumbnail_url"] == f"{q_outfit['preview_url']}&thumbnail=true"

    m_outfit = by_id["default_mature_outfit"]
    assert m_outfit["is_builtin"] is True
    assert m_outfit["form_variant"] == "mature"
    assert "Mary Jane" in m_outfit["visual_guidance"]
    assert m_outfit["reference_sha256"] == m_sha

    # Custom non-whale character gets default_outfit (form_variant="both") with appearance fallback
    custom_with_app = store.character("whale") | {
        "id": "starlight",
        "name": "星璃",
        "core": store.character("whale")["core"] | {"appearance": {"hair": "银白色长发", "eyes": "琥珀色瞳孔"}},
    }
    store.save_character(custom_with_app)
    custom_state = svc.get_state("starlight")
    assert custom_state["active_form"] == "q"
    assert custom_state["active_outfit_id"] == "default_outfit"
    assert custom_state["outfits"][0]["form_variant"] == "both"
    assert "银白色长发" in custom_state["outfits"][0]["description"]
    assert custom_state["outfits"][0]["reference_available"] is False
    assert custom_state["outfits"][0]["preview_url"] is None
    assert custom_state["outfits"][0]["thumbnail_url"] is None

    # Character with no appearance falls back safely
    custom_no_app = store.character("whale") | {
        "id": "plain",
        "name": "素白",
        "core": {k: v for k, v in store.character("whale")["core"].items() if k != "appearance"},
    }
    store.save_character(custom_no_app)
    plain_state = svc.get_state("plain")
    assert plain_state["outfits"][0]["description"] == "角色默认日常造型"


def test_state_transitions_and_zero_character_mutation_invariant(settings, store, monkeypatch):
    _seed_whale_defaults(settings, monkeypatch)
    svc = EmbodimentService(settings, store)

    # Seed autonomous operation policy & binding and record character version before mutations
    store.set("operations_policy", {"enabled": True})
    store.set("operations_binding", {"character_id": "whale", "epoch": 7})
    before_card = store.character("whale")

    def fail_save(*_args, **_kwargs):
        raise AssertionError("Embodiment mutations must NEVER call save_character/replace_character")

    monkeypatch.setattr(store, "save_character", fail_save)
    monkeypatch.setattr(store, "replace_character", fail_save)

    # 1. Switching only active_form to mature auto-selects default_mature_outfit
    state1 = svc.update_state("whale", EmbodimentStatePatch(active_form="mature"))
    assert state1["active_form"] == "mature"
    assert state1["active_outfit_id"] == "default_mature_outfit"

    # 2. Switching only active_outfit_id to a q-locked outfit auto-aligns active_form to q
    state2 = svc.update_state("whale", EmbodimentStatePatch(active_outfit_id="default_q_maid"))
    assert state2["active_form"] == "q"
    assert state2["active_outfit_id"] == "default_q_maid"

    # 3. Conflicting form + outfit raises ValueError
    with pytest.raises(ValueError, match="不支持目标形态"):
        svc.update_state("whale", EmbodimentStatePatch(active_form="q", active_outfit_id="default_mature_outfit"))

    # 4. Unknown outfit raises ValueError
    with pytest.raises(ValueError, match="不存在"):
        svc.update_state("whale", EmbodimentStatePatch(active_outfit_id="nonexistent_outfit"))

    # 5. Autonomous operations policy & character card version/identity remain untouched
    assert store.get("operations_policy") == {"enabled": True}
    assert store.get("operations_binding") == {"character_id": "whale", "epoch": 7}
    assert store.character("whale") == before_card


def test_outfit_crud_and_wardrobe_reference_storage(settings, store, monkeypatch):
    q_bytes, _ = _seed_whale_defaults(settings, monkeypatch)
    svc = EmbodimentService(settings, store)

    # Create custom outfit compatible with both forms
    created = svc.create_outfit(
        "whale",
        OutfitCreateRequest(
            outfit_id="winter_coat",
            name="冬日海军大衣",
            form_variant="both",
            description="深蓝双排扣大衣配白色围巾。",
            visual_guidance="Draw a navy double-breasted wool coat with a white scarf.",
        ),
    )
    assert created["outfit_id"] == "winter_coat"
    assert created["is_builtin"] is False
    assert created["reference_source"] == "default"

    # Duplicate ID is rejected
    with pytest.raises(ValueError, match="已存在"):
        svc.create_outfit(
            "whale",
            OutfitCreateRequest(
                outfit_id="winter_coat",
                name="重复",
                description="重复描述",
            ),
        )

    # Update outfit & verify builtin deletion is refused
    updated = svc.update_outfit(
        "whale",
        "winter_coat",
        OutfitUpdateRequest(name="冬日暖绒大衣", description="换上加厚白色围巾。"),
    )
    assert updated["name"] == "冬日暖绒大衣"
    assert updated["description"] == "换上加厚白色围巾。"

    with pytest.raises(ValueError, match="内置"):
        svc.delete_outfit("whale", "default_q_maid")
    with pytest.raises(ValueError, match="内置"):
        svc.update_outfit("whale", "default_q_maid", OutfitUpdateRequest(form_variant="both"))

    # Upload custom wardrobe reference image (JPEG)
    jpg = _jpeg_bytes((400, 300), "darkblue")
    jpg_sha = hashlib.sha256(jpg).hexdigest()
    with_ref = svc.set_outfit_reference("whale", "winter_coat", jpg)
    assert with_ref["reference_available"] is True
    assert with_ref["reference_source"] == "wardrobe"
    assert with_ref["reference_sha256"] == jpg_sha

    role_hash = hashlib.sha256(b"whale").hexdigest()
    expected_path = settings.runtime / "private-artifacts" / "wardrobe-references" / role_hash / jpg_sha
    assert expected_path.is_file()
    assert expected_path.read_bytes() == jpg

    # resolve_outfit_reference prefers wardrobe ref, and read_outfit_reference supports thumbnail=True
    resolved = svc.resolve_outfit_reference("whale", "winter_coat")
    assert resolved.source == "wardrobe"
    assert resolved.data == jpg

    thumb_payload = svc.read_outfit_reference("whale", "winter_coat", thumbnail=True)
    assert thumb_payload["mime_type"] == "image/png"
    with Image.open(io.BytesIO(thumb_payload["content"])) as thumb:
        assert max(thumb.size) <= 224

    # Invalid uploads (corrupt bytes, > 4 MiB, > 8M px) are rejected
    with pytest.raises(ValueError):
        svc.set_outfit_reference("whale", "winter_coat", b"not-an-image")
    with pytest.raises(ValueError):
        svc.set_outfit_reference("whale", "winter_coat", b"x" * (4 * 1024 * 1024 + 1))

    # Clearing reference falls back transparently to default reference
    cleared = svc.clear_outfit_reference("whale", "winter_coat")
    assert cleared["reference_source"] == "default"
    assert svc.resolve_outfit_reference("whale", "winter_coat").data == q_bytes
    # Explicit sha256 still resolves historical wardrobe artifact
    assert svc.resolve_outfit_reference("whale", "winter_coat", sha256=jpg_sha).data == jpg

    # Activate custom outfit, then delete it -> falls back to built-in default for current form
    svc.update_state("whale", EmbodimentStatePatch(active_form="mature", active_outfit_id="winter_coat"))
    after_delete = svc.delete_outfit("whale", "winter_coat")
    assert after_delete["active_form"] == "mature"
    assert after_delete["active_outfit_id"] == "default_mature_outfit"
    assert all(item["outfit_id"] != "winter_coat" for item in after_delete["outfits"])


def test_mirror_snapshot_visual_anchor_block_and_context_tree_multimodal(settings, store, monkeypatch):
    _seed_whale_defaults(settings, monkeypatch)
    svc = EmbodimentService(settings, store)

    # Mirror snapshot includes metadata + bounded data URI + caching
    snap = svc.build_mirror_snapshot("whale", form="mature", include_image=True, max_edge=256)
    assert snap["character_id"] == "whale"
    assert snap["character_name"] == "Aqua"
    assert snap["active_form"] == "mature"
    assert snap["active_outfit"]["outfit_id"] == "default_mature_outfit"
    assert isinstance(snap["available_outfits"], list) and len(snap["available_outfits"]) == 2
    uri = snap["image_data_uri"]
    assert isinstance(uri, str) and uri.startswith("data:image/png;base64,")

    snap_no_img = svc.build_mirror_snapshot("whale", form="active", include_image=False)
    assert snap_no_img["image_data_uri"] is None

    # Visual anchor block format & caching
    block1 = svc.build_visual_anchor_block("whale", max_edge=224)
    block2 = svc.build_visual_anchor_block("whale", max_edge=224)
    assert len(block1) == 2
    assert block1[0] == {
        "type": "text",
        "text": "[当前自身形象参考图：仅供视觉对齐，日常话题无需主动提及外貌]",
    }
    assert block1[1]["type"] == "image_url"
    assert block1[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert block1 == block2

    # Missing reference yields empty list instead of crashing
    custom = store.character("whale") | {"id": "noref", "name": "无图角色"}
    store.save_character(custom)
    assert svc.build_visual_anchor_block("noref") == []

    # Base node injects visual_anchor_blocks into user role ONLY for owner_chat / operator_chat
    card = store.character("whale")
    for ch in ("owner_chat", "operator_chat"):
        base = build_base_node(card, channel=ch, visual_anchor_blocks=block1)
        assert base.messages[0]["role"] == "system"
        assert isinstance(base.messages[0]["content"], str)
        assert "data:image/png;base64," not in base.messages[0]["content"]
        assert base.messages[-1]["role"] == "user"
        assert base.messages[-1]["content"] == block1
        # Token estimation charges 256 per image + text tokens, NOT base64 string length
        expected_tokens = estimate_messages_tokens([base.messages[0]]) + 4 + estimate_tokens(block1[0]["text"]) + 256
        assert base.token_estimate == expected_tokens
        assert base.token_estimate < 2000

    for non_chat in ("video_browsing", "video_comment", "direct_message", "dynamic"):
        base_pub = build_base_node(card, channel=non_chat, visual_anchor_blocks=block1)
        assert all(isinstance(msg["content"], str) for msg in base_pub.messages)


def test_self_model_zero_blacklist_priming_and_epistemic_boundary():
    raw = json.loads((ROOT / "config/characters.json").read_text(encoding="utf-8"))
    whale = next(item for item in raw if item["id"] == "whale")
    terms = character_blacklist_terms(whale)
    assert "白饭已经揭盖" in terms
    assert "这设定太损了" in terms
    assert character_blacklist_terms(None) == ()

    for channel in ("owner_chat", "video_comment", "floor_reply", "direct_message", "dynamic", "live"):
        profile = build_metacognitive_profile(whale, channel=channel)
        prompt = render_self_model_prompt(profile, character=whale)
        assert "禁用空洞套话与刷屏词" not in prompt
        for term in ("白饭已经揭盖", "这设定太损了", "哦鲸鲸", "赛博鱼塘"):
            assert term not in prompt
        assert "不编造当前穿着、形态或外貌细节" in prompt


async def test_persona_control_specs_embodiment_and_visual_anchor_with_and_without_service(settings, store, monkeypatch):
    _seed_whale_defaults(settings, monkeypatch)
    assert DEFAULT_VISUAL_SELF_ANCHOR_ENABLED is True
    assert visual_self_anchor_enabled(store) is True

    # StrictBool validation on VisualSelfAnchorSettings
    with pytest.raises(ValidationError):
        VisualSelfAnchorSettings(enabled="yes")  # type: ignore[arg-type]
    assert save_visual_self_anchor_enabled(store, False) == {"enabled": False}
    assert visual_self_anchor_enabled(store) is False
    save_visual_self_anchor_enabled(store, True)

    # Minimal runtime WITHOUT runtime.embodiment attached (only settings + store + character)
    minimal_rt = SimpleNamespace(settings=settings, store=store, character=store.character("whale"))
    provider = PersonaControlProvider()
    engine = ControlPlaneEngine(ControlRegistry(minimal_rt, providers=[provider]), ControlAuditStore(store))

    # visual_self_anchor_enabled is persistent-only
    with pytest.raises(ValueError, match="不支持作用域"):
        engine.preview_batch(
            minimal_rt,
            ControlBatch(
                scope="session",
                ops=[ControlOp(domain="persona", target="visual_self_anchor_enabled", value=True)],
            ),
        )

    r_anchor = await engine.commit_batch(
        minimal_rt,
        ControlBatch(
            scope="persistent",
            ops=[ControlOp(domain="persona", target="visual_self_anchor_enabled", value=True)],
        ),
        request_id="req-anchor-on",
    )
    assert r_anchor.status == "applied"
    assert store.get(PERSONA_VISUAL_SELF_ANCHOR_KEY) is True
    assert provider.read_value(minimal_rt, "visual_self_anchor_enabled", scope="persistent") is True

    # Persistent embodiment switch works without runtime.embodiment and supports undo
    r_persist = await engine.commit_batch(
        minimal_rt,
        ControlBatch(
            scope="persistent",
            ops=[ControlOp(domain="persona", target="embodiment.active_form", value="mature")],
        ),
        request_id="req-emb-persist",
    )
    assert r_persist.status == "applied"
    assert provider.read_value(minimal_rt, "embodiment.active_form", scope="persistent") == "mature"
    assert provider.read_value(minimal_rt, "embodiment.active_outfit_id", scope="persistent") == "default_mature_outfit"

    undo_res = await engine.undo_batch(minimal_rt, r_persist.batch_id)
    assert undo_res.status == "undone"
    assert provider.read_value(minimal_rt, "embodiment.active_form", scope="persistent") == "q"
    assert provider.read_value(minimal_rt, "embodiment.active_outfit_id", scope="persistent") == "default_q_maid"

    # Session override overrides form/outfit temporarily without mutating persistent DB
    emb_svc = EmbodimentService(settings, store)
    rt_with_emb = SimpleNamespace(
        settings=settings, store=store, character=store.character("whale"), embodiment=emb_svc
    )
    r_session = await engine.commit_batch(
        rt_with_emb,
        ControlBatch(
            scope="session",
            ops=[
                ControlOp(domain="persona", target="embodiment.active_form", value="mature"),
                ControlOp(domain="persona", target="embodiment.active_outfit_id", value="default_mature_outfit"),
            ],
        ),
        request_id="req-emb-session",
    )
    assert r_session.status == "applied"
    assert active_persona_overrides(store)["flat_overrides"] == {
        "embodiment.active_form": "mature",
        "embodiment.active_outfit_id": "default_mature_outfit",
    }
    assert provider.read_value(rt_with_emb, "embodiment.active_form", scope="persistent") == "q"
    assert provider.read_value(rt_with_emb, "embodiment.active_form", scope="session") == "mature"
    eff = effective_embodiment_state(store, settings=settings, character_id="whale", embodiment=emb_svc)
    assert eff is not None
    assert eff["active_form"] == "mature"
    assert eff["active_outfit_id"] == "default_mature_outfit"

    # Survives Store reopen
    seeds = json.loads((ROOT / "config/characters.json").read_text(encoding="utf-8"))
    reopened = Store(settings.runtime / "test.sqlite3", seeds, migrations=STARTUP_MIGRATIONS)
    try:
        eff_reopened = effective_embodiment_state(reopened, settings=settings, character_id="whale")
        assert eff_reopened is not None
        assert eff_reopened["active_form"] == "mature"
        assert eff_reopened["active_outfit_id"] == "default_mature_outfit"
    finally:
        reopened.close()

    # Invalid outfit in session scope is rejected; clearing overrides restores base q/default_q_maid
    with pytest.raises(ValueError, match="不存在"):
        await engine.commit_batch(
            rt_with_emb,
            ControlBatch(
                scope="session",
                ops=[ControlOp(domain="persona", target="embodiment.active_outfit_id", value="missing_outfit")],
            ),
            request_id="req-emb-bad-outfit",
        )
    clear_persona_overrides(store)
    eff_cleared = effective_embodiment_state(store, settings=settings, character_id="whale", embodiment=emb_svc)
    assert eff_cleared is not None
    assert eff_cleared["active_form"] == "q"
    assert eff_cleared["active_outfit_id"] == "default_q_maid"


def test_wardrobe_lora_binding_and_transparent_reference_fallback(settings, store, monkeypatch):
    _seed_whale_defaults(settings, monkeypatch)
    svc = EmbodimentService(settings, store)

    # Create outfit bound to a LoRA adapter with custom scale, triggers, and auto mode.
    created = svc.create_outfit(
        "whale",
        OutfitCreateRequest(
            outfit_id="lora_gothic",
            name="深海哥特礼服",
            form_variant="mature",
            description="黑蓝哥特长裙。",
            adapter_id="whale_gothic",
            adapter_scale=1.1,
            trigger_words="gothic_dress, lace",
            reference_mode="auto",
        ),
    )
    assert created["adapter_id"] == "whale_gothic"
    assert created["adapter_scale"] == 1.1
    assert created["trigger_words"] == "gothic_dress, lace"
    assert created["reference_mode"] == "auto"

    # Scale bounds (> 0.0, <= 1.5) are enforced.
    with pytest.raises(ValidationError):
        OutfitCreateRequest(name="bad", description="bad", adapter_scale=0.0)
    with pytest.raises(ValidationError):
        OutfitCreateRequest(name="bad", description="bad", adapter_scale=1.6)

    # 1. Adapter absent from gateway -> transparent fallback to reference_only.
    fb_missing = svc.resolve_visual_binding("whale", outfit_id="lora_gothic", available_adapters=())
    assert fb_missing["effective_mode"] == "reference_only"
    assert fb_missing["adapters"] == []
    assert fb_missing["include_reference"] is True
    assert fb_missing["fallback_reason"] == "adapter_unavailable"

    # 2. Adapter incompatible -> transparent fallback to reference_only.
    fb_incompat = svc.resolve_visual_binding(
        "whale",
        outfit_id="lora_gothic",
        available_adapters=[{"id": "whale_gothic", "compatible": False}],
    )
    assert fb_incompat["effective_mode"] == "reference_only"
    assert fb_incompat["adapters"] == []
    assert fb_incompat["include_reference"] is True
    assert fb_incompat["fallback_reason"] == "adapter_incompatible"

    # 3. Adapter mounted & compatible with supports_reference_image=True -> lora_plus_reference.
    bound_both = svc.resolve_visual_binding(
        "whale",
        outfit_id="lora_gothic",
        available_adapters=[
            {
                "id": "whale_gothic",
                "compatible": True,
                "default_scale": 0.85,
                "supports_reference_image": True,
                "trigger_words": ["lace", "whale_mature"],
            }
        ],
    )
    assert bound_both["effective_mode"] == "lora_plus_reference"
    assert bound_both["adapters"] == [{"id": "whale_gothic", "scale": 1.1}]
    assert bound_both["include_reference"] is True
    assert bound_both["trigger_words"] == ["gothic_dress", "lace", "whale_mature"]
    assert bound_both["fallback_reason"] is None

    # 4. Adapter with supports_reference_image=False in auto mode omits reference -> lora_only.
    bound_no_ref = svc.resolve_visual_binding(
        "whale",
        outfit_id="lora_gothic",
        available_adapters=[
            {
                "id": "whale_gothic",
                "compatible": True,
                "supports_reference_image": False,
            }
        ],
    )
    assert bound_no_ref["effective_mode"] == "lora_only"
    assert bound_no_ref["include_reference"] is False
    assert bound_no_ref["adapters"] == [{"id": "whale_gothic", "scale": 1.1}]

    # 5. Explicit lora_only omits reference even when gateway supports reference image.
    svc.update_outfit("whale", "lora_gothic", OutfitUpdateRequest(reference_mode="lora_only"))
    bound_explicit_lora = svc.resolve_visual_binding(
        "whale",
        outfit_id="lora_gothic",
        available_adapters=[{"id": "whale_gothic", "compatible": True, "supports_reference_image": True}],
    )
    assert bound_explicit_lora["effective_mode"] == "lora_only"
    assert bound_explicit_lora["include_reference"] is False

    # 6. Clearing adapter_id falls back cleanly to reference_only with no fallback_reason.
    cleared = svc.update_outfit(
        "whale",
        "lora_gothic",
        OutfitUpdateRequest(adapter_id=None, adapter_scale=None, reference_mode="auto"),
    )
    assert cleared["adapter_id"] is None
    assert cleared["adapter_scale"] is None
    plain_bind = svc.resolve_visual_binding(
        "whale",
        outfit_id="lora_gothic",
        available_adapters=[{"id": "whale_gothic", "compatible": True}],
    )
    assert plain_bind["effective_mode"] == "reference_only"
    assert plain_bind["adapters"] == []
    assert plain_bind["fallback_reason"] is None
