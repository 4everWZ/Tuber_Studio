"""Persistent session/schedule override layer and deterministic live session presets."""

from __future__ import annotations

import json
import time
from copy import deepcopy
from typing import Any

from ...core.control_plane import expand_dotted_dict, flatten_dotted_dict, merge_effective_dict
from ...core.store import dump

LIVE_SESSION_PRESETS: dict[str, dict[str, Any]] = {
    "chat_only": {
        "scene.obs_layout": "chat",
        "scene.layout_locked": True,
        "rundown.preset": "chat_only",
        "music.enabled": False,
        "interactive_rules.draw_and_guess.enabled": False,
        "interactive_rules.turtle_soup.enabled": False,
        "interactive_rules.roast_radio.enabled": False,
        "interactive_rules.game_livestream.enabled": False,
    },
    "karaoke": {
        "scene.obs_layout": "karaoke",
        "scene.layout_locked": True,
        "rundown.preset": "karaoke",
        "music.enabled": True,
        "interactive_rules.draw_and_guess.enabled": False,
        "interactive_rules.turtle_soup.enabled": False,
        "interactive_rules.game_livestream.enabled": False,
    },
    "game": {
        "scene.obs_layout": "game",
        "scene.layout_locked": False,
        "rundown.preset": "game",
        "interactive_rules.game_livestream.enabled": True,
    },
}

SESSION_RUNDOWN_PRESET_DEFS: list[dict[str, Any]] = [
    {
        "id": "chat_only",
        "name": "纯闲聊陪伴场",
        "description": "锁定 chat 布局，专注弹幕闲聊与日常互动，不自动开启小游戏或点歌",
        "plan": {
            "name": "纯闲聊陪伴场",
            "enabled_games": [],
            "hold_on_last": True,
            "auto_switch_layout": False,
            "chat_entry": {
                "opening_mode": "direct_rundown",
                "opening_chat_minutes": 60,
                "include_continue_chat": True,
                "allow_chat_vote_trigger": False,
            },
            "segments": [
                {
                    "id": "seg-chat-only",
                    "title": "纯闲聊陪伴",
                    "kind": "chat",
                    "duration_minutes": 60,
                    "obs_layout": "chat",
                    "auto_start_show": False,
                    "graceful_finish": False,
                }
            ],
        },
    },
    {
        "id": "karaoke",
        "name": "纯听歌点歌场",
        "description": "锁定 karaoke 布局，开启点歌与歌词陪伴，关闭小游戏自动触发",
        "plan": {
            "name": "纯听歌点歌场",
            "enabled_games": ["song_party"],
            "hold_on_last": True,
            "auto_switch_layout": False,
            "chat_entry": {
                "opening_mode": "direct_rundown",
                "opening_chat_minutes": 15,
                "include_continue_chat": True,
                "allow_chat_vote_trigger": False,
            },
            "segments": [
                {
                    "id": "seg-karaoke-main",
                    "title": "浅海听歌会",
                    "kind": "song_party",
                    "duration_minutes": 90,
                    "obs_layout": "karaoke",
                    "auto_start_show": False,
                    "graceful_finish": False,
                }
            ],
        },
    },
    {
        "id": "game",
        "name": "游戏互动专场",
        "description": "切换 game 画中画布局，开启游戏实机/模拟与互动支持",
        "plan": {
            "name": "游戏互动专场",
            "enabled_games": ["stardew_valley", "pvz", "draw_and_guess", "turtle_soup"],
            "hold_on_last": True,
            "auto_switch_layout": True,
            "chat_entry": {
                "opening_mode": "direct_rundown",
                "opening_chat_minutes": 10,
                "include_continue_chat": True,
            },
            "segments": [
                {
                    "id": "seg-game-stardew",
                    "title": "游戏主环节",
                    "kind": "stardew_valley",
                    "duration_minutes": 60,
                    "obs_layout": "game",
                    "auto_start_show": True,
                    "graceful_finish": False,
                },
                {
                    "id": "seg-game-closing",
                    "title": "游戏后闲聊",
                    "kind": "chat",
                    "duration_minutes": 15,
                    "obs_layout": "chat",
                    "auto_start_show": False,
                    "graceful_finish": False,
                },
            ],
        },
    },
]


