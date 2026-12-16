"""SQLite-backed persona session overrides, state readers, and public memory sanitization."""

from __future__ import annotations

import contextlib
import json
import re
import time
from collections.abc import Sequence
from copy import deepcopy
from typing import Any, Literal

from pydantic import ValidationError

from ..core.control_plane import expand_dotted_dict, flatten_dotted_dict
from ..core.store import dump
from .characters.embodiment import EmbodimentService, EmbodimentStatePatch
from .characters.performance import Performance, performance
from .memory.daily.models import contains_memory_credential
from .runtime.bootstrap import DEFAULT_OBSERVER_ENABLED, OBSERVER_ENABLED_STORE_KEY, read_observer_enabled
from .runtime.models import normalize_scene_mode

PERSONA_SCENE_MODE_KEY = "persona_scene_mode"
PERSONA_ALWAYS_ON_ACTIVITY_ENABLED_KEY = "persona_always_on_activity_enabled"
DEFAULT_ALWAYS_ON_ACTIVITY_ENABLED = True
PERSONA_MEMORY_DREAMING_ENABLED_KEY = "persona_memory_dreaming_enabled"
DEFAULT_MEMORY_DREAMING_ENABLED = True
PERSONA_FICTIONAL_LIFE_ENABLED_KEY = "persona_fictional_life_enabled"
PERSONA_OBSERVER_ENABLED_KEY = OBSERVER_ENABLED_STORE_KEY

VALID_SCENE_MODES: tuple[str, ...] = ("chat", "game", "radio", "work")
SceneMode = Literal["chat", "game", "radio", "work"]
DEFAULT_SCENE_MODE: SceneMode = "chat"
SCENE_MODE_LABELS: dict[str, str] = {
    "chat": "闲聊",
    "game": "开黑",
    "radio": "深夜电台",
    "work": "协作干活",
}
LEGACY_SCENE_MODE_ALIASES: dict[str, SceneMode] = {
    "daily": "chat",
    "casual": "chat",
    "gaming": "game",
}
_VALID_OR_LEGACY_SCENE_MODES = frozenset(VALID_SCENE_MODES) | frozenset(LEGACY_SCENE_MODE_ALIASES)


def canonicalize_scene_mode(raw: Any) -> SceneMode:
    """Validate and normalize canonical or legacy scene_mode values into ('chat', 'game', 'radio', 'work')."""
    cleaned = str(raw or "").strip().lower()
    if cleaned not in _VALID_OR_LEGACY_SCENE_MODES:
        raise ValueError(f"scene_mode 仅支持 {', '.join(VALID_SCENE_MODES)}")
    return normalize_scene_mode(cleaned)

_ACTIVE_OVERRIDE_ROW_ID = "active"
_ALLOWED_SESSION_OVERRIDE_KEYS = frozenset(
    {"scene_mode", "pets.enabled", "embodiment.active_form", "embodiment.active_outfit_id"}
)

