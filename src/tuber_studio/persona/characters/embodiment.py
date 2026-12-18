"""Character embodiment state (form + wardrobe outfits), private references, and visual anchors."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import re
import time
from collections.abc import Mapping, Sequence
from typing import Any, Literal
from urllib.parse import quote
from uuid import uuid4

from PIL import Image, ImageOps
from pydantic import Field, StrictBool, field_validator

from ...core.config import atomic_bytes
from ...core.models import StrictModel
from ...infra.media.creative_space import budget
from . import references

FormVariant = Literal["q", "mature"]
OutfitFormScope = Literal["q", "mature", "both"]
ReferenceMode = Literal["auto", "reference_only", "lora_only", "lora_plus_reference"]

PERSONA_VISUAL_SELF_ANCHOR_KEY = "persona_visual_self_anchor_enabled"
DEFAULT_VISUAL_SELF_ANCHOR_ENABLED = True

EMBODIMENT_REFERENCE_PREFIX = "/api/v1/persona/embodiment"
_OUTFIT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_ADAPTER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_FORM_LABELS: dict[str, str] = {
    "q": "Q版形态",
    "mature": "成女形态",
}

_WHALE_MATURE_GUIDANCE = (
    "Use the mature reference: each view depicts the same woman. Match her face, proportions, "
    "outfit and fin ears. When showing her lower body, draw two human legs, each ending in its "
    "own navy Mary Jane. A separate blue whale tail grows from the back of her pelvis behind "
    "the skirt and ends in two broad horizontal flukes. Stage the pose so each calf and the tail "
    "have a distinct contour with visible space between them. Keep the requested framing. "
    "Draw one scene without sheet panels, labels or duplicate views."
)

_VISUAL_ANCHOR_CAPTION = "[当前自身形象参考图：仅供视觉对齐，日常话题无需主动提及外貌]"


def _validate_wardrobe_upload(raw: bytes) -> None:
    try:
        references._validate_upload(raw)
    except AttributeError:
        # Pillow's JpegImageFile has no n_frames attribute in references._validate_upload.
        try:
            with Image.open(io.BytesIO(raw), formats=("JPEG",)) as picture:
                if picture.width * picture.height > 8_000_000 or getattr(picture, "n_frames", 1) != 1:
                    raise ValueError("请选择不超过 800 万像素的单张 PNG 或 JPEG")
                picture.verify()
            with Image.open(io.BytesIO(raw), formats=("JPEG",)) as picture:
                picture.load()
        except (OSError, SyntaxError, Image.DecompressionBombError):
            raise ValueError("无法读取完整的 PNG 或 JPEG 参考图") from None


class EmbodimentStatePatch(StrictModel):
    """Validated patch for active character embodiment form and/or outfit."""

    active_form: FormVariant | None = None
    active_outfit_id: str | None = Field(default=None, min_length=1, max_length=64)

    @field_validator("active_outfit_id")
    @classmethod
    def _clean_outfit_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("服装造型 ID 不能为空")
        return cleaned


def _clean_adapter_id(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if not _ADAPTER_ID_RE.fullmatch(cleaned):
        raise ValueError("LoRA 适配器 ID 格式无效")
    return cleaned


def _split_trigger_words(raw: Any) -> list[str]:
    if not raw:
        return []
    tokens = re.split(r"[,，\n]+", str(raw)) if isinstance(raw, str) else [str(item) for item in raw]
    cleaned: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        part = token.strip()
        if part and part.casefold() not in seen:
            seen.add(part.casefold())
            cleaned.append(part)
    return cleaned


class OutfitCreateRequest(StrictModel):
    """Validated creation request for a custom character wardrobe outfit."""

    outfit_id: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    name: str = Field(min_length=1, max_length=60)
    form_variant: OutfitFormScope = "both"
    description: str = Field(min_length=1, max_length=400)
    visual_guidance: str = Field(default="", max_length=1200)
    adapter_id: str | None = Field(default=None, max_length=120)
    adapter_scale: float | None = Field(default=None, gt=0.0, le=1.5)
    trigger_words: str = Field(default="", max_length=400)
    reference_mode: ReferenceMode = "auto"

    @field_validator("name", "description")
    @classmethod
    def _require_non_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("名称与外观描述不能为空")
        return cleaned

    @field_validator("visual_guidance", "trigger_words")
    @classmethod
    def _strip_guidance(cls, value: str) -> str:
        return value.strip()

    @field_validator("adapter_id")
    @classmethod
    def _validate_adapter_id(cls, value: str | None) -> str | None:
        return _clean_adapter_id(value)


class OutfitUpdateRequest(StrictModel):
    """Validated partial update request for an existing wardrobe outfit."""

    name: str | None = Field(default=None, min_length=1, max_length=60)
    form_variant: OutfitFormScope | None = None
    description: str | None = Field(default=None, min_length=1, max_length=400)
    visual_guidance: str | None = Field(default=None, max_length=1200)
    adapter_id: str | None = Field(default=None, max_length=120)
    adapter_scale: float | None = Field(default=None, gt=0.0, le=1.5)
    trigger_words: str | None = Field(default=None, max_length=400)
    reference_mode: ReferenceMode | None = None

    @field_validator("name", "description")
    @classmethod
    def _clean_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("名称与外观描述不能为空")
        return cleaned

    @field_validator("visual_guidance", "trigger_words")
    @classmethod
    def _clean_optional_guidance(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None

    @field_validator("adapter_id")
    @classmethod
    def _validate_optional_adapter_id(cls, value: str | None) -> str | None:
        return _clean_adapter_id(value)


class VisualSelfAnchorSettings(StrictModel):
    """Control-plane model for toggling base visual self-anchor injection in owner chat."""

    enabled: StrictBool = True


def visual_self_anchor_enabled(store: Any) -> bool:
    """Return persistent visual self-anchor flag from store, defaulting to False."""
    if store is None or not callable(getattr(store, "get", None)):
        return DEFAULT_VISUAL_SELF_ANCHOR_ENABLED
    raw = store.get(PERSONA_VISUAL_SELF_ANCHOR_KEY, DEFAULT_VISUAL_SELF_ANCHOR_ENABLED)
    return raw if type(raw) is bool else DEFAULT_VISUAL_SELF_ANCHOR_ENABLED


def save_visual_self_anchor_enabled(store: Any, enabled: bool) -> dict[str, bool]:
    """Validate and persist the visual self-anchor flag into store KV."""
    validated = VisualSelfAnchorSettings(enabled=enabled)
    if store is None or not callable(getattr(store, "set", None)):
        raise ValueError("当前存储不支持保存视觉自锚开关")
    store.set(PERSONA_VISUAL_SELF_ANCHOR_KEY, bool(validated.enabled))
    return {"enabled": bool(validated.enabled)}


def _clean_single_line(text: Any) -> str:
    if not isinstance(text, str):
        return ""
    return " ".join(text.split())


def _extract_physical_traits(character: dict[str, Any]) -> dict[str, str]:
    core = character.get("core") if isinstance(character.get("core"), dict) else {}
    appearance = core.get("appearance")
    if isinstance(appearance, dict):
        traits: dict[str, str] = {}
        for key, value in appearance.items():
            k = str(key or "").strip()
            v = _clean_single_line(value if isinstance(value, str) else str(value or ""))
            if k and v:
                traits[k] = v
        return traits
    if isinstance(appearance, str):
        cleaned = _clean_single_line(appearance)
        return {"summary": cleaned} if cleaned else {}
    if isinstance(appearance, (list, tuple)):
        parts = [_clean_single_line(str(item or "")) for item in appearance]
        joined = "；".join(p for p in parts if p)
        return {"summary": joined} if joined else {}
    return {}


def _derive_appearance_description(character: dict[str, Any]) -> str:
    traits = _extract_physical_traits(character)
    if not traits:
        return "角色默认日常造型"
    if list(traits.keys()) == ["summary"]:
        text = traits["summary"]
    else:
        text = "；".join(traits.values())
    cleaned = text.strip()
    if not cleaned:
        return "角色默认日常造型"
    return cleaned[:400]


def _builtin_seed_specs(character_id: str, character: dict[str, Any]) -> tuple[list[dict[str, Any]], str, str]:
    if character_id == "whale":
        outfits = [
            {
                "outfit_id": "default_q_maid",
                "name": "深蓝女仆装",
                "form_variant": "q",
                "description": "深蓝女仆装搭配白色鲸鱼围裙，利落灵动的 Q 版日常造型。",
                "visual_guidance": "",
                "is_builtin": 1,
            },
            {
                "outfit_id": "default_mature_outfit",
                "name": "成女常服与玛丽珍鞋",
                "form_variant": "mature",
                "description": "蓝紫渐层长发与鳍耳，深蓝连衣裙搭配深蓝玛丽珍鞋，身后有独立展开的蓝鲸尾。",
                "visual_guidance": _WHALE_MATURE_GUIDANCE,
                "is_builtin": 1,
            },
        ]
        return outfits, "q", "default_q_maid"

    outfits = [
        {
            "outfit_id": "default_outfit",
            "name": "默认形象",
            "form_variant": "both",
            "description": _derive_appearance_description(character),
            "visual_guidance": "",
            "is_builtin": 1,
        }
    ]
    return outfits, "q", "default_outfit"


def _select_compatible_outfit(
    outfits: list[dict[str, Any]],
    target_form: FormVariant,
    *,
    prefer_builtin: bool = True,
) -> dict[str, Any] | None:
    if prefer_builtin:
        for row in outfits:
            if row.get("is_builtin") and row.get("form_variant") == target_form:
                return row
        for row in outfits:
            if row.get("is_builtin") and row.get("form_variant") == "both":
                return row
    for row in outfits:
        if row.get("form_variant") == target_form:
            return row
    for row in outfits:
        if row.get("form_variant") == "both":
            return row
    return None


class EmbodimentService:
    """SQLite-backed character form & wardrobe state without touching character card versions."""

    def __init__(self, settings: Any, store: Any) -> None:
        self.settings = settings
        self.store = store
        self._mirror_cache: dict[tuple[str, int], str] = {}
        self._anchor_cache: dict[tuple[str, str, str, str, int], list[dict[str, Any]]] = {}
        self._ensure_tables()

    def _db_lock(self):
        return getattr(self.store, "_lock", contextlib.nullcontext())

    def _ensure_tables(self) -> None:
        if self.store is None or getattr(self.store, "db", None) is None:
            return
        with self._db_lock(), self.store.db:
            self.store.db.executescript(
                """
                CREATE TABLE IF NOT EXISTS character_outfits(
                    character_id TEXT NOT NULL,
                    outfit_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    form_variant TEXT NOT NULL,
                    description TEXT NOT NULL,
                    visual_guidance TEXT NOT NULL DEFAULT '',
                    reference_sha256 TEXT,
                    adapter_id TEXT,
                    adapter_scale REAL,
                    trigger_words TEXT NOT NULL DEFAULT '',
                    reference_mode TEXT NOT NULL DEFAULT 'auto',
                    is_builtin INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY(character_id, outfit_id)
                );
                CREATE INDEX IF NOT EXISTS character_outfits_char_idx
                    ON character_outfits(character_id, is_builtin DESC, created_at ASC, outfit_id ASC);
                CREATE TABLE IF NOT EXISTS character_embodiment_state(
                    character_id TEXT PRIMARY KEY,
                    active_form TEXT NOT NULL,
                    active_outfit_id TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            cols = {row["name"] for row in self.store.all("PRAGMA table_info(character_outfits)")}
            for col_name, col_def in (
                ("adapter_id", "TEXT"),
                ("adapter_scale", "REAL"),
                ("trigger_words", "TEXT NOT NULL DEFAULT ''"),
                ("reference_mode", "TEXT NOT NULL DEFAULT 'auto'"),
            ):
                if col_name not in cols:
                    self.store.db.execute(f"ALTER TABLE character_outfits ADD COLUMN {col_name} {col_def}")

    def _wardrobe_dir(self, character_id: str):
        runtime_dir = getattr(self.settings, "runtime", None)
        if runtime_dir is None:
            raise FileNotFoundError("当前角色的参考图不可用")
        role = hashlib.sha256(character_id.encode("utf-8")).hexdigest()
        return runtime_dir / "private-artifacts" / "wardrobe-references" / role

    def _outfit_rows(self, character_id: str) -> list[dict[str, Any]]:
        return self.store.all(
            "SELECT * FROM character_outfits WHERE character_id=? "
            "ORDER BY is_builtin DESC, created_at ASC, outfit_id ASC",
            (character_id,),
        )

    def _ensure_seeded(self, character_id: str) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
        character = self.store.character(character_id)
        outfits_seed, default_form, default_outfit_id = _builtin_seed_specs(character_id, character)
        now = time.time()
        with self._db_lock(), self.store.db:
            for idx, item in enumerate(outfits_seed):
                self.store.db.execute(
                    "INSERT OR IGNORE INTO character_outfits"
                    "(character_id, outfit_id, name, form_variant, description, visual_guidance, "
                    "reference_sha256, is_builtin, created_at, updated_at) "
                    "VALUES(?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)",
                    (
                        character_id,
                        item["outfit_id"],
                        item["name"],
                        item["form_variant"],
                        item["description"],
                        item["visual_guidance"],
                        item["is_builtin"],
                        now + idx * 0.001,
                        now + idx * 0.001,
                    ),
                )
            self.store.db.execute(
                "INSERT OR IGNORE INTO character_embodiment_state"
                "(character_id, active_form, active_outfit_id, updated_at) "
                "VALUES(?, ?, ?, ?)",
                (character_id, default_form, default_outfit_id, now),
            )

        outfits = self._outfit_rows(character_id)
        state = self.store.one(
            "SELECT * FROM character_embodiment_state WHERE character_id=?",
            (character_id,),
        )
        active_form: FormVariant = "mature" if state and state.get("active_form") == "mature" else "q"
        active_outfit_id = str(state["active_outfit_id"]) if state else default_outfit_id
        by_id = {row["outfit_id"]: row for row in outfits}
        active_row = by_id.get(active_outfit_id)
        if active_row is None or (
            active_row["form_variant"] in ("q", "mature") and active_row["form_variant"] != active_form
        ):
            fallback = _select_compatible_outfit(outfits, active_form) or outfits[0]
            if fallback["form_variant"] in ("q", "mature"):
                active_form = fallback["form_variant"]
            active_outfit_id = fallback["outfit_id"]
            self.store.execute(
                "INSERT OR REPLACE INTO character_embodiment_state"
                "(character_id, active_form, active_outfit_id, updated_at) VALUES(?, ?, ?, ?)",
                (character_id, active_form, active_outfit_id, time.time()),
            )
            state = {
                "character_id": character_id,
                "active_form": active_form,
                "active_outfit_id": active_outfit_id,
                "updated_at": time.time(),
            }
        return character, state, outfits

    def _resolved_form_for_outfit(self, outfit: dict[str, Any], active_form: FormVariant) -> FormVariant:
        scope = outfit.get("form_variant")
        if scope in ("q", "mature"):
            return scope  # type: ignore[return-value]
        return active_form

    def _inspect_outfit_reference(
        self,
        character_id: str,
        outfit: dict[str, Any],
        *,
        resolved_form: FormVariant,
    ) -> tuple[bool, str | None, str | None]:
        ref_sha = outfit.get("reference_sha256")
        if ref_sha and _SHA256_RE.fullmatch(str(ref_sha)):
            try:
                path = self._wardrobe_dir(character_id) / str(ref_sha)
                if path.is_file() and path.stat().st_size <= references.MAX_BYTES:
                    return True, "wardrobe", str(ref_sha)
            except FileNotFoundError:
                pass

        if getattr(self.settings, "runtime", None) is None:
            return False, None, None
        try:
            _, digest, source = references._location(self.settings, character_id, resolved_form)
            return True, source, digest
        except (FileNotFoundError, ValueError):
            return False, None, None

    def _format_outfit(
        self,
        character_id: str,
        outfit: dict[str, Any],
        *,
        active_form: FormVariant,
    ) -> dict[str, Any]:
        outfit_id = str(outfit["outfit_id"])
        resolved_form = self._resolved_form_for_outfit(outfit, active_form)
        available, source, digest = self._inspect_outfit_reference(
            character_id, outfit, resolved_form=resolved_form
        )
        if available and digest:
            preview_url: str | None = (
                f"{EMBODIMENT_REFERENCE_PREFIX}/{quote(character_id, safe='')}"
                f"/outfits/{quote(outfit_id, safe='')}/reference?sha256={digest}"
            )
            thumbnail_url: str | None = f"{preview_url}&thumbnail=true"
        else:
            preview_url = None
            thumbnail_url = None
        raw_scale = outfit.get("adapter_scale")
        return {
            "outfit_id": outfit_id,
            "name": str(outfit["name"]),
            "form_variant": str(outfit["form_variant"]),
            "description": str(outfit["description"]),
            "visual_guidance": str(outfit.get("visual_guidance") or ""),
            "adapter_id": str(outfit["adapter_id"]) if outfit.get("adapter_id") else None,
            "adapter_scale": float(raw_scale) if raw_scale is not None else None,
            "trigger_words": str(outfit.get("trigger_words") or ""),
            "reference_mode": str(outfit.get("reference_mode") or "auto"),
            "is_builtin": bool(outfit.get("is_builtin")),
            "reference_available": available,
            "reference_source": source,
            "reference_sha256": digest,
            "preview_url": preview_url,
            "thumbnail_url": thumbnail_url,
        }

    def _default_references_payload(self, character_id: str) -> dict[str, Any]:
        if getattr(self.settings, "runtime", None) is None:
            return {
                variant: {"available": False, "source": None, "sha256": None, "preview_url": None}
                for variant in references.DEFAULTS
            }
        return references.list_references_payload(self.settings, character_id)["variants"]

    def get_state(self, character_id: str) -> dict[str, Any]:
        character, state, outfits = self._ensure_seeded(character_id)
        active_form: FormVariant = "mature" if state["active_form"] == "mature" else "q"
        active_outfit_id = str(state["active_outfit_id"])
        formatted_outfits = [
            self._format_outfit(character_id, row, active_form=active_form) for row in outfits
        ]
        active_outfit = next(
            (item for item in formatted_outfits if item["outfit_id"] == active_outfit_id),
            formatted_outfits[0],
        )
        return {
            "character_id": character_id,
            "physical_traits": _extract_physical_traits(character),
            "active_form": active_form,
            "active_outfit_id": active_outfit_id,
            "active_outfit": active_outfit,
            "visual_self_anchor_enabled": visual_self_anchor_enabled(self.store),
            "default_references": self._default_references_payload(character_id),
            "outfits": formatted_outfits,
        }

    def update_state(
        self, character_id: str, patch: EmbodimentStatePatch | dict[str, Any]
    ) -> dict[str, Any]:
        parsed = patch if isinstance(patch, EmbodimentStatePatch) else EmbodimentStatePatch.model_validate(patch)
        _, state, outfits = self._ensure_seeded(character_id)
        current_form: FormVariant = "mature" if state["active_form"] == "mature" else "q"
        current_outfit_id = str(state["active_outfit_id"])
        by_id = {row["outfit_id"]: row for row in outfits}
        current_outfit = by_id[current_outfit_id]

        if parsed.active_form is None and parsed.active_outfit_id is None:
            return self.get_state(character_id)

        if parsed.active_outfit_id is not None:
            target_outfit = by_id.get(parsed.active_outfit_id)
            if target_outfit is None:
                raise ValueError("服装造型不存在")
            scope = target_outfit["form_variant"]
            if parsed.active_form is not None:
                if scope in ("q", "mature") and scope != parsed.active_form:
                    raise ValueError("所选服装造型不支持目标形态")
                next_form = parsed.active_form
            else:
                next_form = scope if scope in ("q", "mature") else current_form  # type: ignore[assignment]
            next_outfit_id = target_outfit["outfit_id"]
        else:
            assert parsed.active_form is not None
            next_form = parsed.active_form
            cur_scope = current_outfit["form_variant"]
            if cur_scope in ("q", "mature") and cur_scope != next_form:
                compatible = _select_compatible_outfit(outfits, next_form)
                if compatible is None:
                    raise ValueError("没有兼容目标形态的服装造型")
                next_outfit_id = compatible["outfit_id"]
            else:
                next_outfit_id = current_outfit_id

        self.store.execute(
            "INSERT OR REPLACE INTO character_embodiment_state"
            "(character_id, active_form, active_outfit_id, updated_at) VALUES(?, ?, ?, ?)",
            (character_id, next_form, next_outfit_id, time.time()),
        )
        return self.get_state(character_id)

    def create_outfit(
        self, character_id: str, req: OutfitCreateRequest | dict[str, Any]
    ) -> dict[str, Any]:
        parsed = req if isinstance(req, OutfitCreateRequest) else OutfitCreateRequest.model_validate(req)
        _, state, outfits = self._ensure_seeded(character_id)
        outfit_id = parsed.outfit_id or f"outfit_{uuid4().hex[:12]}"
        if not _OUTFIT_ID_RE.fullmatch(outfit_id):
            raise ValueError("服装造型 ID 格式无效")
        if any(row["outfit_id"] == outfit_id for row in outfits):
            raise ValueError("服装造型 ID 已存在")
        now = time.time()
        self.store.execute(
            "INSERT INTO character_outfits"
            "(character_id, outfit_id, name, form_variant, description, visual_guidance, "
            "reference_sha256, adapter_id, adapter_scale, trigger_words, reference_mode, "
            "is_builtin, created_at, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, 0, ?, ?)",
            (
                character_id,
                outfit_id,
                parsed.name,
                parsed.form_variant,
                parsed.description,
                parsed.visual_guidance,
                parsed.adapter_id,
                parsed.adapter_scale,
                parsed.trigger_words,
                parsed.reference_mode,
                now,
                now,
            ),
        )
        created = self.store.one(
            "SELECT * FROM character_outfits WHERE character_id=? AND outfit_id=?",
            (character_id, outfit_id),
        )
        active_form: FormVariant = "mature" if state["active_form"] == "mature" else "q"
        assert created is not None
        return self._format_outfit(character_id, created, active_form=active_form)

    def update_outfit(
        self,
        character_id: str,
        outfit_id: str,
        patch: OutfitUpdateRequest | dict[str, Any],
    ) -> dict[str, Any]:
        parsed = patch if isinstance(patch, OutfitUpdateRequest) else OutfitUpdateRequest.model_validate(patch)
        _, state, outfits = self._ensure_seeded(character_id)
        existing = next((row for row in outfits if row["outfit_id"] == outfit_id), None)
        if existing is None:
            raise ValueError("服装造型不存在")

        changes = parsed.model_dump(exclude_unset=True)
        if existing["is_builtin"] and "form_variant" in changes and changes["form_variant"] is not None:
            if changes["form_variant"] != existing["form_variant"]:
                raise ValueError("内置默认造型的适用形态不可更改")

        new_name = parsed.name if parsed.name is not None else existing["name"]
        new_form = parsed.form_variant if parsed.form_variant is not None else existing["form_variant"]
        new_desc = parsed.description if parsed.description is not None else existing["description"]
        new_guidance = (
            parsed.visual_guidance if parsed.visual_guidance is not None else existing["visual_guidance"]
        )
        new_adapter_id = changes["adapter_id"] if "adapter_id" in changes else existing.get("adapter_id")
        new_adapter_scale = changes["adapter_scale"] if "adapter_scale" in changes else existing.get("adapter_scale")
        new_trigger_words = (
            parsed.trigger_words if parsed.trigger_words is not None else str(existing.get("trigger_words") or "")
        )
        new_ref_mode = (
            parsed.reference_mode if parsed.reference_mode is not None else str(existing.get("reference_mode") or "auto")
        )
        now = time.time()
        self.store.execute(
            "UPDATE character_outfits SET name=?, form_variant=?, description=?, visual_guidance=?, "
            "adapter_id=?, adapter_scale=?, trigger_words=?, reference_mode=?, updated_at=? "
            "WHERE character_id=? AND outfit_id=?",
            (
                new_name,
                new_form,
                new_desc,
                new_guidance,
                new_adapter_id,
                new_adapter_scale,
                new_trigger_words,
                new_ref_mode,
                now,
                character_id,
                outfit_id,
            ),
        )

        active_form: FormVariant = "mature" if state["active_form"] == "mature" else "q"
        if (
            state["active_outfit_id"] == outfit_id
            and new_form in ("q", "mature")
            and new_form != active_form
        ):
            active_form = new_form  # type: ignore[assignment]
            self.store.execute(
                "UPDATE character_embodiment_state SET active_form=?, updated_at=? WHERE character_id=?",
                (active_form, now, character_id),
            )

        updated = self.store.one(
            "SELECT * FROM character_outfits WHERE character_id=? AND outfit_id=?",
            (character_id, outfit_id),
        )
        assert updated is not None
        return self._format_outfit(character_id, updated, active_form=active_form)

    def delete_outfit(self, character_id: str, outfit_id: str) -> dict[str, Any]:
        _, state, outfits = self._ensure_seeded(character_id)
        target = next((row for row in outfits if row["outfit_id"] == outfit_id), None)
        if target is None:
            raise ValueError("服装造型不存在")
        if target["is_builtin"]:
            raise ValueError("内置默认造型不可删除")

        active_form: FormVariant = "mature" if state["active_form"] == "mature" else "q"
        remaining = [row for row in outfits if row["outfit_id"] != outfit_id]
        with self._db_lock(), self.store.db:
            if state["active_outfit_id"] == outfit_id:
                fallback = _select_compatible_outfit(remaining, active_form, prefer_builtin=True)
                if fallback is None:
                    fallback = remaining[0]
                next_form = (
                    fallback["form_variant"]
                    if fallback["form_variant"] in ("q", "mature")
                    else active_form
                )
                self.store.db.execute(
                    "UPDATE character_embodiment_state SET active_form=?, active_outfit_id=?, updated_at=? "
                    "WHERE character_id=?",
                    (next_form, fallback["outfit_id"], time.time(), character_id),
                )
            self.store.db.execute(
                "DELETE FROM character_outfits WHERE character_id=? AND outfit_id=?",
                (character_id, outfit_id),
            )
        return self.get_state(character_id)

    def set_outfit_reference(
        self, character_id: str, outfit_id: str, data: bytes | bytearray
    ) -> dict[str, Any]:
        _, state, outfits = self._ensure_seeded(character_id)
        existing = next((row for row in outfits if row["outfit_id"] == outfit_id), None)
        if existing is None:
            raise ValueError("服装造型不存在")
        raw = bytes(data)
        if not raw or len(raw) > references.MAX_BYTES:
            raise ValueError("参考图须为不超过 4 MiB 的非空 PNG 或 JPEG 图片")
        _validate_wardrobe_upload(raw)
        digest = hashlib.sha256(raw).hexdigest()
        folder = self._wardrobe_dir(character_id)
        with budget(self.store, len(raw), purpose="artwork:wardrobe"):
            atomic_bytes(folder / digest, raw, private=True)
        self.store.execute(
            "UPDATE character_outfits SET reference_sha256=?, updated_at=? WHERE character_id=? AND outfit_id=?",
            (digest, time.time(), character_id, outfit_id),
        )
        updated = self.store.one(
            "SELECT * FROM character_outfits WHERE character_id=? AND outfit_id=?",
            (character_id, outfit_id),
        )
        active_form: FormVariant = "mature" if state["active_form"] == "mature" else "q"
        assert updated is not None
        return self._format_outfit(character_id, updated, active_form=active_form)

    def clear_outfit_reference(self, character_id: str, outfit_id: str) -> dict[str, Any]:
        _, state, outfits = self._ensure_seeded(character_id)
        existing = next((row for row in outfits if row["outfit_id"] == outfit_id), None)
        if existing is None:
            raise ValueError("服装造型不存在")
        self.store.execute(
            "UPDATE character_outfits SET reference_sha256=NULL, updated_at=? WHERE character_id=? AND outfit_id=?",
            (time.time(), character_id, outfit_id),
        )
        updated = self.store.one(
            "SELECT * FROM character_outfits WHERE character_id=? AND outfit_id=?",
            (character_id, outfit_id),
        )
        active_form: FormVariant = "mature" if state["active_form"] == "mature" else "q"
        assert updated is not None
        return self._format_outfit(character_id, updated, active_form=active_form)

    def _select_outfit_row(
        self,
        outfits: list[dict[str, Any]],
        active_outfit_id: str,
        *,
        outfit_id: str | None = None,
        form: FormVariant | None = None,
    ) -> dict[str, Any]:
        by_id = {row["outfit_id"]: row for row in outfits}
        if outfit_id is not None:
            outfit = by_id.get(outfit_id)
            if outfit is None:
                raise ValueError("服装造型不存在")
            return outfit
        active_row = by_id[active_outfit_id]
        if form is not None and active_row["form_variant"] not in (form, "both"):
            return _select_compatible_outfit(outfits, form) or active_row
        return active_row

    def resolve_outfit_reference(
        self, character_id: str, outfit_id: str | None = None, *, form: FormVariant | None = None, sha256: str | None = None,
    ) -> references.Reference:
        if form is not None and form not in ("q", "mature"):
            raise ValueError("未知的参考图形态版本")
        if sha256 is not None and not _SHA256_RE.fullmatch(sha256):
            raise ValueError("参考图版本无效")
        _, state, outfits = self._ensure_seeded(character_id)
        active_form: FormVariant = "mature" if state["active_form"] == "mature" else "q"
        outfit = self._select_outfit_row(outfits, str(state["active_outfit_id"]), outfit_id=outfit_id, form=form)
        resolved_form: FormVariant = form if form is not None else self._resolved_form_for_outfit(outfit, active_form)

        target_sha = sha256 if sha256 is not None else outfit.get("reference_sha256")
        if target_sha and _SHA256_RE.fullmatch(str(target_sha)):
            try:
                wardrobe_path = self._wardrobe_dir(character_id) / str(target_sha)
            except FileNotFoundError:
                wardrobe_path = None
            if wardrobe_path is not None and wardrobe_path.is_file():
                with wardrobe_path.open("rb") as handle:
                    data = handle.read(references.MAX_BYTES + 1)
                if len(data) > references.MAX_BYTES or hashlib.sha256(data).hexdigest() != target_sha:
                    raise ValueError("参考图内容与选定版本不符")
                return references.Reference(data, str(target_sha), source="wardrobe")

        if getattr(self.settings, "runtime", None) is None:
            raise FileNotFoundError("当前角色的参考图不可用")
        return references.resolve_reference(self.settings, character_id, resolved_form, sha256=sha256)

    def read_outfit_reference(
        self,
        character_id: str,
        outfit_id: str | None = None,
        *,
        form: FormVariant | None = None,
        sha256: str | None = None,
        thumbnail: bool = False,
    ) -> dict[str, Any]:
        ref = self.resolve_outfit_reference(character_id, outfit_id, form=form, sha256=sha256)
        if thumbnail:
            content = references.render_reference_thumbnail(ref.data)
            mime_type = "image/png"
        else:
            content = ref.data
            mime_type = "image/png" if ref.data.startswith(b"\x89PNG") else "image/jpeg"
        return {
            "content": content,
            "mime_type": mime_type,
            "sha256": ref.sha256,
            "source": ref.source,
        }

    def _resized_png_data_uri(self, data: bytes, digest: str, max_edge: int) -> str:
        edge = max(32, int(max_edge))
        cache_key = (digest, edge)
        cached = self._mirror_cache.get(cache_key)
        if cached is not None:
            return cached
        with Image.open(io.BytesIO(data), formats=("JPEG", "PNG")) as picture:
            transposed = ImageOps.exif_transpose(picture)
            transposed.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            has_alpha = transposed.mode in ("RGBA", "LA") or (
                transposed.mode == "P" and "transparency" in transposed.info
            )
            converted = transposed.convert("RGBA" if has_alpha else "RGB")
            out = io.BytesIO()
            converted.save(out, "PNG")
        encoded = base64.b64encode(out.getvalue()).decode("ascii")
        uri = f"data:image/png;base64,{encoded}"
        self._mirror_cache[cache_key] = uri
        return uri

    def build_mirror_snapshot(
        self, character_id: str, *, form: Literal["active", "q", "mature"] = "active", include_image: bool = True, max_edge: int = 512,
    ) -> dict[str, Any]:
        if form not in ("active", "q", "mature"):
            raise ValueError("未知的形象查询形态")
        character, state, outfits = self._ensure_seeded(character_id)
        active_form: FormVariant = "mature" if state["active_form"] == "mature" else "q"
        resolved_form: FormVariant = active_form if form == "active" else form  # type: ignore[assignment]
        selected_row = self._select_outfit_row(outfits, str(state["active_outfit_id"]), form=resolved_form)
        formatted_outfits = [self._format_outfit(character_id, row, active_form=resolved_form) for row in outfits]
        selected_outfit = next((item for item in formatted_outfits if item["outfit_id"] == selected_row["outfit_id"]), formatted_outfits[0])
        image_data_uri: str | None = None
        if include_image:
            try:
                ref = self.resolve_outfit_reference(character_id, selected_outfit["outfit_id"], form=resolved_form)
                image_data_uri = self._resized_png_data_uri(ref.data, ref.sha256, max_edge)
            except FileNotFoundError:
                image_data_uri = None
        character_name = str(character.get("name") or character.get("display_name") or "").strip() or character_id
        return {
            "character_id": character_id,
            "character_name": character_name,
            "physical_traits": _extract_physical_traits(character),
            "active_form": resolved_form,
            "active_form_label": _FORM_LABELS[resolved_form],
            "active_outfit": selected_outfit,
            "available_outfits": [
                {k: item[k] for k in ("outfit_id", "name", "form_variant", "description", "is_builtin", "reference_available")}
                for item in formatted_outfits
            ],
            "image_data_uri": image_data_uri,
        }

    def build_visual_anchor_block(
        self, character_id: str, *, max_edge: int = 224
    ) -> list[dict[str, Any]]:
        _, state, _ = self._ensure_seeded(character_id)
        active_form: FormVariant = "mature" if state["active_form"] == "mature" else "q"
        active_outfit_id = str(state["active_outfit_id"])
        edge = max(32, int(max_edge))
        try:
            ref = self.resolve_outfit_reference(
                character_id, active_outfit_id, form=active_form
            )
        except FileNotFoundError:
            return []

        cache_key = (character_id, active_form, active_outfit_id, ref.sha256, edge)
        cached = self._anchor_cache.get(cache_key)
        if cached is not None:
            return [dict(part) for part in cached]

        uri = self._resized_png_data_uri(ref.data, ref.sha256, edge)
        parts: list[dict[str, Any]] = [
            {"type": "text", "text": _VISUAL_ANCHOR_CAPTION},
            {"type": "image_url", "image_url": {"url": uri}},
        ]
        self._anchor_cache[cache_key] = parts
        return [dict(part) for part in parts]

    def resolve_visual_binding(
        self, character_id: str, *, form: FormVariant | None = None, outfit_id: str | None = None,
        available_adapters: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        """Resolve effective LoRA adapter + reference-image binding with transparent reference fallback."""
        if form is not None and form not in ("q", "mature"):
            raise ValueError("未知的视觉绑定形态版本")
        _, state, outfits = self._ensure_seeded(character_id)
        active_form: FormVariant = "mature" if state["active_form"] == "mature" else "q"
        outfit = self._select_outfit_row(outfits, str(state["active_outfit_id"]), outfit_id=outfit_id, form=form)
        resolved_form: FormVariant = form if form is not None else self._resolved_form_for_outfit(outfit, active_form)
        ref_available, ref_source, ref_sha = self._inspect_outfit_reference(
            character_id, outfit, resolved_form=resolved_form
        )
        adapter_id = str(outfit.get("adapter_id") or "").strip() or None
        configured_mode = str(outfit.get("reference_mode") or "auto")
        adapter_map = {
            str(item["id"]): item
            for item in available_adapters
            if isinstance(item, Mapping) and item.get("id")
        }
        matched = adapter_map.get(adapter_id) if adapter_id else None
        is_compatible = bool(matched and matched.get("compatible", True))

        if adapter_id and matched is not None and is_compatible and configured_mode != "reference_only":
            raw_scale = outfit.get("adapter_scale")
            scale = float(raw_scale if raw_scale is not None else matched.get("default_scale", 0.85))
            scale = min(1.5, max(0.05, scale))
            triggers = _split_trigger_words(outfit.get("trigger_words"))
            for tw in _split_trigger_words(matched.get("trigger_words")):
                if tw.casefold() not in {existing.casefold() for existing in triggers}:
                    triggers.append(tw)
            supports_ref = bool(matched.get("supports_reference_image", True))
            if configured_mode == "lora_only":
                include_ref = False
                effective_mode: ReferenceMode = "lora_only"
            else:
                include_ref = bool(supports_ref and ref_available)
                effective_mode = "lora_plus_reference" if include_ref else "lora_only"
            adapters = [{"id": adapter_id, "scale": scale}]
            fallback_reason = None
        else:
            adapters = []
            triggers = []
            include_ref = ref_available
            effective_mode = "reference_only"
            if not adapter_id or configured_mode == "reference_only":
                fallback_reason = None
            elif matched is not None:
                fallback_reason = "adapter_incompatible"
            else:
                fallback_reason = "adapter_unavailable"

        return {
            "character_id": character_id,
            "form": resolved_form,
            "outfit_id": str(outfit["outfit_id"]),
            "outfit_name": str(outfit["name"]),
            "visual_guidance": str(outfit.get("visual_guidance") or ""),
            "configured_adapter_id": adapter_id,
            "configured_reference_mode": configured_mode,
            "effective_mode": effective_mode,
            "adapters": adapters,
            "trigger_words": triggers,
            "include_reference": include_ref,
            "reference_available": ref_available,
            "reference_source": ref_source if include_ref else None,
            "reference_sha256": ref_sha if include_ref else None,
            "fallback_reason": fallback_reason,
        }


__all__ = [
    "DEFAULT_VISUAL_SELF_ANCHOR_ENABLED",
    "EMBODIMENT_REFERENCE_PREFIX",
    "EmbodimentService",
    "EmbodimentStatePatch",
    "FormVariant",
    "OutfitCreateRequest",
    "OutfitFormScope",
    "OutfitUpdateRequest",
    "PERSONA_VISUAL_SELF_ANCHOR_KEY",
    "ReferenceMode",
    "VisualSelfAnchorSettings",
    "save_visual_self_anchor_enabled",
    "visual_self_anchor_enabled",
]
