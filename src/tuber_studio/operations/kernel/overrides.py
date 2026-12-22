"""Persistent SQLite-backed session/schedule override layer for autonomous operations."""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from typing import Any

from ...core.control_plane import expand_dotted_dict, flatten_dotted_dict, merge_effective_dict
from ...core.store import dump
from ...persona.assets.illustration_policy import IllustrationPolicy, illustration_policy
from .models import BrowsingPolicy

MAX_SAFE_INTEGER = (1 << 53) - 1

_PUBLICATION_TARGETS: frozenset[str] = frozenset(
    {
        "browsing.top_level_auto_publish",
        "browsing.reply_auto_publish",
        "browsing.owner_mention_auto_publish",
        "browsing.comment_like_auto_publish",
        "browsing.comment_dislike_auto_publish",
        "browsing.video_like_auto_publish",
        "browsing.video_fav_auto_publish",
        "browsing.video_coin_auto_publish",
        "browsing.dynamic_like_auto_publish",
        "messages.auto_send",
        "dynamics.auto_publish",
    }
)
OPERATION_T2_TARGETS = _PUBLICATION_TARGETS.union(
    (target.split(".", 1)[1] for target in _PUBLICATION_TARGETS),
    {"handoff_auto_send", "auto_publish_enabled", "publish_mode"},
)

_INTERNAL_BROWSING_FIELDS: frozenset[str] = frozenset(
    {
        "comment_handoff_enabled",
        "max_model_calls",
        "max_input_tokens",
        "max_output_tokens",
        "decision_max_tokens",
        "deadline_seconds",
        "read_retries",
        "max_takeovers",
        "top_level_limit",
        "recent_sample_limit",
    }
)

_PERSISTENT_ONLY_BROWSING_FIELDS: frozenset[str] = frozenset(
    {
        "trusted_uids",
        "autonomous_window",
        "public_owner_mentions_enabled",
        "social_graph_sync_enabled",
        "activity_routing",
    }
)

_BROWSING_OVERRIDE_FIELDS: frozenset[str] = frozenset(
    name
    for name in BrowsingPolicy.model_fields
    if name not in _INTERNAL_BROWSING_FIELDS
    and name not in _PERSISTENT_ONLY_BROWSING_FIELDS
    and name not in {"discovery_enabled", "inbox_enabled"}
    and name not in OPERATION_T2_TARGETS
)

_QUOTA_BOUNDS: dict[str, tuple[int, int | None]] = {
    "max_per_hour": (0, None),
    "max_per_day": (0, None),
    "direct_quota_reserve": (0, None),
    "recipient_cooldown_seconds": (0, 86400),
    "min_comment_interval_seconds": (0, 3600),
    "min_reaction_interval_seconds": (0, 600),
    "max_recoveries": (0, 64),
}

_MESSAGE_INT_BOUNDS: dict[str, tuple[int, int | None]] = {
    "poll_interval_seconds": (20, 86400),
    "max_per_hour": (0, None),
    "max_per_day": (0, None),
    "recipient_cooldown_seconds": (10, 86400),
}

_DYNAMICS_INT_BOUNDS: dict[str, tuple[int, int]] = {
    "evaluate_interval_seconds": (1, MAX_SAFE_INTEGER),
    "min_post_interval_seconds": (0, MAX_SAFE_INTEGER),
    "max_posts_per_day": (0, MAX_SAFE_INTEGER),
}

VALID_COMMENT_TRANSPORTS: frozenset[str] = frozenset({"auto", "http_api", "browser_ui"})


def is_operation_t2_key(key: str) -> bool:
    """Return True if a dotted or bare key targets a T2 auto-publish / auto-send switch."""
    cleaned = str(key or "").strip()
    if not cleaned:
        return False
    leaf = cleaned.rsplit(".", 1)[-1]
    return cleaned in OPERATION_T2_TARGETS or leaf in OPERATION_T2_TARGETS


def _check_int_bounds(key: str, value: Any, low: int, high: int | None) -> int:
    if type(value) is not int:
        raise ValueError(f"{key} 必须为整数")
    if value < low:
        raise ValueError(f"{key} 不能小于 {low}")
    if high is not None and value > high:
        raise ValueError(f"{key} 不能大于 {high}")
    return value


def _check_bool(key: str, value: Any) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{key} 必须为布尔值")
    return value


def _normalize_override_input(raw: dict[str, Any]) -> dict[str, Any]:
    expanded = expand_dotted_dict(raw)
    browsing = expanded.get("browsing")
    if isinstance(browsing, dict):
        pipelines = expanded.get("pipelines")
        pipelines_dict = dict(pipelines) if isinstance(pipelines, dict) else {}
        moved = False
        for pipe_key in ("discovery_enabled", "inbox_enabled"):
            if pipe_key in browsing:
                pipelines_dict.setdefault(pipe_key, browsing.pop(pipe_key))
                moved = True
        if moved:
            expanded["pipelines"] = pipelines_dict
        if not browsing:
            expanded.pop("browsing", None)
    return expanded


