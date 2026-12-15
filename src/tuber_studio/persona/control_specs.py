"""L2 persona domain control specifications, SQLite session overrides, and execution provider."""

from __future__ import annotations

import contextlib
import inspect
import json
import re
import time
from collections.abc import Sequence
from copy import deepcopy
from typing import Any, Literal

from pydantic import StrictBool, ValidationError

from ..core.config import ROOT
from ..core.control_plane import (
    ControlDomain,
    ControlFieldSpec,
    ControlKind,
    ControlOp,
    ControlScope,
    RiskTier,
    expand_dotted_dict,
    flatten_dotted_dict,
)
from ..core.models import StrictModel, canonical_voice_id
from ..core.store import dump, editable_character
from .assets.meme_harvester import HARVESTER_CONFIG_KEY, HarvesterConfigUpdate
from .characters.embodiment import (
    DEFAULT_VISUAL_SELF_ANCHOR_ENABLED,
    PERSONA_VISUAL_SELF_ANCHOR_KEY,
    EmbodimentService,
    EmbodimentStatePatch,
    VisualSelfAnchorSettings,
    save_visual_self_anchor_enabled,
    visual_self_anchor_enabled,
)
from .characters.performance import Performance, performance, save_performance
from .memory.daily.models import contains_memory_credential
from .memory.observations import ObservationPolicy, observation_policy, save_observation_policy
from .memory.unified import UnifiedMemoryStore, delete_memory, save_memory, update_memory

PERSONA_SCENE_MODE_KEY = "persona_scene_mode"
PERSONA_ALWAYS_ON_ACTIVITY_ENABLED_KEY = "persona_always_on_activity_enabled"
DEFAULT_ALWAYS_ON_ACTIVITY_ENABLED = True
PERSONA_MEMORY_DREAMING_ENABLED_KEY = "persona_memory_dreaming_enabled"
DEFAULT_MEMORY_DREAMING_ENABLED = True
PERSONA_FICTIONAL_LIFE_ENABLED_KEY = "persona_fictional_life_enabled"


class FictionalLifeSettings(StrictModel):
    enabled: StrictBool = False
VALID_SCENE_MODES: tuple[str, ...] = ("daily", "radio", "gaming", "casual")
SceneMode = Literal["daily", "radio", "gaming", "casual"]
DEFAULT_SCENE_MODE: SceneMode = "daily"
SCENE_MODE_LABELS: dict[str, str] = {
    "daily": "日常",
    "radio": "深夜电台",
    "gaming": "开黑",
    "casual": "闲聊",
}

PERSONA_INTERNAL_ONLY_FIELDS: dict[str, str] = {
    "Performance.avatar_enabled": "Live2D/Avatar 演出总开关当前受设置页门控与媒体能力限制，不在对话控制面开放切换",
}

_ACTIVE_OVERRIDE_ROW_ID = "active"
_ALLOWED_SESSION_OVERRIDE_KEYS = frozenset(
    {"scene_mode", "pets.enabled", "embodiment.active_form", "embodiment.active_outfit_id"}
)
_PERSISTENT_ONLY: list[ControlScope] = ["persistent"]
_PERSISTENT_AND_SESSION: list[ControlScope] = ["persistent", "session"]
_SESSION_ONLY: list[ControlScope] = ["session"]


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

_HARVESTER_DEFAULT_CONFIG: dict[str, Any] = {
    "comment_harvest_enabled": True,
    "default_sync_interval_hours": 12,
    "meme_inbox_limit_mib": 512,
    "meme_inbox_max_items": 200,
}

_HARVESTER_FIELD_SCHEMAS: dict[str, dict[str, Any]] = {
    "comment_harvest_enabled": {"type": "boolean"},
    "default_sync_interval_hours": {"type": "integer", "minimum": 1, "maximum": 168},
    "meme_inbox_limit_mib": {"type": "integer", "minimum": 0, "maximum": 8192},
    "meme_inbox_max_items": {"type": "integer", "minimum": 0, "maximum": 10000},
}

_OBSERVATION_POLICY_SPECS: tuple[tuple[str, str, str, dict[str, Any]], ...] = (
    ("enabled", "观察感知总开关", "开启或关闭观察源采集与素材入账", {"type": "boolean"}),
    ("ai_feeds_enabled", "AI 官方发布源开关", "开启或关闭主流 AI 官方发布源定时巡检", {"type": "boolean"}),
    ("ai_feeds_poll_hours", "AI 发布源轮询间隔（小时）", "AI 官方发布源最小检查间隔小时数（1–168）", {"type": "integer", "minimum": 1, "maximum": 168}),
    ("system_evolution_enabled", "自身成长与演化记录开关", "开启或关闭衣橱、模型与能力升级记录", {"type": "boolean"}),
    ("own_post_followup_enabled", "自有动态评论跟进开关", "开启或关闭对已发动态和视频下新评论的跟进提醒", {"type": "boolean"}),
    ("daily_digest_illustration_enabled", "每日日报配图开关", "开启或关闭每日运营日报生成配套插画", {"type": "boolean"}),
    ("proactive_min_relevance", "主动提醒相关性阈值", "触发主动脉冲提醒所需的最低相关性分值（0.0–1.0）", {"type": "number", "minimum": 0.0, "maximum": 1.0}),
)

