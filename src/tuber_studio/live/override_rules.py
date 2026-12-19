"""Pure validation and preset rules shared by live schedules and overrides."""

from copy import deepcopy
from typing import Any

from ..core.control_plane import expand_dotted_dict, flatten_dotted_dict, merge_effective_dict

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