def validate_operation_override(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize an operations session/schedule override dict, rejecting T2 or unknown keys."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("session_override 必须为字典")
    if not raw:
        return {}

    expanded = _normalize_override_input(deepcopy(raw))
    flat = flatten_dotted_dict(expanded)
    browsing_patch: dict[str, Any] = {}

    for key, val in flat.items():
        if is_operation_t2_key(key):
            raise ValueError(f"session_override 严禁包含高风险自动发布开关: {key}")
        if "." not in key:
            raise ValueError(f"session_override 包含未分组或不支持的字段: {key}")
        group, field = key.split(".", 1)
        if "." in field:
            raise ValueError(f"session_override 包含不支持的嵌套字段: {key}")

        if group == "pipelines":
            if field not in {"discovery_enabled", "inbox_enabled"}:
                raise ValueError(f"session_override 包含未知管道字段: {key}")
            _check_bool(key, val)
        elif group == "quotas":
            if field not in _QUOTA_BOUNDS:
                raise ValueError(f"session_override 包含未知配额字段: {key}")
            low, high = _QUOTA_BOUNDS[field]
            _check_int_bounds(key, val, low, high)
        elif group == "channels":
            if field != "comment_transport":
                raise ValueError(f"session_override 包含未知通道字段: {key}")
            if not isinstance(val, str) or val.strip().lower() not in VALID_COMMENT_TRANSPORTS:
                raise ValueError("channels.comment_transport 仅支持 auto、http_api 或 browser_ui")
            expanded["channels"]["comment_transport"] = val.strip().lower()
        elif group == "browsing":
            if field not in _BROWSING_OVERRIDE_FIELDS:
                raise ValueError(f"session_override 包含不支持的浏览字段: {key}")
            browsing_patch[field] = val
        elif group == "messages":
            if field in {"enabled", "auto_poll", "allow_comment_handoff"}:
                _check_bool(key, val)
            elif field in _MESSAGE_INT_BOUNDS:
                low, high = _MESSAGE_INT_BOUNDS[field]
                _check_int_bounds(key, val, low, high)
            else:
                raise ValueError(f"session_override 包含不支持的私信字段: {key}")
        elif group == "dynamics":
            if field in {"enabled", "quiet_window_enabled"}:
                _check_bool(key, val)
            elif field in _DYNAMICS_INT_BOUNDS:
                low, high = _DYNAMICS_INT_BOUNDS[field]
                _check_int_bounds(key, val, low, high)
            else:
                raise ValueError(f"session_override 包含不支持的动态字段: {key}")
        elif group == "illustrations":
            if field not in {"use_memes", "generate_images"}:
                raise ValueError(f"session_override 包含未知配图字段: {key}")
            _check_bool(key, val)
        else:
            raise ValueError(f"session_override 包含未知分组: {group}")

    if browsing_patch:
        validated_browsing = BrowsingPolicy.model_validate(BrowsingPolicy().model_dump() | browsing_patch).model_dump()
        expanded["browsing"] = {k: validated_browsing[k] for k in browsing_patch}

    return expanded


def restore_operation_override(raw: Any) -> dict[str, Any]:
    """Revalidate saved rows without dropping a valid quota alongside a stale publication flag."""
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(parsed, dict):
            return {}
        return validate_operation_override({
            key: val for key, val in flatten_dotted_dict(parsed).items() if not is_operation_t2_key(key)
        })
    except (TypeError, ValueError):
        return {}


def read_active_operation_overrides(store) -> dict[str, Any]:
    """Read the currently active nested operations override dict directly from SQLite, or {}."""
    if store is None:
        return {}
    has_table = store.one(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='operation_session_overrides'"
    )
    if not has_table:
        return {}
    row = store.one(
        "SELECT override_json FROM operation_session_overrides WHERE active=1 ORDER BY updated_at DESC LIMIT 1"
    )
    if not row:
        return {}
    return restore_operation_override(row.get("override_json"))


def effective_illustration_policy(store, overrides: dict[str, Any] | None = None) -> IllustrationPolicy:
    """Return Base IllustrationPolicy merged with any active operations override."""
    base = illustration_policy(store).model_dump()
    ov_root = overrides if overrides is not None else read_active_operation_overrides(store)
    ill_ov = ov_root.get("illustrations") if isinstance(ov_root, dict) else None
    if not isinstance(ill_ov, dict) or not ill_ov:
        return IllustrationPolicy.model_validate(base)
    patch = {k: ill_ov[k] for k in ("use_memes", "generate_images") if k in ill_ov}
    return IllustrationPolicy.model_validate(base | patch)


class OperationOverrideLayer:
    """SQLite-backed active session/schedule override layer for operations."""

    ACTIVE_ROW_ID = "active"

    def __init__(self, store) -> None:
        self.store = store
        self.store.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS operation_session_overrides(
                id TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                schedule_id TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                override_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS operation_session_overrides_active_idx
                ON operation_session_overrides(active, updated_at);
            """
        )
        self._active_row: dict[str, Any] | None = None
        self._pending_schedule_patch: ContextVar[dict[str, Any] | None] = ContextVar(
            "operation_schedule_patch", default=None,
        )
        self.reload()

    @staticmethod
    def _decode_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
        if not row:
            return None
        overrides = restore_operation_override(row.get("override_json"))
        if not overrides:
            return None
        return {
            "id": row["id"],
            "scope": row["scope"],
            "schedule_id": row.get("schedule_id"),
            "active": bool(row.get("active")),
            "overrides": overrides,
            "flat_overrides": flatten_dotted_dict(overrides),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }

    def reload(self) -> dict[str, Any] | None:
        """Reload the currently active override row from SQLite."""
        row = self.store.one(
            "SELECT * FROM operation_session_overrides WHERE active=1 ORDER BY updated_at DESC LIMIT 1"
        )
        self._active_row = self._decode_row(row)
        return self.active()

    def active(self) -> dict[str, Any] | None:
        """Return the currently active override record, or None when running on Base."""
        if self._active_row is None:
            return None
        return deepcopy(self._active_row)

    def effective_dict(self) -> dict[str, Any]:
        """Return the nested dictionary of currently active overrides."""
        if self._active_row is None:
            return {}
        return deepcopy(self._active_row["overrides"])

    def flat_overrides(self) -> dict[str, Any]:
        """Return active overrides flattened to dotted target paths."""
        if self._active_row is None:
            return {}
        return deepcopy(self._active_row["flat_overrides"])

    def summary(self) -> dict[str, Any]:
        """Return a UI/API-friendly summary matching LiveOverrideLayer."""
        row = self._active_row
        if row is None:
            return {
                "active": False,
                "scope": None,
                "schedule_id": None,
                "overrides": {},
                "flat_overrides": {},
                "count": 0,
                "created_at": None,
                "updated_at": None,
            }
        flat = row["flat_overrides"]
        return {
            "active": True,
            "scope": row["scope"],
            "schedule_id": row.get("schedule_id"),
            "overrides": deepcopy(row["overrides"]),
            "flat_overrides": deepcopy(flat),
            "count": len(flat),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def apply_session_patch(
        self,
        patch: dict[str, Any],
        *,
        scope: str = "session",
        schedule_id: str | None = None,
        replace: bool = False,
    ) -> dict[str, Any]:
        """Validate, merge or replace active session/schedule override and persist to SQLite."""
        if not isinstance(patch, dict):
            raise ValueError("临时覆盖载荷须为字典")
        validated_patch = validate_operation_override(patch)
        now = time.time()
        existing = self._active_row
        base = {} if (replace or existing is None) else existing["overrides"]
        merged = validate_operation_override(merge_effective_dict(base, validated_patch))
        eff_schedule = (
            schedule_id if schedule_id is not None else (existing.get("schedule_id") if existing else None)
        )
        eff_scope = "schedule" if eff_schedule else (scope if scope in {"session", "schedule"} else "session")
        created_at = existing["created_at"] if existing else now

        with self.store.db:
            self.store.db.execute(
                """
                INSERT OR REPLACE INTO operation_session_overrides(
                    id, scope, schedule_id, active, override_json, created_at, updated_at
                ) VALUES(?,?,?,1,?,?,?)
                """,
                (
                    self.ACTIVE_ROW_ID,
                    eff_scope,
                    eff_schedule,
                    dump(merged),
                    created_at,
                    now,
                ),
            )
        return self.reload() or {}

    @contextmanager
    def schedule_batch(self):
        """Keep transient selections local to the request, including failures and cancellation."""
        token = self._pending_schedule_patch.set(None)
        try:
            yield
        finally:
            self._pending_schedule_patch.reset(token)

    def stage_schedule_patch(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Accumulate validated field overrides for a pending schedules.create op in the same batch."""
        validated = validate_operation_override(patch)
        staged = validate_operation_override(
            merge_effective_dict(self._pending_schedule_patch.get() or {}, validated)
        )
        self._pending_schedule_patch.set(staged)
        return deepcopy(staged)

    def pop_staged_schedule_patch(self) -> dict[str, Any]:
        """Consume and return any accumulated schedule-creation override patch."""
        patch = self._pending_schedule_patch.get() or {}
        self.clear_staged_schedule_patch()
        return patch

    def clear_staged_schedule_patch(self) -> None:
        """Discard any pending schedule-creation override patch."""
        self._pending_schedule_patch.set(None)

    @staticmethod
    def validate_override(raw: dict[str, Any] | None) -> dict[str, Any]:
        """Validate and normalize a session/schedule override dictionary."""
        return validate_operation_override(raw)

    def clear(self) -> dict[str, Any]:
        """Clear all active overrides so Base settings apply."""
        with self.store.db:
            self.store.db.execute("DELETE FROM operation_session_overrides WHERE active=1")
        self._active_row = None
        self.clear_staged_schedule_patch()
        return self.summary()