_MEMORY_SAVE_SCHEMA: dict[str, Any] = {
    "type": ["string", "object"],
    "properties": {
        "content": {"type": "string", "minLength": 1, "maxLength": 1000},
        "tags": {"type": "array", "items": {"type": "string", "maxLength": 40}, "maxItems": 10},
        "private_fragments": {"type": "array", "items": {"type": "string", "maxLength": 80}, "maxItems": 12},
    },
}

_MEMORY_UPDATE_SCHEMA: dict[str, Any] = {
    "type": ["string", "object"],
    "properties": {
        "memory_id": {"type": "string", "maxLength": 160},
        "match_query": {"type": "string", "maxLength": 200},
        "content": {"type": "string", "minLength": 1, "maxLength": 1000},
        "tags": {"type": "array", "items": {"type": "string", "maxLength": 40}, "maxItems": 10},
        "active": {"type": "boolean"},
        "private_fragments": {"type": "array", "items": {"type": "string", "maxLength": 80}, "maxItems": 12},
    },
}

_MEMORY_DELETE_SCHEMA: dict[str, Any] = {
    "type": ["string", "object"],
    "properties": {
        "memory_id": {"type": "string", "maxLength": 160},
        "query": {"type": "string", "maxLength": 200},
    },
}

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
            mode = str(value or "").strip()
            if mode not in VALID_SCENE_MODES:
                raise ValueError(f"scene_mode 仅支持 {', '.join(VALID_SCENE_MODES)}")
            cleaned[key] = mode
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
    """Return persistent base scene_mode from store, falling back to 'daily'."""
    if store is None or not callable(getattr(store, "get", None)):
        return DEFAULT_SCENE_MODE
    raw = store.get(PERSONA_SCENE_MODE_KEY, DEFAULT_SCENE_MODE)
    if isinstance(raw, str) and raw in VALID_SCENE_MODES:
        return raw  # type: ignore[return-value]
    return DEFAULT_SCENE_MODE


def effective_scene_mode(store: Any) -> SceneMode:
    """Return active session override scene_mode when present, else persistent base scene_mode."""
    row = _read_active_override_row(store)
    if row is not None:
        override_val = row["flat_overrides"].get("scene_mode")
        if isinstance(override_val, str) and override_val in VALID_SCENE_MODES:
            return override_val  # type: ignore[return-value]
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


def effective_performance(store: Any) -> dict[str, Any]:
    """Return performance preferences merged with active persona session overrides."""
    base = performance(store) if store is not None else Performance().model_dump()
    row = _read_active_override_row(store)
    if row is not None and "pets.enabled" in row["flat_overrides"]:
        val = row["flat_overrides"]["pets.enabled"]
        if type(val) is bool:
            base["pets_enabled"] = val
    return base


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _runtime_store(runtime: Any) -> Any:
    return getattr(runtime, "store", None)


def _embodiment_service(runtime: Any) -> EmbodimentService | None:
    svc = getattr(runtime, "embodiment", None)
    if svc is not None:
        return svc
    store = _runtime_store(runtime)
    if store is None or getattr(store, "db", None) is None:
        return None
    return EmbodimentService(getattr(runtime, "settings", None), store)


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


def _validate_voice_profile(runtime: Any, raw_voice: Any) -> str:
    voice_id = canonical_voice_id(str(raw_voice or "").strip())
    if not voice_id:
        raise ValueError("请指定有效的音色 ID")
    settings = getattr(runtime, "settings", None)
    if settings is not None:
        if callable(getattr(settings, "voice", None)):
            voice = settings.voice(voice_id)
            return str(voice.get("id") or voice_id)
        if callable(getattr(settings, "voices", None)):
            voices = settings.voices()
            match = next((v for v in voices if v.get("id") == voice_id), None)
            if match is None:
                raise ValueError("未知音色")
            if getattr(settings, "data", {}).get("commercial_mode") and not match.get("commercial_allowed", False):
                raise ValueError("商业模式不能启用未获商业授权的音色")
            return voice_id
    voices_path = ROOT / "config" / "voices.json"
    if voices_path.is_file():
        voices = json.loads(voices_path.read_text(encoding="utf-8"))
        if any(v.get("id") == voice_id for v in voices):
            return voice_id
        raise ValueError("未知音色")
    raise ValueError("无法读取可用音色列表")


