"""Public facade and safe value types exported by L3 live."""

from ..core.control_plane import ControlScope, flatten_dotted_dict, merge_effective_dict
from ..core.live_plugins import GiftCatalogConfig, LivePluginSessionConfig, RoomStatusSection
from .activity_filter import LiveActivityFilter, LivePoll
from .avatar import SDK, LiveAvatar, avatar_package, checked_file, load_object
from .control_specs import LIVE_INTERNAL_ONLY_FIELDS, LiveControlProvider
from .games.cognitive_planner import (
    GameCognitivePlanner,
    GameDeltaEvent,
    GameDirective,
    GameExecutor,
    GameMilestoneStore,
    GamePlanSnapshot,
)
from .games.draw_and_guess import WORD_BANK, DrawAndGuessService, normalize_guess
from .games.game_livestream import (
    GameActionRecord,
    GameLivestreamService,
    PvZAdapter,
    StardewValleyAdapter,
)
from .games.interactive_rules import (
    DrawAndGuessRule,
    GameConfig,
    GameLivestreamRule,
    GiftActionRule,
    InteractiveRules,
    InteractiveRulesService,
    RoastRadioRule,
    SongRequestRule,
    TurtleSoupRule,
    default_rules,
)
from .games.roast_radio import RoastRadioService
from .games.stardew_device import DeviceCommand, StardewDevice, create_stardew_device
from .games.turtle_soup import TurtleSoupService
from .media import (
    MAX_UPLOAD,
    MEDIA_TYPES,
    LiveMedia,
    MusicSettings,
    Scene,
    default_game_scene,
    default_scene,
    inspect_audio,
    inspect_wav,
)
from .music.online_songs import OnlineSongs, SongRequestSettings, cache_bytes, parse_lrc
from .music.singing import SingingResult
from .music.song_component import SongComponent
from .music.song_download import public_address
from .options import LiveLookup, LiveOptions, WeatherLocation
from .replay.control_specs import REPLAY_CONTROL_SPECS, REPLAY_OWNER_ACTIONS
from .scene import LiveScene
from .session import (
    HANDOFF_PLATFORM,
    IDLE_AFTER,
    CognitiveBrief,
    DuplexArbiter,
    LiveCognitiveBrain,
    LiveOwnerVoiceBridge,
    LiveSession,
    VoiceBridgeOrigin,
    VoiceBridgeStartOptions,
    VoiceBridgeUtterance,
    clean_barrage,
)
from .session.cold_director import ColdRoomDirector
from .session.overrides import LIVE_SESSION_PRESETS, LiveOverrideLayer, preset_patch
from .session.overtime_theater import OvertimeTheater
from .session.rundown import (
    ChatEntryConfig,
    DrawAndGuessFineSettings,
    RundownManager,
    RundownPlan,
    RundownSegment,
    TurtleSoupFineSettings,
    build_presets,
    build_session_presets,
)
from .session.schedules import LiveScheduleCreate, LiveSchedules, LiveScheduleUpdate
from .studio import room_feed