_PRIVATE_LOCATION_RE = re.compile(
    r"(?i)(?:[a-z][a-z0-9+.-]*://|www\.|[a-z]:[\\/]|\\\\|"
    r"(?:^|\s)/(?:[\w.-]+/)+|[\w.+-]+@[\w.-]+\.[a-z]{2,}|"
    r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b|(?:账号|用户\s*ID|UID)\s*[:：]?\s*\d{4,})"
)
_SUPPLIED_NAME_RE = re.compile(
    r"(?:真实姓名|真名|姓名|名字|昵称|联系人|号主(?:名字|昵称)?)(?:是|叫|为|[：:])\s*[「『“\"']?([\w·\u4e00-\u9fff-]{1,32})"
)
_PRIVATE_STRIP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:我的|号主的|他的|她的|朋友的)?(?:真实姓名|真名|姓名|名字|昵称|联系人|号主(?:名字|昵称)?)"
        r"\s*(?:是|叫|为|[：:])\s*[「『“\"']?[\w·\u4e00-\u9fff-]{1,32}[」』”\"']?"
    ),
    re.compile(
        r"(?i)(?:B\s*站\s*UID|用户\s*ID|账号\s*ID|账号|UID|MID|QQ号?|微信号?|VX)"
        r"\s*(?:是|为|[=:：])?\s*[A-Za-z0-9_-]*\d{4,}[A-Za-z0-9_-]*"
    ),
    re.compile(r"(?i)(?:https?|ftp|ws|wss|file)://[^\s，,。；;！？!?\"'」』）)]+"),
    re.compile(r"(?i)\bwww\.[^\s，,。；;！？!?\"'」』）)]+"),
    re.compile(r"(?i)[a-z]:[\\/][^\s，,。；;！？!?\"'」』）)]+"),
    re.compile(r"\\\\[^\s，,。；;！？!?\"'」』）)]+"),
    re.compile(r"(?<!\w)/(?:[\w.-]+/)+[\w.-]*"),
    re.compile(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}"),
    re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b"),
    re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    re.compile(
        r"(?:家庭住址|具体住址|详细地址|住址|住在|手机号|电话号码|联系电话|身份证号?)"
        r"\s*(?:是|在|为|[：:])?\s*[^\s，,。；;！？!?]+"
    ),
)


def _runtime_store(runtime: Any) -> Any:
    return getattr(runtime, "store", None)


def _active_character(runtime: Any) -> dict[str, Any]:
    char = getattr(runtime, "character", None)
    if isinstance(char, dict) and char.get("id"):
        return char
    store = _runtime_store(runtime)
    if store is not None and callable(getattr(store, "character", None)):
        card = store.character()
        if callable(getattr(store, "persona_defaults", None)):
            return store.persona_defaults(card)
        return card
    return {}


def _protected_self_names(
    runtime: Any = None,
    character: dict[str, Any] | None = None,
) -> frozenset[str]:
    char = character if isinstance(character, dict) and character else _active_character(runtime)
    if not isinstance(char, dict):
        return frozenset()
    names: set[str] = set()
    for raw in (char.get("name"), char.get("display_name"), *(char.get("aliases") or ())):
        cleaned = str(raw or "").strip()
        if cleaned:
            names.add(cleaned.casefold())
    return frozenset(names)


def _runtime_private_fragments(runtime: Any) -> list[str]:
    fragments: list[str] = []
    if runtime is None:
        return fragments
    char = _active_character(runtime)
    owner = char.get("bilibili_owner")
    if isinstance(owner, dict):
        for key in ("name", "uid"):
            val = str(owner.get(key) or "").strip()
            if len(val) >= 2:
                fragments.append(val)
    account = getattr(runtime, "account", None)
    if account is not None and callable(getattr(account, "status", None)):
        with contextlib.suppress(Exception):
            status = account.status()
            if isinstance(status, dict):
                profile = status.get("profile") if isinstance(status.get("profile"), dict) else {}
                for raw in (profile.get("name"), profile.get("uname"), status.get("uid"), status.get("account_id")):
                    val = str(raw or "").strip()
                    if len(val) >= 2:
                        fragments.append(val)
    return fragments