def _extract_memory_payload(
    value: Any,
    params: dict[str, Any] | None = None,
    *,
    mode: Literal["save", "update", "delete"],
) -> dict[str, Any]:
    p = dict(params or {})
    if isinstance(value, str):
        data = p | ({"query": value.strip()} if mode == "delete" else {"content": value.strip()})
    elif isinstance(value, dict):
        data = p | value
    elif value is None and p:
        data = p
    else:
        raise ValueError("请提供有效的记忆操作参数")

    if mode == "delete":
        return {"memory_id": data.get("memory_id"), "query": data.get("query") or None}
    raw_content = data.get("content")
    content = str(raw_content).strip() if raw_content is not None else None
    frags = list(data.get("private_fragments") or ())
    if mode == "save":
        return {"content": content or "", "tags": list(data.get("tags") or ()), "private_fragments": frags}
    return {
        "memory_id": data.get("memory_id"),
        "match_query": data.get("match_query"),
        "content": content or None,
        "tags": data.get("tags") if "tags" in data else None,
        "active": data.get("active") if "active" in data else None,
        "private_fragments": frags,
    }


def _harvester_config(runtime: Any) -> dict[str, Any]:
    harvester = getattr(runtime, "meme_harvester", None)
    if harvester is not None and callable(getattr(harvester, "full_config", None)):
        cfg = dict(_HARVESTER_DEFAULT_CONFIG)
        cfg.update(harvester.full_config())
        return cfg
    store = _runtime_store(runtime)
    cfg = dict(_HARVESTER_DEFAULT_CONFIG)
    if store is not None and callable(getattr(store, "get", None)):
        stored = store.get(HARVESTER_CONFIG_KEY)
        if isinstance(stored, dict):
            cfg["comment_harvest_enabled"] = bool(stored.get("comment_harvest_enabled", True))
            hours = stored.get("default_sync_interval_hours")
            if type(hours) is int and 1 <= hours <= 168:
                cfg["default_sync_interval_hours"] = hours
    cache = getattr(runtime, "cache", None)
    if cache is not None and callable(getattr(cache, "policy", None)):
        policy = cache.policy()
        if isinstance(policy, dict):
            for key in ("meme_inbox_limit_mib", "meme_inbox_max_items"):
                if key in policy:
                    cfg[key] = policy[key]
    return cfg


def _custom_spec(
    target: str,
    title: str,
    value_schema: dict[str, Any],
    *,
    description: str = "",
    risk_tier: RiskTier = "T0",
    allowed_scopes: list[ControlScope] | None = None,
    kind: ControlKind = "field",
    settings_href: str = "#persona",
    model_binding: str | None = None,
) -> ControlFieldSpec:
    return ControlFieldSpec(
        domain="persona",
        target=target,
        title=title,
        description=description or title,
        value_schema=value_schema,
        risk_tier=risk_tier,
        allowed_scopes=list(allowed_scopes or _PERSISTENT_ONLY),
        kind=kind,
        settings_href=settings_href,
        read_only=False,
        model_binding=model_binding,
    )