__all__ = [
    "REPLAY_CONTROL_SPECS",
    "REPLAY_OWNER_ACTIONS",
    "ChatEntryConfig",
    "CognitiveBrief",
    "ColdRoomDirector",
    "DeviceCommand",
    "DrawAndGuessRule",
    "DrawAndGuessService",
    "DuplexArbiter",
    "GameActionRecord",
    "GameCognitivePlanner",
    "GameConfig",
    "GameDeltaEvent",
    "GameDirective",
    "GameExecutor",
    "GameLivestreamRule",
    "GameLivestreamService",
    "GameMilestoneStore",
    "GamePlanSnapshot",
    "GiftActionRule",
    "HANDOFF_PLATFORM",
    "IDLE_AFTER",
    "InteractiveRules",
    "InteractiveRulesService",
    "LIVE_INTERNAL_ONLY_FIELDS",
    "LIVE_SESSION_PRESETS",
    "LiveActivityFilter",
    "LiveAvatar",
    "LiveCognitiveBrain",
    "LiveControlProvider",
    "LiveFacade",
    "LiveLookup",
    "LiveMedia",
    "LiveOptions",
    "LiveOverrideLayer",
    "LiveOwnerVoiceBridge",
    "LivePoll",
    "LiveScheduleCreate",
    "LiveScheduleUpdate",
    "LiveSchedules",
    "LiveScene",
    "LiveSession",
    "VoiceBridgeOrigin",
    "VoiceBridgeStartOptions",
    "VoiceBridgeUtterance",
    "MAX_UPLOAD",
    "MEDIA_TYPES",
    "MusicSettings",
    "OnlineSongs",
    "OvertimeTheater",
    "PvZAdapter",
    "RoastRadioRule",
    "RoastRadioService",
    "RundownManager",
    "RundownPlan",
    "RundownSegment",
    "SDK",
    "Scene",
    "SingingResult",
    "SongComponent",
    "SongRequestRule",
    "SongRequestSettings",
    "StardewDevice",
    "StardewValleyAdapter",
    "TurtleSoupRule",
    "TurtleSoupService",
    "WORD_BANK",
    "WeatherLocation",
    "avatar_package",
    "cache_bytes",
    "checked_file",
    "clean_barrage",
    "create_live_facade",
    "create_stardew_device",
    "default_game_scene",
    "default_rules",
    "default_scene",
    "inspect_audio",
    "inspect_wav",
    "live_facade",
    "load_object",
    "normalize_guess",
    "parse_lrc",
    "public_address",
    "room_feed",
]