def _ensure_overrides_table(store: Any) -> bool:
    db = getattr(store, "db", None)
    if db is None:
        return False
    with db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS persona_session_overrides(
                id TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                override_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS persona_session_overrides_active_idx
                ON persona_session_overrides(active, updated_at);
            """
        )
    return True


def _read_active_override_row(store: Any) -> dict[str, Any] | None:
    if not _ensure_overrides_table(store):
        return None
    row = store.one(
        "SELECT * FROM persona_session_overrides WHERE active=1 ORDER BY updated_at DESC LIMIT 1"
    )
    if not row:
        return None
    try:
        raw_overrides = json.loads(row.get("override_json") or "{}")
        overrides = expand_dotted_dict(raw_overrides) if isinstance(raw_overrides, dict) else {}
    except (TypeError, ValueError):
        overrides = {}
    flat = flatten_dotted_dict(overrides)
    if not flat:
        return None
    return {
        "id": row["id"],
        "scope": row["scope"],
        "active": bool(row.get("active")),
        "overrides": overrides,
        "flat_overrides": flat,
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
    }


def active_persona_overrides(store: Any) -> dict[str, Any]:
    """Return UI/API-friendly summary of active SQLite-backed persona session overrides."""
    row = _read_active_override_row(store)
    if row is None:
        return {
            "active": False,
            "scope": None,
            "overrides": {},
            "flat_overrides": {},
            "count": 0,
            "updated_at": None,
        }
    flat = row["flat_overrides"]
    return {
        "active": True,
        "scope": row["scope"],
        "overrides": deepcopy(row["overrides"]),
        "flat_overrides": deepcopy(flat),
        "count": len(flat),
        "updated_at": row["updated_at"],
    }


def clear_persona_overrides(store: Any) -> dict[str, Any]:
    """Clear active persona session overrides in SQLite and return updated summary."""
    if _ensure_overrides_table(store):
        with store.db:
            store.db.execute(
                "UPDATE persona_session_overrides SET active=0, override_json='{}', updated_at=? WHERE active=1",
                (time.time(),),
            )
    return active_persona_overrides(store)


def _validate_session_override_patch(patch: dict[str, Any]) -> dict[str, Any]:
    flat = flatten_dotted_dict(expand_dotted_dict(patch))
    cleaned: dict[str, Any] = {}
    for key, value in flat.items():
        if key not in _ALLOWED_SESSION_OVERRIDE_KEYS:
            raise ValueError(f"persona 会话覆盖不支持字段：{key}")
        if key == "scene_mode":
            cleaned[key] = canonicalize_scene_mode(value)
        elif key == "pets.enabled":
            if type(value) is not bool:
                raise ValueError("pets.enabled 必须为布尔值")
            cleaned[key] = value
        elif key == "embodiment.active_form":
            try:
                parsed = EmbodimentStatePatch(active_form=value)
            except ValidationError as exc:
                raise ValueError("embodiment.active_form 仅支持 q 或 mature") from exc
            if parsed.active_form is None:
                raise ValueError("embodiment.active_form 不能为空")
            cleaned[key] = parsed.active_form
        elif key == "embodiment.active_outfit_id":
            try:
                parsed = EmbodimentStatePatch(active_outfit_id=value)
            except ValidationError as exc:
                raise ValueError("embodiment.active_outfit_id 须为 1–64 字符的服装造型 ID") from exc
            if parsed.active_outfit_id is None:
                raise ValueError("embodiment.active_outfit_id 不能为空")
            cleaned[key] = parsed.active_outfit_id
    return cleaned


def _write_session_override(store: Any, patch: dict[str, Any]) -> dict[str, Any]:
    if not _ensure_overrides_table(store):
        raise ValueError("当前存储不支持会话覆盖持久化")
    validated = _validate_session_override_patch(patch)
    existing = _read_active_override_row(store)
    merged_flat = dict(existing["flat_overrides"]) if existing else {}
    merged_flat.update(validated)
    expanded = expand_dotted_dict(merged_flat)
    now = time.time()
    created_at = existing["created_at"] if existing else now
    with store.db:
        store.db.execute(
            "INSERT OR REPLACE INTO persona_session_overrides(id, scope, active, override_json, created_at, updated_at) "
            "VALUES(?, 'session', 1, ?, ?, ?)",
            (_ACTIVE_OVERRIDE_ROW_ID, dump(expanded), created_at, now),
        )
    return active_persona_overrides(store)


def base_scene_mode(store: Any) -> SceneMode:
    """Return persistent base scene_mode from store, normalizing legacy aliases and falling back to 'chat'."""
    if store is None or not callable(getattr(store, "get", None)):
        return DEFAULT_SCENE_MODE
    raw = store.get(PERSONA_SCENE_MODE_KEY, DEFAULT_SCENE_MODE)
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in _VALID_OR_LEGACY_SCENE_MODES:
            return normalize_scene_mode(cleaned)
    return DEFAULT_SCENE_MODE


def effective_scene_mode(store: Any) -> SceneMode:
    """Return active session override scene_mode when present, else persistent base scene_mode."""
    row = _read_active_override_row(store)
    if row is not None:
        override_val = row["flat_overrides"].get("scene_mode")
        if isinstance(override_val, str):
            cleaned = override_val.strip().lower()
            if cleaned in _VALID_OR_LEGACY_SCENE_MODES:
                return normalize_scene_mode(cleaned)
    return base_scene_mode(store)


def always_on_activity_enabled(store: Any) -> bool:
    """Return persistent always_on_activity_enabled flag from store, defaulting to True."""
    if store is None or not callable(getattr(store, "get", None)):
        return DEFAULT_ALWAYS_ON_ACTIVITY_ENABLED
    raw = store.get(PERSONA_ALWAYS_ON_ACTIVITY_ENABLED_KEY, DEFAULT_ALWAYS_ON_ACTIVITY_ENABLED)
    return bool(raw) if isinstance(raw, bool) else DEFAULT_ALWAYS_ON_ACTIVITY_ENABLED


def memory_dreaming_enabled(store: Any) -> bool:
    """Return persistent memory_dreaming_enabled flag from store, defaulting to True."""
    if store is None or not callable(getattr(store, "get", None)):
        return DEFAULT_MEMORY_DREAMING_ENABLED
    raw = store.get(PERSONA_MEMORY_DREAMING_ENABLED_KEY, DEFAULT_MEMORY_DREAMING_ENABLED)
    return bool(raw) if isinstance(raw, bool) else DEFAULT_MEMORY_DREAMING_ENABLED


def fictional_life_enabled(store: Any) -> bool:
    raw = store.get(PERSONA_FICTIONAL_LIFE_ENABLED_KEY, False) if store is not None else False
    return raw if type(raw) is bool else False


def observer_enabled(store: Any) -> bool:
    """Return persistent persona_observer_enabled flag from store, defaulting to True."""
    return read_observer_enabled(store)


def effective_performance(store: Any) -> dict[str, Any]:
    """Return performance preferences merged with active persona session overrides."""
    base = performance(store) if store is not None else Performance().model_dump()
    row = _read_active_override_row(store)
    if row is not None and "pets.enabled" in row["flat_overrides"]:
        val = row["flat_overrides"]["pets.enabled"]
        if type(val) is bool:
            base["pets_enabled"] = val
    return base


def effective_embodiment_state(
    store: Any,
    *,
    settings: Any = None,
    character_id: str | None = None,
    embodiment: EmbodimentService | None = None,
) -> dict[str, Any] | None:
    """Return embodiment state merged with active SQLite persona session overrides."""
    svc = embodiment
    if svc is None and store is not None and getattr(store, "db", None) is not None:
        svc = EmbodimentService(settings, store)
    if svc is None:
        return None
    char_id = str(
        character_id
        or (store.get("active_character") if store is not None and callable(getattr(store, "get", None)) else "")
        or ""
    ).strip()
    if not char_id:
        return None
    state = svc.get_state(char_id)
    row = _read_active_override_row(store)
    if row is None:
        return state
    flat = row["flat_overrides"]
    ov_form = flat.get("embodiment.active_form")
    ov_outfit_id = flat.get("embodiment.active_outfit_id")
    if ov_form is None and ov_outfit_id is None:
        return state

    outfits = list(state.get("outfits") or [])
    by_id = {item["outfit_id"]: item for item in outfits}
    next_form = str(ov_form if ov_form in ("q", "mature") else state["active_form"])
    next_outfit = by_id.get(str(ov_outfit_id)) if ov_outfit_id is not None else by_id.get(state["active_outfit_id"])

    if ov_outfit_id is not None and next_outfit is not None:
        if ov_form is None and next_outfit["form_variant"] in ("q", "mature"):
            next_form = next_outfit["form_variant"]
    elif next_outfit is None or (
        next_outfit["form_variant"] in ("q", "mature") and next_outfit["form_variant"] != next_form
    ):
        next_outfit = next(
            (item for item in outfits if item["is_builtin"] and item["form_variant"] == next_form),
            None,
        ) or next(
            (item for item in outfits if item["form_variant"] in (next_form, "both")),
            state["active_outfit"],
        )

    if next_outfit is None:
        next_outfit = state["active_outfit"]

    return {
        **state,
        "active_form": next_form,
        "active_outfit_id": next_outfit["outfit_id"],
        "active_outfit": next_outfit,
    }


def sanitize_public_memory_text(
    content: str,
    *,
    runtime: Any = None,
    character: dict[str, Any] | None = None,
    private_fragments: Sequence[str] = (),
) -> str:
    """Deterministically strip private fragments (names, UIDs, URLs, paths, contacts) for public memory."""
    raw = str(content or "").strip()
    if not raw:
        raise ValueError("公开记忆内容不能为空")
    if contains_memory_credential(raw):
        raise ValueError("记忆内容不能包含凭据或密钥")

    protected_names = _protected_self_names(runtime, character)
    collected: list[str] = []
    for frag in (*private_fragments, *_runtime_private_fragments(runtime), *_SUPPLIED_NAME_RE.findall(raw)):
        text = str(frag or "").strip()
        if len(text) >= 2 and text.casefold() not in protected_names and text not in collected:
            collected.append(text)

    cleaned = raw
    for pattern in _PRIVATE_STRIP_PATTERNS:
        cleaned = pattern.sub(" ", cleaned)

    for frag in sorted(collected, key=len, reverse=True):
        cleaned = re.sub(re.escape(frag), " ", cleaned, flags=re.I)

    # Clean empty brackets, doubled punctuation, and dangling connectors left after stripping.
    cleaned = re.sub(r"[（(]\s*[）)]|「\s*」|『\s*』|【\s*】|\"\s*\"|“\s*”", " ", cleaned)
    cleaned = re.sub(r"\s*[，,、：:]\s*(?=[，,。；;！？!?])", "", cleaned)
    cleaned = re.sub(r"([，,、])\1+", r"\1", cleaned)
    cleaned = re.sub(r"([。；;])\1+", r"\1", cleaned)
    cleaned = re.sub(r"^[，,、：:；;\s]+", "", cleaned)
    cleaned = re.sub(r"[，,、：:\s]+$", "", cleaned)
    cleaned = " ".join(cleaned.split()).strip()

    if contains_memory_credential(cleaned):
        raise ValueError("记忆内容不能包含凭据或密钥")
    if _PRIVATE_LOCATION_RE.search(cleaned):
        raise ValueError("去除隐私片段后仍包含不可公开的地址或标识")
    meaningful = re.sub(r"[\s，,。！？!?；;：:、（）()「」『』【】\"'·\-—…]+", "", cleaned)
    if len(meaningful) < 2:
        raise ValueError("去除隐私片段后没有可公开保存的内容")
    if len(cleaned) > 1000:
        cleaned = cleaned[:1000].rstrip()
    return cleaned


__all__ = [
    "DEFAULT_ALWAYS_ON_ACTIVITY_ENABLED",
    "DEFAULT_MEMORY_DREAMING_ENABLED",
    "DEFAULT_OBSERVER_ENABLED",
    "DEFAULT_SCENE_MODE",
    "LEGACY_SCENE_MODE_ALIASES",
    "PERSONA_ALWAYS_ON_ACTIVITY_ENABLED_KEY",
    "PERSONA_FICTIONAL_LIFE_ENABLED_KEY",
    "PERSONA_MEMORY_DREAMING_ENABLED_KEY",
    "PERSONA_OBSERVER_ENABLED_KEY",
    "PERSONA_SCENE_MODE_KEY",
    "SCENE_MODE_LABELS",
    "SceneMode",
    "VALID_SCENE_MODES",
    "active_persona_overrides",
    "always_on_activity_enabled",
    "base_scene_mode",
    "canonicalize_scene_mode",
    "clear_persona_overrides",
    "effective_embodiment_state",
    "effective_performance",
    "effective_scene_mode",
    "fictional_life_enabled",
    "memory_dreaming_enabled",
    "observer_enabled",
    "sanitize_public_memory_text",
]