def _build_specs() -> list[ControlFieldSpec]:
    specs: list[ControlFieldSpec] = [
        _custom_spec(
            "scene_mode",
            "对话场景模式",
            {"type": "string", "enum": list(VALID_SCENE_MODES)},
            description="切换角色对话场景语气（daily 日常 / radio 深夜电台 / gaming 开黑 / casual 闲聊）",
            allowed_scopes=_PERSISTENT_AND_SESSION,
        ),
        _custom_spec(
            "always_on_activity_enabled",
            "全天候活动状态注入开关",
            {"type": "boolean"},
            description="开启或关闭基于真实 SQLite 记录的近期活动状态快照与上下文注入",
            risk_tier="T0",
            allowed_scopes=_PERSISTENT_ONLY,
        ),
        _custom_spec(
            "memory_dreaming_enabled",
            "后台记忆整理（Dreaming）开关",
            {"type": "boolean"},
            description="开启或关闭基于已核实回执的后台长期记忆蒸馏整理",
            risk_tier="T0",
            allowed_scopes=_PERSISTENT_ONLY,
        ),
        _custom_spec("fictional_life_enabled", "角色虚构日常",
            {"type": "boolean"}, description="允许后台按时段生成角色虚构日常",
            risk_tier="T0", allowed_scopes=_PERSISTENT_ONLY,
            model_binding="FictionalLifeSettings.enabled"),
        _custom_spec(
            "embodiment.active_form",
            "角色形态",
            {"type": "string", "enum": ["q", "mature"]},
            description="切换当前角色的形态版本（q Q版 / mature 成女）",
            risk_tier="T0",
            allowed_scopes=_PERSISTENT_AND_SESSION,
            model_binding="EmbodimentStatePatch.active_form",
        ),
        _custom_spec(
            "embodiment.active_outfit_id",
            "角色服装造型",
            {"type": "string", "minLength": 1, "maxLength": 64},
            description="切换当前角色的服装造型 ID",
            risk_tier="T0",
            allowed_scopes=_PERSISTENT_AND_SESSION,
            model_binding="EmbodimentStatePatch.active_outfit_id",
        ),
        _custom_spec(
            "visual_self_anchor_enabled",
            "视觉自身形象锚点开关",
            {"type": "boolean"},
            description="开启或关闭私聊基座中的自身当前形象参考图视觉锚点注入",
            risk_tier="T0",
            allowed_scopes=_PERSISTENT_ONLY,
            model_binding="VisualSelfAnchorSettings.enabled",
        ),
        _custom_spec(
            "voice.profile",
            "角色音色方案",
            {"type": "string", "minLength": 1, "maxLength": 100},
            description="切换当前激活角色的合成音色方案",
            allowed_scopes=_PERSISTENT_ONLY,
        ),
        _custom_spec(
            "pets.enabled",
            "桌面宠物显示",
            {"type": "boolean"},
            description="显示或隐藏私聊窗口桌面宠物形象",
            allowed_scopes=_PERSISTENT_AND_SESSION,
            model_binding="Performance.pets_enabled",
        ),
        _custom_spec(
            "pets.selected_asset_id",
            "桌面宠物形象",
            {"type": ["string", "null"], "maxLength": 80},
            description="选择当前角色可用的宠物形象资源（传 null 恢复默认形象）",
            allowed_scopes=_PERSISTENT_ONLY,
        ),
        _custom_spec(
            "memory.owner.save",
            "保存私人长期记忆",
            _MEMORY_SAVE_SCHEMA,
            description="向仅号主可见的 owner 作用域写入长期记忆",
            kind="action",
            settings_href="#memory",
        ),
        _custom_spec(
            "memory.owner.update",
            "更新私人长期记忆",
            _MEMORY_UPDATE_SCHEMA,
            description="更新或修正 owner 作用域中的一条长期记忆",
            kind="action",
            settings_href="#memory",
        ),
        _custom_spec(
            "memory.owner.delete",
            "删除私人长期记忆",
            _MEMORY_DELETE_SCHEMA,
            description="删除 owner 作用域中的指定长期记忆",
            kind="action",
            settings_href="#memory",
        ),
        _custom_spec(
            "memory.public.save",
            "保存公开记忆",
            _MEMORY_SAVE_SCHEMA,
            description="经脱敏净化预览并确认后，写入对外可见的 public 作用域长期记忆",
            risk_tier="T1",
            kind="action",
            settings_href="#memory",
        ),
        _custom_spec(
            "memory.public.update",
            "更新公开记忆",
            _MEMORY_UPDATE_SCHEMA,
            description="经脱敏净化预览并确认后，更新对外可见的 public 作用域长期记忆",
            risk_tier="T1",
            kind="action",
            settings_href="#memory",
        ),
    ]

    for field_name, title, desc in (
        ("comment_harvest_enabled", "评论区表情采集开关", "开启或关闭浏览评论区时的被动表情附带采集"),
        ("default_sync_interval_hours", "表情订阅默认同步间隔（小时）", "表情订阅源自动检查更新的默认小时间隔（1–168）"),
        ("meme_inbox_limit_mib", "表情收件箱容量上限（MiB）", "表情收件箱缓存空间上限（0 表示不限）"),
        ("meme_inbox_max_items", "表情收件箱最大条目数", "表情收件箱保留待审条目数上限（0 表示不限）"),
    ):
        specs.append(
            _custom_spec(
                f"memes.harvester.{field_name}",
                title,
                _HARVESTER_FIELD_SCHEMAS[field_name],
                description=desc,
                allowed_scopes=_PERSISTENT_ONLY,
                model_binding=f"HarvesterConfigUpdate.{field_name}",
            )
        )

    for field_name, title, desc, schema in _OBSERVATION_POLICY_SPECS:
        specs.append(
            _custom_spec(
                f"observations.{field_name}",
                title,
                schema,
                description=desc,
                risk_tier="T0",
                allowed_scopes=_PERSISTENT_ONLY,
                model_binding=f"ObservationPolicy.{field_name}",
            )
        )

    specs.append(
        _custom_spec(
            "memes.sync_sources",
            "立即同步表情订阅源",
            {"type": ["string", "object", "boolean", "null"], "properties": {"source_id": {"type": "string", "minLength": 1, "maxLength": 64}}},
            description="触发全部或指定表情订阅源的即时同步并处理待入箱队列",
            kind="action",
        )
    )
    specs.append(
        _custom_spec(
            "overrides.clear",
            "清除临时人设覆盖",
            {"type": ["boolean", "null"]},
            description="清除当前人设会话临时覆盖（如临时场景模式与临时宠物显示），恢复基础设置",
            allowed_scopes=_SESSION_ONLY,
            kind="action",
        )
    )
    return specs


_SPECS: tuple[ControlFieldSpec, ...] = tuple(_build_specs())
_SPEC_BY_TARGET: dict[str, ControlFieldSpec] = {spec.target: spec for spec in _SPECS}