class LiveFacade:
    """Narrow L3 facade mediating access to live session, media, scene and games."""

    def __init__(self, session: LiveSession, *, stardew_device: StardewDevice | None = None):
        self._session = session
        self._stardew_device = stardew_device
        if stardew_device is not None and hasattr(session, "game_livestream"):
            session.game_livestream.attach_stardew_device(stardew_device)

    @property
    def session(self) -> LiveSession:
        return self._session

    @property
    def session_id(self):
        return self._session.session_id

    @property
    def stardew_device(self) -> StardewDevice | None:
        return self._stardew_device

    def attach_stardew_device(self, device: StardewDevice | None) -> StardewDevice | None:
        self._stardew_device = device
        if hasattr(self._session, "game_livestream"):
            self._session.game_livestream.attach_stardew_device(device)
        return device

    # Lifecycle & Status
    async def open(self):
        await self._session.start_worker()

    async def close(self):
        await self._session.stop_worker()

    def is_busy(self) -> bool:
        return bool(self._session.busy)

    def state(self) -> str:
        return self._session.state

    def status(self) -> dict:
        session = self._session
        wind_down_fn = getattr(session, "wind_down_status", None)
        blocking_fn = getattr(session, "blocking_tasks", None)
        return {
            "state": session.state,
            "busy": getattr(session, "busy", False),
            "muted": getattr(session, "muted", False),
            "session_id": getattr(session, "session_id", None),
            "current_id": getattr(session, "current_id", None),
            "queue": list(getattr(session, "queue", ())),
            "playback": getattr(session, "playback", None),
            "timings": dict(getattr(session, "timings", {})),
            "recent_activities": list(getattr(session, "recent_activities", ())),
            "winding_down": (
                wind_down_fn()
                if callable(wind_down_fn)
                else dict(
                    getattr(
                        session,
                        "winding_down",
                        {"active": session.state == "winding_down", "state": session.state},
                    )
                )
            ),
            "blocking_tasks": (
                blocking_fn()
                if callable(blocking_fn)
                else list(getattr(session, "blocking_tasks", ()))
            ),
        }

    async def control(self, action: str):
        return await self._session.control(action)

    def activate_character(self, character_id, version=None):
        return self._session.activate(character_id, version=version)

    async def submit_event(self, event, *, online_snapshot=None, verified_account_id=None):
        return await self._session.submit(
            event,
            online_snapshot=online_snapshot,
            verified_account_id=verified_account_id,
        )

    def notify_store_cleaned(self):
        self._session.media_changed.set()

    async def attach_overlay(self, websocket):
        return await self._session.attach_overlay(websocket)

    async def acknowledge_overlay(self, owner, data):
        return await self._session.acknowledge(owner, data)

    async def detach_overlay(self, owner):
        return await self._session.detach_overlay(owner)

    def brain_status(self) -> dict:
        return self._session.brain_status()

    async def start_voice_bridge(self, *, request_origin: str = "", root_path: str = "", options=None) -> dict:
        return await self._session.voice_bridge.start(
            request_origin=request_origin, root_path=root_path, options=options
        )

    async def stop_voice_bridge(self) -> dict:
        return await self._session.voice_bridge.stop()

    async def ingest_voice_bridge_utterance(self, origin_payload, *, speaker_name: str = "号主") -> dict:
        return await self._session.voice_bridge.ingest_utterance(origin_payload, speaker_name=speaker_name)

    def set_game_executor_hook(self, hook) -> None:
        self._session.arbiter.set_game_executor_hook(hook)

    def push_game_delta(self, delta, *, notable: bool = True, summary: str = "") -> bool:
        return self._session.arbiter.push_game_delta(delta, notable=notable, summary=summary)

    def _use_override(self, scope: ControlScope | None) -> bool:
        if scope == "persistent":
            return False
        if scope == "session":
            return True
        return self._session.overrides.active() is not None

    def control_provider(self) -> LiveControlProvider:
        return LiveControlProvider()

    # Settings & Scene/Music Controls
    def live_options(self) -> dict:
        return self._session.options().model_dump()

    def update_live_options(self, patch: dict, *, scope: ControlScope | None = None) -> dict:
        use_ov = self._use_override(scope)
        current = (
            self._session.options().model_dump()
            if use_ov
            else self._session.base_options().model_dump()
        )
        updated = LiveOptions.model_validate(current | patch)
        if updated.weather and self._session.settings.data.get("commercial_mode"):
            raise ValueError("当前免费天气来源用于非商业直播")
        if use_ov:
            dumped = updated.model_dump()
            ov_patch = {
                f"options.{key}": dumped[key] for key in patch if key in LiveOptions.model_fields
            }
            if ov_patch:
                self._session.overrides.apply_session_patch(ov_patch)
            return self.live_options()
        self._session.set_options(updated)
        return self.live_options()

    def scene_config(self, layout: str | None = None) -> dict:
        return self._session.media.scene(layout=layout)

    def save_scene_config(
        self,
        patch: dict,
        layout: str | None = None,
        *,
        scope: ControlScope | None = None,
    ) -> dict:
        use_ov = self._use_override(scope)
        active_layout = self.layout_state()["active_layout"]
        if use_ov and (layout is None or layout == active_layout):
            current = self._session.media.scene(layout=layout)
            candidate = Scene.model_validate(current | patch).model_dump()
            scalar_keys = ("background", "title", "width", "height")
            items_changed = "items" in patch and candidate["items"] != current["items"]
            if not items_changed:
                ov_patch = {
                    f"scene.{key}": candidate[key]
                    for key in scalar_keys
                    if key in patch and candidate[key] != current.get(key)
                }
                if ov_patch:
                    self._session.overrides.apply_session_patch(ov_patch)
                return self.scene_config(layout=layout)
        current = self._session.media.base_scene(layout=layout)
        self._session.media.save_scene(current | patch, layout=layout)
        return self.scene_config(layout=layout)

    def scene_profiles(self) -> dict:
        return self._session.media.scene_profiles()

    def layout_state(self) -> dict:
        return self._session.media.layout_state()

    def set_layout(
        self,
        layout: str | None = None,
        locked: bool | None = None,
        *,
        scope: ControlScope | None = None,
    ) -> dict:
        if self._use_override(scope):
            patch: dict = {}
            if layout is not None:
                if layout not in {"chat", "karaoke", "game"}:
                    raise ValueError("未知场景布局，仅支持 chat、karaoke 或 game")
                patch["scene.obs_layout"] = layout
            if locked is not None:
                patch["scene.layout_locked"] = bool(locked)
            if patch:
                self._session.overrides.apply_session_patch(patch)
            return self.layout_state()
        return self._session.media.set_layout(layout=layout, locked=locked)

    def oc_variant(self) -> str:
        return self._session.oc_variant()

    def set_oc_variant(self, variant: str, *, scope: ControlScope | None = None) -> dict:
        persistent = not self._use_override(scope)
        res = self._session.set_oc_variant(variant, persistent=persistent)
        return res | {"oc_avatar": self._session.oc_projection()}

    def music_config(self) -> dict:
        return self._session.media.config()

    def save_music_settings(
        self,
        patch: dict,
        character: dict,
        *,
        scope: ControlScope | None = None,
    ) -> dict:
        use_ov = self._use_override(scope)
        current = self.music_config() if use_ov else self._session.media.base_config()
        model = MusicSettings.model_validate(current | patch)
        if use_ov:
            if model.default_mode == "sing" and not self._session.media.singing.describe(character)["available"]:
                raise ValueError("演唱模型尚未接入，当前点歌使用直接播放")
            dumped = model.model_dump()
            ov_patch = {
                f"music.{key}": dumped[key] for key in patch if key in MusicSettings.model_fields
            }
            if ov_patch:
                self._session.overrides.apply_session_patch(ov_patch)
            return self.music_config()
        self._session.media.save_music_settings(model, character)
        return self.music_config()

    def music_enabled(self) -> bool:
        return bool(self._session.online_songs.config()["enabled"])

    def online_music_config(self) -> dict:
        return self._session.online_songs.config()

    def online_music_status(self) -> dict:
        return self._session.online_songs.status()

    def set_music_enabled(self, enabled: bool, *, scope: ControlScope | None = None) -> dict:
        flag = bool(enabled)
        if self._use_override(scope):
            self._session.overrides.apply_session_patch({"music.enabled": flag})
        else:
            cfg = self._session.online_songs.base_config()
            self._session.store.set("song_requests", cfg | {"enabled": flag})
        self._session.online_songs.sync()
        return self.online_music_status()

    async def save_online_music_config(
        self,
        data: dict | SongRequestSettings,
        *,
        scope: ControlScope | None = None,
    ) -> dict:
        validated = (
            data.model_dump()
            if isinstance(data, SongRequestSettings)
            else SongRequestSettings.model_validate(data).model_dump()
        )
        if self._use_override(scope):
            patch: dict = {"music.enabled": validated["enabled"]}
            for key in SongRequestSettings.model_fields:
                if key != "enabled":
                    patch[f"music.online.{key}"] = validated[key]
            self._session.overrides.apply_session_patch(patch)
            self._session.online_songs.sync()
            return self.online_music_status()
        return await self._session.online_songs.configure(validated)

    def room_context(self) -> dict:
        return self._session.room_context()

    # Live Handoff & History
    def can_accept_handoff(self) -> tuple[bool, str | None]:
        session = self._session
        return session.state in {"live", "paused"}, session.session_id

    def current_session_id(self) -> str | None:
        return self._session.session_id

    async def submit_handoff(self, request_id, session_id, text, *, account):
        return await self._session.submit_handoff(request_id, session_id, text, account=account)

    def handoff_result(self, session_id, job_id) -> dict:
        return self._session.handoff_result(session_id, job_id)

    async def cancel_handoff(self, request_id, session_id):
        return await self._session.cancel_handoff(request_id, session_id)

    async def generate_text_reply(self, event, character, relationship=None):
        return await self._session.generate_text_reply(event, character, relationship)

    def current_live_scene(self) -> LiveScene | None:
        return getattr(self._session, "live_scene", None)

    def recent_activities(self) -> list:
        return list(self._session.recent_activities)

    # Game Livestream & Stardew Device Bridge
    def game_status(self) -> dict:
        return self._session.game_livestream.status()

    def game_adapter_status(self, game_id: str) -> dict:
        adapters = getattr(self._session.game_livestream, "adapters", {})
        if game_id in adapters:
            return adapters[game_id].get_status()
        status = self.game_status()
        if status.get("active_game_id") == game_id:
            return status.get("active_status") or {}
        return {}

    def supported_game_actions(self) -> set | tuple | list:
        return self._session.game_livestream.get_active_adapter().actions

    def action_guard(self) -> dict:
        return self._session.game_livestream.action_guard()

    def validate_game_handoff(self, game_id: str, action: str, *, live_enabled: bool = True) -> dict:
        game = self._session.game_livestream
        state = game.status()
        if not live_enabled:
            raise ValueError("请先启用游戏工作台")
        if not state["is_active"] or state["owner"] != "studio" or game_id != state["active_game_id"]:
            raise ValueError("模拟游戏未激活或已由号主接管")
        if action != "step" and action not in game.get_active_adapter().actions:
            raise ValueError("当前游戏不支持这个动作")
        return {
            "target": state["active_status"]["display_name"] + "（模拟）",
            "guard": game.action_guard(),
        }

    def execute_game_handoff(self, request_id: str, game_id: str, action: str) -> dict:
        return self._session.game_livestream.handoff(request_id, game_id, action)

    def game_handoff_receipt(self, request_id: str, game_id: str, action: str) -> dict | None:
        return self._session.game_livestream.handoff_receipt(request_id, game_id, action)

    def manual_game_action(self, action: str, params: dict | None = None) -> dict:
        return self._session.game_livestream.manual_action(action, params)

    def switch_game(self, target_game_id: str, *, reason: str = "主播后台手动切换") -> dict:
        return self._session.game_livestream.switch_game(target_game_id, reason=reason)

    def transfer_game_control(self, owner: str) -> dict:
        return self._session.game_livestream.transfer_control(owner)

    def step_game(self) -> dict:
        return self._session.game_livestream.step_game()

    def stardew_status(self) -> dict:
        device = self._stardew_device
        if device is None:
            return {"connected": False}
        return device.status()

    def stardew_receipt(self, session, identity) -> dict | None:
        device = self._stardew_device
        return device.receipt(session, identity) if device is not None else None

    def stardew_submit(self, command: DeviceCommand) -> dict:
        if self._stardew_device is None:
            raise ValueError("实机通信尚未初始化")
        return self._stardew_device.submit(command)

    def stardew_cancel(self, session, identity) -> dict | None:
        device = self._stardew_device
        if device is None:
            return None
        return device.cancel(session, identity)

    # Phase 2 Live Shows, Cold-Room Director, Overtime Theater & Schedules
    def shows_status(self) -> dict:
        session = self._session
        return {
            "draw_and_guess": session.draw_and_guess.get_overlay_state(),
            "turtle_soup": session.turtle_soup.get_overlay_state(),
            "roast_radio": session.roast_radio.get_overlay_state(),
            "cold_director": session.cold_director.status(),
            "overtime": session.overtime_theater.status(),
            "poll": session.activity_filter.public_poll(),
            "rundown": session.rundown.state(),
            "scene_layout": session.media.layout_state(),
            "winding_down": session.wind_down_status(),
            "blocking_tasks": session.blocking_tasks(),
            "plugins": session.plugin_registry.list_plugins(session),
        }

    # Pluggable Live Platform, Gift Semantics, On-Demand Status & Graceful Wind-Down
    def list_plugins(self) -> list[dict]:
        registry = getattr(self._session, "plugin_registry", None)
        return registry.list_plugins(self._session) if registry is not None else []

    def plugin_config(self) -> dict:
        return self._session.plugin_registry.config().model_dump()

    def validate_plugin_config(self, cfg: dict | LivePluginSessionConfig) -> dict:
        return self._session.plugin_registry.validate_configuration(cfg, host=self._session).model_dump()

    def save_plugin_config(
        self,
        cfg: dict | LivePluginSessionConfig,
        *,
        scope: ControlScope | None = None,
    ) -> dict:
        use_ov = self._use_override(scope)
        model = (
            cfg
            if isinstance(cfg, LivePluginSessionConfig)
            else LivePluginSessionConfig.model_validate(cfg)
        )
        validation = self._session.plugin_registry.validate_configuration(model, host=self._session)
        if not validation.valid or validation.normalized_config is None:
            reasons = "；".join(item.reason for item in validation.conflicts)
            raise ValueError(f"插件配置互斥校验失败: {reasons}")
        dumped = validation.normalized_config.model_dump()
        if use_ov:
            ov_patch = {
                f"plugins.{key}": dumped[key] for key in LivePluginSessionConfig.model_fields
            }
            self._session.overrides.apply_session_patch(ov_patch)
            return self.plugin_config()
        return self._session.plugin_registry.save_config(dumped, host=self._session).model_dump()

    async def switch_active_plugin(self, plugin_id: str, *, force: bool = False) -> dict:
        return await self._session.plugin_registry.activate_plugin(
            self._session, plugin_id, force=force
        )

    async def execute_plugin_action(
        self,
        plugin_id: str,
        action: str,
        params: dict | None = None,
        *,
        request_id: str | None = None,
    ) -> dict:
        before = self._session.media.scene()
        receipt = await self._session.plugin_registry.execute_plugin_action(
            self._session, plugin_id, action, params, request_id=request_id
        )
        after = self._session.media.scene()
        if after != before:
            receipt = receipt | {"overlay_accepted": await self._session.send_overlay({"type": "scene", "scene": after})}
        return receipt

    def available_chat_games(self) -> list[dict]:
        return self._session.plugin_registry.available_chat_games(self._session)

    def available_plugin_actions(self) -> list[dict]:
        return self._session.plugin_registry.available_plugin_actions(self._session)

    def gift_catalog(self) -> dict:
        return self._session.gift_catalog.catalog().model_dump()

    def save_gift_catalog(
        self,
        cfg: dict | GiftCatalogConfig,
        *,
        scope: ControlScope | None = None,
    ) -> dict:
        use_ov = self._use_override(scope)
        model = cfg if isinstance(cfg, GiftCatalogConfig) else GiftCatalogConfig.model_validate(cfg)
        dumped = model.model_dump()
        if use_ov:
            ov_patch = {f"gifts.{key}": dumped[key] for key in GiftCatalogConfig.model_fields}
            self._session.overrides.apply_session_patch(ov_patch)
            return self.gift_catalog()
        return self._session.gift_catalog.save_catalog(model).model_dump()

    def room_status_snapshot(self, section: RoomStatusSection = "all") -> dict:
        return self._session.room_status_snapshot(section)

    async def request_wind_down(self, reason: str = "", *, source: str = "manual") -> dict:
        return await self._session.request_wind_down(reason=reason, source=source)

    def rundown_status(self) -> dict:
        return self._session.rundown.snapshot()

    def save_rundown_plan(self, data: dict | RundownPlan, *, scope: ControlScope | None = None) -> dict:
        if self._use_override(scope):
            if isinstance(data, dict) and "preset_id" in data and len(data) == 1:
                return self.apply_rundown_preset(str(data["preset_id"]), scope=scope)
            model = data if isinstance(data, RundownPlan) else RundownPlan.model_validate(data)
            self._session.overrides.apply_session_patch({"rundown.plan": model.model_dump()})
            return self.rundown_status()
        self._session.rundown.save_plan(data)
        return self.rundown_status()

    def apply_rundown_preset(self, preset_id: str, *, scope: ControlScope | None = None) -> dict:
        all_ids = {item["id"] for item in build_presets() + build_session_presets()}
        if preset_id not in all_ids:
            raise ValueError("未知节目单预设")
        if self._use_override(scope):
            self._session.overrides.apply_session_patch({"rundown.preset": preset_id})
        else:
            self._session.rundown.save_plan({"preset_id": preset_id})
        return self.rundown_status()

    def extend_rundown_segment(self, minutes: int) -> dict:
        return self._session.rundown.extend_current_segment(minutes)

    async def skip_rundown_segment(self) -> dict:
        return await self._session.rundown.skip_current_segment()

    async def jump_rundown_segment(self, segment_id: str) -> dict:
        return await self._session.rundown.jump_to_segment(segment_id)

    def interactive_rules(self) -> dict:
        return self._session.interactive_rules.get_rules().model_dump()

    def update_interactive_rules(self, patch: dict, *, scope: ControlScope | None = None) -> dict:
        if not isinstance(patch, dict):
            raise ValueError("interactive_rules 载荷须为字典")
        use_ov = self._use_override(scope)
        current = self.interactive_rules() if use_ov else self._session.interactive_rules.base_rules().model_dump()
        merged = merge_effective_dict(current, patch)
        InteractiveRules.model_validate(merged)
        if use_ov:
            self._session.overrides.apply_session_patch({"interactive_rules": patch})
            return self.interactive_rules()
        self._session.interactive_rules.save_rules(merged)
        return self.interactive_rules()

    def fine_settings(self) -> dict:
        return self._session.fine_settings()

    def update_fine_settings(self, patch: dict, *, scope: ControlScope | None = None) -> dict:
        if not isinstance(patch, dict):
            raise ValueError("fine-settings 载荷须为对象")
        if self._use_override(scope):
            merged = merge_effective_dict(self.fine_settings(), patch)
            if "cold_director" in patch and patch["cold_director"] is not None:
                probe = self._session.cold_director.__class__()
                probe.configure(merged["cold_director"])
            if "overtime" in patch and patch["overtime"] is not None:
                probe = self._session.overtime_theater.__class__()
                probe.configure(merged["overtime"])
            if "draw_and_guess" in patch and patch["draw_and_guess"] is not None:
                DrawAndGuessFineSettings.model_validate(merged["draw_and_guess"])
            if "turtle_soup" in patch and patch["turtle_soup"] is not None:
                TurtleSoupFineSettings.model_validate(merged["turtle_soup"])
            self._session.overrides.apply_session_patch({"fine_settings": patch})
            return self.fine_settings()
        return self._session.save_fine_settings(patch)

    def active_overrides(self) -> dict:
        return self._session.overrides.summary()

    def clear_overrides(self) -> dict:
        res = self._session.overrides.clear()
        self._session.online_songs.sync()
        return res

    def apply_session_preset(
        self,
        preset_id: str,
        *,
        overrides: dict | None = None,
        scope: ControlScope = "session",
        schedule_id: str | None = None,
    ) -> dict:
        if scope == "persistent":
            raise ValueError("apply_session_preset 仅支持 session 或 schedule 作用域")
        patch = {} if preset_id == "custom" else preset_patch(preset_id)
        if overrides:
            patch.update(flatten_dotted_dict(overrides))
        self._session.overrides.apply_session_patch(
            patch,
            preset_id=preset_id,
            schedule_id=schedule_id,
            replace=True,
        )
        self._session.online_songs.sync()
        return self.active_overrides()

    async def create_live_schedule(self, payload: dict | LiveScheduleCreate) -> dict:
        return await self._session.live_schedules.create(payload)

    def list_live_schedules(self) -> list[dict]:
        return self._session.live_schedules.list()

    async def cancel_live_schedule(self, schedule_id: str) -> dict:
        return await self._session.live_schedules.update(schedule_id, {"action": "cancel"})

    async def start_with_session_spec(
        self,
        preset_id: str | None = None,
        *,
        overrides: dict | None = None,
    ) -> dict:
        if preset_id is not None or overrides is not None:
            self.apply_session_preset(preset_id or "custom", overrides=overrides, scope="session")
        return await self._session.control("start")

    def overtime_status(self) -> dict:
        return self._session.overtime_theater.status()

    def start_overtime(self, **kwargs) -> dict:
        return self._session.overtime_theater.start_window(**kwargs)

    def stop_overtime(self) -> dict:
        return self._session.overtime_theater.stop()

    def live_schedules_status(self) -> dict:
        return self._session.live_schedules.status()

    def room_presence(self) -> dict:
        return self._session.presence.room_summary()

    def gift_leaderboard(self, *, limit: int = 10) -> dict:
        return self._session.presence.gift_leaderboard(limit=limit)

    def program_state(self) -> dict:
        return self._session.poll_director.snapshot(self._session)


def create_live_facade(session: LiveSession, *, stardew_device: StardewDevice | None = None) -> LiveFacade:
    return LiveFacade(session, stardew_device=stardew_device)


def live_facade(target) -> LiveFacade:
    """Resolve a LiveFacade from a Runtime, LiveFacade or LiveSession instance."""
    if isinstance(target, LiveFacade):
        return target
    if getattr(target, "live_facade", None) is not None:
        return target.live_facade
    if getattr(target, "live", None) is not None:
        return LiveFacade(target.live)
    return LiveFacade(target)