ALLOWED_SESSION_OVERRIDE_KEYS: frozenset[str] = frozenset(
    {
        "scene.obs_layout",
        "scene.layout_locked",
        "scene.oc_variant",
        "scene.background",
        "scene.title",
        "scene.width",
        "scene.height",
        "options.timezone",
        "options.web_fetch",
        "options.weather",
        "options.weather.name",
        "options.weather.latitude",
        "options.weather.longitude",
        "options.idle",
        "options.idle_text",
        "options.wind_down_timeout_minutes",
        "plugins.enabled_plugins",
        "plugins.active_slot_plugins",
        "plugins.rotation_enabled",
        "plugins.rotation_pool",
        "plugins.rotation_trigger",
        "plugins.rotation_interval_minutes",
        "plugins.plugin_settings",
        "gifts.rules",
        "gifts.unmatched_default_meaning",
        "music.enabled",
        "music.default_mode",
        "music.volume",
        "music.queue_limit",
        "music.cooldown_seconds",
        "music.request_ttl_seconds",
        "music.online.usage",
        "music.online.sources",
        "music.online.quality",
        "music.online.fallback_bitrate",
        "music.online.allow_lower_quality",
        "music.online.cache_limit_mib",
        "music.online.max_download_mib",
        "music.online.max_duration_seconds",
        "interactive_rules.song_request.mode",
        "interactive_rules.song_request.min_coin",
        "interactive_rules.song_request.gift_names",
        "interactive_rules.song_request.danmaku_command",
        "interactive_rules.draw_and_guess.enabled",
        "interactive_rules.draw_and_guess.trigger_mode",
        "interactive_rules.draw_and_guess.min_coin",
        "interactive_rules.draw_and_guess.gift_names",
        "interactive_rules.draw_and_guess.danmaku_command",
        "interactive_rules.draw_and_guess.guess_mode",
        "interactive_rules.draw_and_guess.round_duration_sec",
        "interactive_rules.draw_and_guess.cooldown_sec",
        "interactive_rules.turtle_soup.enabled",
        "interactive_rules.turtle_soup.trigger_mode",
        "interactive_rules.turtle_soup.min_coin",
        "interactive_rules.turtle_soup.gift_names",
        "interactive_rules.turtle_soup.danmaku_command",
        "interactive_rules.turtle_soup.hint_command",
        "interactive_rules.roast_radio.enabled",
        "interactive_rules.roast_radio.trigger_mode",
        "interactive_rules.roast_radio.min_coin",
        "interactive_rules.roast_radio.gift_names",
        "interactive_rules.roast_radio.debate_command",
        "interactive_rules.roast_radio.roast_command",
        "interactive_rules.game_livestream.enabled",
        "interactive_rules.game_livestream.active_game",
        "fine_settings.turtle_soup.use_llm",
        "fine_settings.turtle_soup.default_genre",
        "fine_settings.turtle_soup.max_questions",
        "fine_settings.turtle_soup.auto_hint_every_n_questions",
        "fine_settings.draw_and_guess.duration_sec",
        "fine_settings.draw_and_guess.use_llm",
        "fine_settings.draw_and_guess.mode",
        "fine_settings.draw_and_guess.hint_l2_ratio",
        "fine_settings.draw_and_guess.hint_l3_ratio",
        "fine_settings.draw_and_guess.default_theme",
        "fine_settings.cold_director.tier1_delay_sec",
        "fine_settings.cold_director.tier2_delay_sec",
        "fine_settings.cold_director.tier3_delay_sec",
        "fine_settings.cold_director.tier1_cooldown_sec",
        "fine_settings.cold_director.tier2_cooldown_sec",
        "fine_settings.cold_director.tier3_cadence_sec",
        "fine_settings.overtime.threshold",
        "fine_settings.overtime.gift_coin_multiplier",
        "fine_settings.overtime.chat_base_energy",
        "fine_settings.overtime.chat_cooldown_seconds",
        "fine_settings.overtime.decay_per_minute",
        "fine_settings.overtime.default_base_duration_minutes",
        "fine_settings.overtime.default_max_overtime_minutes",
        "fine_settings.overtime.default_extension_step_minutes",
        "rundown.preset",
        "rundown.plan.name",
        "rundown.plan.enabled_games",
        "rundown.plan.hold_on_last",
        "rundown.plan.auto_switch_layout",
    }
)