def _validate_target_value(target: str, value: Any) -> Any:
    if target == "scene_mode":
        mode = str(value or "").strip()
        if mode not in VALID_SCENE_MODES:
            raise ValueError(f"scene_mode 仅支持 {', '.join(VALID_SCENE_MODES)}")
        return mode
    if target == "visual_self_anchor_enabled":
        try:
            parsed_anchor = VisualSelfAnchorSettings(enabled=value)
        except ValidationError as exc:
            raise ValueError("visual_self_anchor_enabled 必须为布尔值") from exc
        return bool(parsed_anchor.enabled)
    if target in {
        "always_on_activity_enabled",
        "memory_dreaming_enabled",
        "fictional_life_enabled",
    }:
        if type(value) is not bool:
            raise ValueError(f"{target} 必须为布尔值")
        return value
    if target == "embodiment.active_form":
        try:
            parsed = EmbodimentStatePatch(active_form=value)
        except ValidationError as exc:
            raise ValueError("embodiment.active_form 仅支持 q 或 mature") from exc
        if parsed.active_form is None:
            raise ValueError("embodiment.active_form 不能为空")
        return parsed.active_form
    if target == "embodiment.active_outfit_id":
        try:
            parsed = EmbodimentStatePatch(active_outfit_id=value)
        except ValidationError as exc:
            raise ValueError("embodiment.active_outfit_id 须为 1–64 字符的服装造型 ID") from exc
        if parsed.active_outfit_id is None:
            raise ValueError("embodiment.active_outfit_id 不能为空")
        return parsed.active_outfit_id
    if target == "pets.enabled":
        if type(value) is not bool:
            raise ValueError("pets.enabled 必须为布尔值")
        return value
    if target == "pets.selected_asset_id":
        if value is None:
            return None
        if not isinstance(value, str) or len(value) > 80:
            raise ValueError("pets.selected_asset_id 须为不超过 80 字符的字符串或 null")
        return value.strip() or None
    if target == "voice.profile":
        if not isinstance(value, str) or not value.strip():
            raise ValueError("voice.profile 必须为非空音色 ID")
        return canonical_voice_id(value.strip())
    if target.startswith("memes.harvester."):
        field_name = target.split(".", 2)[2]
        if field_name == "comment_harvest_enabled":
            if type(value) is not bool:
                raise ValueError("comment_harvest_enabled 必须为布尔值")
        else:
            if type(value) is not int:
                raise ValueError(f"{field_name} 必须为整数")
        try:
            HarvesterConfigUpdate.model_validate({field_name: value})
        except ValidationError as exc:
            raise ValueError(f"{target} 参数校验失败：{exc}") from exc
        return value
    if target.startswith("observations."):
        field_name = target.split(".", 1)[1]
        if field_name == "ai_feeds_poll_hours":
            if type(value) is not int:
                raise ValueError("ai_feeds_poll_hours 必须为整数")
        elif field_name == "proactive_min_relevance":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("proactive_min_relevance 必须为数值")
        elif type(value) is not bool:
            raise ValueError(f"{field_name} 必须为布尔值")
        try:
            validated = ObservationPolicy.model_validate(ObservationPolicy().model_dump() | {field_name: value})
        except ValidationError as exc:
            raise ValueError(f"{target} 参数校验失败：{exc}") from exc
        return getattr(validated, field_name)
    return value