def preset_patch(preset_id: str) -> dict[str, Any]:
    """Return a copy of the dotted override patch for a known session preset."""
    if preset_id not in LIVE_SESSION_PRESETS:
        raise ValueError(f"未知直播场次预设: {preset_id}")
    return deepcopy(LIVE_SESSION_PRESETS[preset_id])


def validate_session_override(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize a schedule/session override dict, rejecting T2 or unknown keys."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("session_override 必须为字典")
    if not raw:
        return {}

    working = deepcopy(raw)
    preset_id = working.pop("preset", None)
    merged: dict[str, Any] = {}
    if preset_id is not None:
        if preset_id != "custom":
            merged = expand_dotted_dict(preset_patch(str(preset_id)))

    expanded_raw = expand_dotted_dict(working)
    flat = flatten_dotted_dict(expanded_raw)
    for key, val in flat.items():
        if key not in ALLOWED_SESSION_OVERRIDE_KEYS:
            raise ValueError(f"session_override 包含不支持或高风险字段: {key}")
        if key == "scene.obs_layout" and val not in {"chat", "karaoke", "game"}:
            raise ValueError("scene.obs_layout 仅支持 chat、karaoke 或 game")
        if key == "scene.oc_variant" and val not in {"mature", "q"}:
            raise ValueError("scene.oc_variant 仅支持 mature 或 q")
        if key == "scene.layout_locked" and type(val) is not bool:
            raise ValueError("scene.layout_locked 必须为布尔值")
        if key == "music.enabled" and type(val) is not bool:
            raise ValueError("music.enabled 必须为布尔值")

    return merge_effective_dict(merged, expanded_raw)


class LiveOverrideLayer:
    """SQLite-backed active and staged live session overrides that survive restarts."""

    ACTIVE_ROW_ID = "active"
    STAGED_ROW_ID = "staged"

    def __init__(self, store) -> None:
        self.store = store
        self.store.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS live_session_overrides(
                id TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                schedule_id TEXT,
                preset_id TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                override_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS live_session_overrides_active_idx
                ON live_session_overrides(active, updated_at);
            """
        )
        self._active_row: dict[str, Any] | None = None
        self._pending_schedule_patch: dict[str, Any] = {}
        self.reload()

    @staticmethod
    def _decode_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
        if not row:
            return None
        try:
            raw_overrides = json.loads(row.get("override_json") or "{}")
            overrides = raw_overrides if isinstance(raw_overrides, dict) else {}
        except (TypeError, ValueError):
            overrides = {}
        return {
            "id": row["id"],
            "scope": row["scope"],
            "schedule_id": row.get("schedule_id"),
            "preset_id": row.get("preset_id"),
            "active": bool(row.get("active")),
            "overrides": overrides,
            "flat_overrides": flatten_dotted_dict(overrides),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }

    def reload(self) -> dict[str, Any] | None:
        """Reload the currently active override row from SQLite."""
        row = self.store.one(
            "SELECT * FROM live_session_overrides WHERE active=1 ORDER BY updated_at DESC LIMIT 1"
        )
        self._active_row = self._decode_row(row)
        return self.active()

    def active(self) -> dict[str, Any] | None:
        """Return the currently active override record, or None when running on Base."""
        if self._active_row is None:
            return None
        return deepcopy(self._active_row)

    def staged(self) -> dict[str, Any] | None:
        """Return the staged override queued for the next session start, if any."""
        row = self.store.one(
            "SELECT * FROM live_session_overrides WHERE id=? AND active=0 LIMIT 1",
            (self.STAGED_ROW_ID,),
        )
        return self._decode_row(row)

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
        """Return a UI/API-friendly summary of the active override state."""
        row = self._active_row
        if row is None:
            return {
                "active": False,
                "scope": None,
                "preset_id": None,
                "schedule_id": None,
                "overrides": {},
                "flat_overrides": {},
                "count": 0,
                "updated_at": None,
            }
        flat = row["flat_overrides"]
        return {
            "active": True,
            "scope": row["scope"],
            "preset_id": row.get("preset_id"),
            "schedule_id": row.get("schedule_id"),
            "overrides": deepcopy(row["overrides"]),
            "flat_overrides": deepcopy(flat),
            "count": len(flat),
            "updated_at": row["updated_at"],
        }

    def apply_session_patch(
        self,
        patch: dict[str, Any],
        *,
        preset_id: str | None = None,
        schedule_id: str | None = None,
        replace: bool = False,
    ) -> dict[str, Any]:
        """Merge or set an active session/schedule override and persist it to SQLite."""
        if not isinstance(patch, dict):
            raise ValueError("临时覆盖载荷须为字典")
        now = time.time()
        existing = self._active_row
        base = {} if (replace or existing is None) else existing["overrides"]
        merged = merge_effective_dict(base, patch)
        eff_preset = preset_id if preset_id is not None else (existing.get("preset_id") if existing else None)
        if eff_preset == "":
            eff_preset = None
        eff_schedule = (
            schedule_id if schedule_id is not None else (existing.get("schedule_id") if existing else None)
        )
        eff_scope = "schedule" if eff_schedule else "session"
        created_at = existing["created_at"] if existing else now

        with self.store.db:
            self.store.db.execute(
                """
                INSERT OR REPLACE INTO live_session_overrides(
                    id, scope, schedule_id, preset_id, active, override_json, created_at, updated_at
                ) VALUES(?,?,?,?,1,?,?,?)
                """,
                (
                    self.ACTIVE_ROW_ID,
                    eff_scope,
                    eff_schedule,
                    eff_preset,
                    dump(merged),
                    created_at,
                    now,
                ),
            )
        return self.reload() or {}

    def stage_for_next_session(
        self,
        patch: dict[str, Any],
        *,
        preset_id: str | None = None,
        replace: bool = False,
    ) -> dict[str, Any]:
        """Stage a session override patch to be activated on the next session start."""
        if not isinstance(patch, dict):
            raise ValueError("临时覆盖载荷须为字典")
        now = time.time()
        existing = self.staged()
        base = {} if (replace or existing is None) else existing["overrides"]
        merged = merge_effective_dict(base, patch)
        eff_preset = preset_id if preset_id is not None else (existing.get("preset_id") if existing else None)
        if eff_preset == "":
            eff_preset = None
        created_at = existing["created_at"] if existing else now

        with self.store.db:
            self.store.db.execute(
                """
                INSERT OR REPLACE INTO live_session_overrides(
                    id, scope, schedule_id, preset_id, active, override_json, created_at, updated_at
                ) VALUES(?,?,NULL,?,0,?,?,?)
                """,
                (
                    self.STAGED_ROW_ID,
                    "session",
                    eff_preset,
                    dump(merged),
                    created_at,
                    now,
                ),
            )
        return self.staged() or {}

    def activate_staged(self) -> dict[str, Any] | None:
        """Promote any staged override into active state when a live session starts."""
        staged_row = self.staged()
        if staged_row is None:
            return self.active()
        with self.store.db:
            self.store.db.execute(
                "DELETE FROM live_session_overrides WHERE id=? AND active=0",
                (self.STAGED_ROW_ID,),
            )
        return self.apply_session_patch(
            staged_row["overrides"],
            preset_id=staged_row.get("preset_id"),
            replace=False,
        )

    def stage_schedule_patch(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Accumulate field overrides for a pending schedule.create op in the same batch."""
        self._pending_schedule_patch = merge_effective_dict(self._pending_schedule_patch, patch)
        return deepcopy(self._pending_schedule_patch)

    def pop_staged_schedule_patch(self) -> dict[str, Any]:
        """Consume and return any accumulated schedule-creation override patch."""
        patch, self._pending_schedule_patch = self._pending_schedule_patch, {}
        return patch

    def clear_staged_schedule_patch(self) -> None:
        """Discard any pending schedule-creation override patch."""
        self._pending_schedule_patch = {}

    @staticmethod
    def preset_patch(preset_id: str) -> dict[str, Any]:
        """Return dotted override patch for a known session preset."""
        return preset_patch(preset_id)

    @staticmethod
    def validate_override(raw: dict[str, Any] | None) -> dict[str, Any]:
        """Validate and normalize a session/schedule override dictionary."""
        return validate_session_override(raw)

    def clear(self, *, include_staged: bool = False) -> dict[str, Any]:
        """Clear all active overrides (and optionally staged ones) so Base settings apply."""
        with self.store.db:
            self.store.db.execute("DELETE FROM live_session_overrides WHERE active=1")
            if include_staged:
                self.store.db.execute(
                    "DELETE FROM live_session_overrides WHERE id=? AND active=0",
                    (self.STAGED_ROW_ID,),
                )
        self._active_row = None
        self._pending_schedule_patch = {}
        return self.summary()