class PersonaControlProvider:
    """DomainControlProvider implementation for the L2 persona domain."""

    domain: ControlDomain = "persona"

    def specs(self) -> list[ControlFieldSpec]:
        return list(_SPECS)

    def internal_only_fields(self) -> dict[str, str]:
        return dict(PERSONA_INTERNAL_ONLY_FIELDS)

    def resolve_risk_tier(
        self,
        target: str,
        value: Any = None,
        params: dict[str, Any] | None = None,
    ) -> RiskTier:
        del value, params
        spec = _SPEC_BY_TARGET.get(target)
        if spec is None:
            raise ValueError(f"未知人设控制项：{target}")
        return spec.risk_tier

    def expand_macros(self, ops: list[ControlOp]) -> list[ControlOp]:
        return list(ops)

    def preview_value(
        self,
        runtime: Any,
        target: str,
        value: Any = None,
        params: dict[str, Any] | None = None,
        *,
        scope: ControlScope = "persistent",
    ) -> Any:
        """Compute exact dry-run preview value for actions (e.g., sanitized public memory text)."""
        del scope
        if target == "memory.public.save":
            payload = _extract_memory_payload(value, params, mode="save")
            return sanitize_public_memory_text(
                payload["content"],
                runtime=runtime,
                private_fragments=payload["private_fragments"],
            )
        if target == "memory.public.update":
            payload = _extract_memory_payload(value, params, mode="update")
            if payload["content"] is not None:
                return sanitize_public_memory_text(
                    payload["content"],
                    runtime=runtime,
                    private_fragments=payload["private_fragments"],
                )
            return value if value is not None else dict(params or {})
        return value if value is not None else (dict(params) if params else True)

    def read_snapshot(self, runtime: Any, *, scope: ControlScope = "session") -> dict[str, Any]:
        store = _runtime_store(runtime)
        char = _active_character(runtime)
        char_id = str(char.get("id") or "")
        scene_mode = base_scene_mode(store) if scope == "persistent" else effective_scene_mode(store)
        perf = performance(store) if (scope == "persistent" or store is None) else effective_performance(store)
        pets = getattr(runtime, "pets", None)
        selected_asset_id = None
        if pets is not None and char_id and callable(getattr(pets, "state", None)):
            with contextlib.suppress(Exception):
                selected_asset_id = pets.state(char_id).get("selected_asset_id")
        harvester_cfg = _harvester_config(runtime)
        emb_form: str | None = None
        emb_outfit_id: str | None = None
        emb = _embodiment_service(runtime)
        if emb is not None and char_id:
            with contextlib.suppress(Exception):
                emb_state = emb.get_state(char_id)
                emb_form = emb_state["active_form"]
                emb_outfit_id = emb_state["active_outfit_id"]
        if scope != "persistent":
            row = _read_active_override_row(store)
            if row is not None:
                flat = row["flat_overrides"]
                if "embodiment.active_form" in flat:
                    emb_form = flat["embodiment.active_form"]
                if "embodiment.active_outfit_id" in flat:
                    emb_outfit_id = flat["embodiment.active_outfit_id"]
        return {
            "scene_mode": scene_mode,
            "always_on_activity_enabled": always_on_activity_enabled(store),
            "memory_dreaming_enabled": memory_dreaming_enabled(store),
            "fictional_life_enabled": fictional_life_enabled(store),
            "visual_self_anchor_enabled": visual_self_anchor_enabled(store),
            "embodiment": {
                "active_form": emb_form,
                "active_outfit_id": emb_outfit_id,
            },
            "voice": {
                "profile": canonical_voice_id(str(char.get("voice_profile") or "")),
            },
            "pets": {
                "enabled": bool(perf.get("pets_enabled", True)),
                "selected_asset_id": selected_asset_id,
            },
            "memes": {
                "harvester": harvester_cfg,
            },
            "observations": observation_policy(store).model_dump(),
            "active_overrides": active_persona_overrides(store)["flat_overrides"],
        }

    def read_value(self, runtime: Any, target: str, *, scope: ControlScope = "session") -> Any:
        if target not in _SPEC_BY_TARGET:
            raise ValueError(f"未知人设控制项：{target}")
        store = _runtime_store(runtime)
        if target == "overrides.clear":
            return bool(active_persona_overrides(store)["active"])
        if target in {
            "memory.owner.save",
            "memory.owner.update",
            "memory.owner.delete",
            "memory.public.save",
            "memory.public.update",
            "memes.sync_sources",
        }:
            return None
        cursor: Any = self.read_snapshot(runtime, scope=scope)
        for part in target.split("."):
            if not isinstance(cursor, dict) or part not in cursor:
                return None
            cursor = cursor[part]
        return cursor

    async def _apply_memory_op(self, runtime: Any, op: ControlOp, char_id: str) -> Any:
        store = _runtime_store(runtime)
        unified = getattr(runtime, "unified_memory", None)
        if unified is None and store is not None:
            unified = UnifiedMemoryStore(store)
        if unified is None:
            raise ValueError("当前运行时未挂载统一记忆存储")

        def _checked(res: dict[str, Any], err_msg: str) -> dict[str, Any]:
            if not res.get("ok"):
                raise ValueError(res.get("error") or err_msg)
            return res

        _, mem_scope, action = op.target.split(".", 2)
        if action == "delete":
            payload = _extract_memory_payload(op.value, op.params, mode="delete")
            return _checked(
                delete_memory(
                    unified,
                    memory_id=payload["memory_id"],
                    query=payload["query"],
                    scope=mem_scope,
                    character_id=char_id,
                    allowed_scopes=(mem_scope,),
                ),
                "删除记忆失败",
            )

        payload = _extract_memory_payload(op.value, op.params, mode=action)  # type: ignore[arg-type]
        content = payload["content"]
        if mem_scope == "public" and content is not None:
            content = sanitize_public_memory_text(
                content, runtime=runtime, private_fragments=payload["private_fragments"]
            )
        if action == "save":
            res = _checked(
                save_memory(
                    unified,
                    content=content or "",
                    scope=mem_scope,
                    character_id=char_id,
                    tags=payload["tags"],
                    source="control_plane",
                    allowed_scopes=(mem_scope,),
                ),
                "保存记忆失败",
            )
            return content if mem_scope == "public" else res

        res = _checked(
            update_memory(
                unified,
                memory_id=payload["memory_id"],
                match_query=payload["match_query"],
                content=content,
                tags=payload["tags"],
                active=payload["active"],
                scope=mem_scope,
                character_id=char_id,
                allowed_scopes=(mem_scope,),
            ),
            "更新记忆失败",
        )
        if mem_scope == "public":
            if content is not None:
                return content
            item = res.get("item") if isinstance(res.get("item"), dict) else {}
            return item.get("content") or True
        return res

    async def _apply_harvester_op(self, runtime: Any, op: ControlOp, val: Any) -> Any:
        if op.target == "memes.sync_sources":
            harvester = getattr(runtime, "meme_harvester", None)
            if harvester is None:
                raise ValueError("当前运行时未挂载表情采集器")
            source_id = None
            if isinstance(op.value, str) and op.value.strip():
                source_id = op.value.strip()
            elif isinstance(op.value, dict) and op.value.get("source_id"):
                source_id = str(op.value["source_id"]).strip()
            elif isinstance(op.params, dict) and op.params.get("source_id"):
                source_id = str(op.params["source_id"]).strip()
            try:
                if source_id:
                    raw = await _maybe_await(harvester.sync_source(source_id))
                    sources = [raw] if isinstance(raw, dict) else []
                    queue_res: dict[str, Any] = {}
                else:
                    raw = await _maybe_await(harvester.sync_all())
                    sources = list(raw.get("sources") or []) if isinstance(raw, dict) else []
                    queue_res = raw.get("queue") if isinstance(raw, dict) and isinstance(raw.get("queue"), dict) else {}
            except LookupError as err:
                raise ValueError(str(err)) from None
            except Exception:
                return {
                    "ok": False,
                    "synced_count": 0,
                    "error_count": 1,
                    "total_sources": 0,
                    "queued": 0,
                    "summary": "同步表情订阅源时遇到网络或解析异常，请稍后重试",
                }
            err_count = sum(1 for item in sources if isinstance(item, dict) and item.get("status") == "error")
            ok_count = len(sources) - err_count
            return {
                "ok": err_count == 0,
                "synced_count": ok_count,
                "error_count": err_count,
                "total_sources": len(sources),
                "queued": int(queue_res.get("queued", 0) or 0) if isinstance(queue_res, dict) else 0,
            }

        field_name = op.target.split(".", 2)[2]
        harvester = getattr(runtime, "meme_harvester", None)
        if harvester is not None and callable(getattr(harvester, "update_config", None)):
            return await _maybe_await(harvester.update_config({field_name: val}))
        store = _runtime_store(runtime)
        if store is None:
            raise ValueError("当前运行时未挂载存储")
        HarvesterConfigUpdate.model_validate({field_name: val})
        if field_name in {"comment_harvest_enabled", "default_sync_interval_hours"}:
            cfg = _harvester_config(runtime)
            store.set(
                HARVESTER_CONFIG_KEY,
                {
                    "comment_harvest_enabled": bool(val if field_name == "comment_harvest_enabled" else cfg["comment_harvest_enabled"]),
                    "default_sync_interval_hours": int(val if field_name == "default_sync_interval_hours" else cfg["default_sync_interval_hours"]),
                },
            )
        else:
            cache = getattr(runtime, "cache", None)
            if cache is None or not callable(getattr(cache, "configure", None)):
                raise ValueError("当前运行时未挂载缓存策略管理器")
            await _maybe_await(cache.configure({field_name: val}))
        return _harvester_config(runtime)

    async def apply_op(
        self,
        runtime: Any,
        op: ControlOp,
        *,
        scope: ControlScope = "session",
        schedule_ref: dict[str, Any] | None = None,
    ) -> Any:
        del schedule_ref
        spec = _SPEC_BY_TARGET.get(op.target)
        if spec is None:
            raise ValueError(f"未知人设控制项：{op.target}")
        if spec.read_only:
            raise ValueError(f"{op.target} 为只读字段")
        if scope not in spec.allowed_scopes:
            raise ValueError(f"{op.target} 不支持作用域 {scope}")

        val = _validate_target_value(op.target, op.value)
        store = _runtime_store(runtime)
        char = _active_character(runtime)
        char_id = str(char.get("id") or "")

        if op.target == "overrides.clear":
            return await self.clear_overrides(runtime)

        if op.target == "scene_mode":
            if store is None:
                raise ValueError("当前运行时未挂载存储")
            if scope == "session":
                return _write_session_override(store, {"scene_mode": val})
            store.set(PERSONA_SCENE_MODE_KEY, val)
            return val

        if op.target == "always_on_activity_enabled":
            if store is None:
                raise ValueError("当前运行时未挂载存储")
            store.set(PERSONA_ALWAYS_ON_ACTIVITY_ENABLED_KEY, bool(val))
            return bool(val)

        if op.target == "memory_dreaming_enabled":
            if store is None:
                raise ValueError("当前运行时未挂载存储")
            store.set(PERSONA_MEMORY_DREAMING_ENABLED_KEY, bool(val))
            return bool(val)

        if op.target == "fictional_life_enabled":
            if store is None:
                raise ValueError("当前运行时未挂载存储")
            store.set(PERSONA_FICTIONAL_LIFE_ENABLED_KEY, bool(val))
            return bool(val)

        if op.target == "visual_self_anchor_enabled":
            if store is None:
                raise ValueError("当前运行时未挂载存储")
            save_visual_self_anchor_enabled(store, bool(val))
            return bool(val)

        if op.target in {"embodiment.active_form", "embodiment.active_outfit_id"}:
            if store is None:
                raise ValueError("当前运行时未挂载存储")
            if not char_id:
                raise ValueError("当前没有激活的角色卡")
            emb = _embodiment_service(runtime)
            if emb is None:
                raise ValueError("当前运行时未挂载角色形象服务")
            if scope == "session":
                state = emb.get_state(char_id)
                if op.target == "embodiment.active_outfit_id":
                    target_outfit = next(
                        (item for item in state["outfits"] if item["outfit_id"] == val), None
                    )
                    if target_outfit is None:
                        raise ValueError("服装造型不存在")
                    row = _read_active_override_row(store)
                    if row is not None and "embodiment.active_form" in row["flat_overrides"]:
                        eff_form = row["flat_overrides"]["embodiment.active_form"]
                        if (
                            target_outfit["form_variant"] in ("q", "mature")
                            and target_outfit["form_variant"] != eff_form
                        ):
                            raise ValueError("所选服装造型不支持当前会话形态")
                return _write_session_override(store, {op.target: val})
            patch = (
                EmbodimentStatePatch(active_form=val)
                if op.target == "embodiment.active_form"
                else EmbodimentStatePatch(active_outfit_id=val)
            )
            updated = emb.update_state(char_id, patch)
            return updated["active_form"] if op.target == "embodiment.active_form" else updated["active_outfit_id"]

        if op.target == "voice.profile":
            if store is None:
                raise ValueError("当前运行时未挂载存储")
            validated_voice = _validate_voice_profile(runtime, val)
            if not char_id:
                raise ValueError("当前没有激活的角色卡")
            current = (
                store.managed_character(char_id)
                if callable(getattr(store, "managed_character", None))
                else dict(char)
            )
            previous_voice = canonical_voice_id(str(current.get("voice_profile") or ""))
            updated_card = editable_character(current) | {"voice_profile": validated_voice}
            store.replace_character(updated_card)
            if previous_voice != validated_voice and callable(getattr(runtime, "activate", None)):
                await _maybe_await(runtime.activate(char_id))
            return validated_voice

        if op.target == "pets.enabled":
            if store is None:
                raise ValueError("当前运行时未挂载存储")
            if scope == "session":
                return _write_session_override(store, {"pets.enabled": val})
            pets = getattr(runtime, "pets", None)
            if pets is not None and char_id and callable(getattr(pets, "set_visible", None)):
                return pets.set_visible(char_id, val)
            return save_performance(store, Performance(pets_enabled=val))

        if op.target == "pets.selected_asset_id":
            pets = getattr(runtime, "pets", None)
            if pets is None or not char_id:
                raise ValueError("当前运行时未挂载宠物外观服务")
            if val is not None and callable(getattr(pets, "options", None)):
                await _maybe_await(pets.options(char_id))
            return await _maybe_await(pets.select(char_id, val))

        if op.target.startswith("memory."):
            return await self._apply_memory_op(runtime, op, char_id)

        if op.target.startswith("memes."):
            return await self._apply_harvester_op(runtime, op, val)

        if op.target.startswith("observations."):
            if store is None:
                raise ValueError("当前运行时未挂载存储")
            field_name = op.target.split(".", 1)[1]
            updated = save_observation_policy(store, {field_name: val})
            return getattr(updated, field_name)

        raise ValueError(f"未实现的人设控制项：{op.target}")

    async def clear_overrides(self, runtime: Any) -> dict[str, Any]:
        return clear_persona_overrides(_runtime_store(runtime))

    def active_overrides(self, runtime: Any) -> dict[str, Any]:
        return active_persona_overrides(_runtime_store(runtime))


__all__ = [
    "DEFAULT_ALWAYS_ON_ACTIVITY_ENABLED",
    "DEFAULT_MEMORY_DREAMING_ENABLED",
    "DEFAULT_SCENE_MODE",
    "DEFAULT_VISUAL_SELF_ANCHOR_ENABLED",
    "PERSONA_ALWAYS_ON_ACTIVITY_ENABLED_KEY",
    "PERSONA_INTERNAL_ONLY_FIELDS",
    "PERSONA_MEMORY_DREAMING_ENABLED_KEY",
    "PERSONA_SCENE_MODE_KEY",
    "PERSONA_VISUAL_SELF_ANCHOR_KEY",
    "PersonaControlProvider",
    "SCENE_MODE_LABELS",
    "SceneMode",
    "VALID_SCENE_MODES",
    "active_persona_overrides",
    "always_on_activity_enabled",
    "base_scene_mode",
    "clear_persona_overrides",
    "effective_embodiment_state",
    "effective_performance",
    "effective_scene_mode",
    "memory_dreaming_enabled",
    "sanitize_public_memory_text",
    "visual_self_anchor_enabled",
]
