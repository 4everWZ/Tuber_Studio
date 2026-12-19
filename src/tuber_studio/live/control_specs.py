"""L3 live domain control specifications, schema bindings, macro expansion, and execution provider."""

from __future__ import annotations

import contextlib
from copy import deepcopy
from typing import Any

from pydantic import TypeAdapter, ValidationError

from ..core.control_plane import (
    ControlDomain,
    ControlFieldSpec,
    ControlKind,
    ControlOp,
    ControlScope,
    RiskTier,
    flatten_dotted_dict,
)
from ..core.live_plugins import GiftCatalogConfig, LivePluginSessionConfig
from .games.interactive_rules import (
    DrawAndGuessRule,
    GameLivestreamRule,
    RoastRadioRule,
    SongRequestRule,
    TurtleSoupRule,
)
from .media import MusicSettings, Scene
from .music.online_songs import SongRequestSettings
from .options import LiveOptions
from .override_rules import validate_session_override
from .schedule_models import LiveScheduleCreate

try:
    from ..persona.control_specs import clear_persona_overrides as _clear_persona_overrides
except ImportError:  # pragma: no cover - allows isolated branch checks before P2-A merge
    _clear_persona_overrides = None

LIVE_INTERNAL_ONLY_FIELDS: dict[str, str] = {
    "Scene.items": "OBS 画布组件坐标、尺寸与可见性数组由场景拖拽编辑器维护，不通过对话单字段修改",
    "SongRequestSettings.license_note": "在线音源版权用途与许可说明须由号主在设置面板显式填写确认",
    "SongRequestSettings.live_allowed": "在线音源直播使用授权确认开关须由号主在设置面板显式勾选",
    "SongRequestSettings.commercial_allowed": "在线音源商业直播授权确认开关须由号主在设置面板显式勾选",
    "InteractiveRules.song_request": "点歌互动规则容器对象，具体字段通过 interactive_rules.song_request.* 子项控制",
    "InteractiveRules.draw_and_guess": "你画我猜互动规则容器对象，具体字段通过 interactive_rules.draw_and_guess.* 子项控制",
    "InteractiveRules.turtle_soup": "海龟汤互动规则容器对象，具体字段通过 interactive_rules.turtle_soup.* 子项控制",
    "InteractiveRules.roast_radio": "锐评辩论互动规则容器对象，具体字段通过 interactive_rules.roast_radio.* 子项控制",
    "InteractiveRules.game_livestream": "游戏直播互动规则容器对象，具体字段通过 interactive_rules.game_livestream.* 子项控制",
    "GameLivestreamRule.games": "多游戏动作与礼物关键词映射表结构复杂，由游戏直播规则编辑器专页维护",
    "RundownPlan.chat_entry": "开播热聊与投票细粒度策略对象，由节目单编辑器专页维护",
    "RundownPlan.segments": "节目单环节时间轴列表，请通过 rundown.preset 或 rundown.* 环节控制操作调整",
}

_PRESET_MACROS: dict[str, dict[str, Any]] = {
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

_ALL_CONFIG_SCOPES: list[ControlScope] = ["persistent", "session", "schedule"]
_PERSISTENT_AND_SESSION: list[ControlScope] = ["persistent", "session"]
_SESSION_AND_SCHEDULE: list[ControlScope] = ["session", "schedule"]
_SESSION_ONLY: list[ControlScope] = ["session"]
_SCHEDULE_ONLY: list[ControlScope] = ["schedule"]
_LIVE_RUNTIME_OPTION_FIELDS: tuple[str, ...] = (
    "duplex_barge_in_enabled",
    "game_planner_enabled",
    "proactive_commentary_cooldown_seconds",
)


def live_runtime_overrides(overrides: dict[str, Any]) -> dict[str, Any]:
    section = overrides.get("live")
    return {key: section[key] for key in _LIVE_RUNTIME_OPTION_FIELDS if key in section} if isinstance(section, dict) else {}


_RUNDOWN_PRESET_IDS: tuple[str, ...] = (
    "multi_game_chat",
    "device_and_shows",
    "late_night_llm",
    "chat_only",
    "karaoke",
    "game",
)


def _field_schema(model_cls: type[Any], field_name: str) -> dict[str, Any]:
    return TypeAdapter(model_cls.model_fields[field_name].rebuild_annotation()).json_schema()


def _field_validator(model_cls: type[Any], field_name: str) -> TypeAdapter[Any]:
    return TypeAdapter(model_cls.model_fields[field_name].rebuild_annotation())


def _model_spec(
    target: str,
    title: str,
    model_cls: type[Any],
    field_name: str,
    *,
    description: str = "",
    risk_tier: RiskTier = "T0",
    allowed_scopes: list[ControlScope] | None = None,
) -> tuple[ControlFieldSpec, TypeAdapter[Any]]:
    spec = ControlFieldSpec(
        domain="live",
        target=target,
        title=title,
        description=description or title,
        value_schema=_field_schema(model_cls, field_name),
        risk_tier=risk_tier,
        allowed_scopes=list(allowed_scopes or _ALL_CONFIG_SCOPES),
        kind="field",
        settings_href="#live",
        read_only=False,
        model_binding=f"{model_cls.__name__}.{field_name}",
    )
    return spec, _field_validator(model_cls, field_name)


def _custom_spec(
    target: str,
    title: str,
    value_schema: dict[str, Any],
    *,
    description: str = "",
    risk_tier: RiskTier = "T0",
    allowed_scopes: list[ControlScope] | None = None,
    kind: ControlKind = "field",
    model_binding: str | None = None,
) -> ControlFieldSpec:
    return ControlFieldSpec(
        domain="live",
        target=target,
        title=title,
        description=description or title,
        value_schema=value_schema,
        risk_tier=risk_tier,
        allowed_scopes=list(allowed_scopes or _ALL_CONFIG_SCOPES),
        kind=kind,
        settings_href="#live",
        read_only=False,
        model_binding=model_binding,
    )


def _build_specs_and_validators() -> tuple[list[ControlFieldSpec], dict[str, TypeAdapter[Any]]]:
    specs: list[ControlFieldSpec] = []
    validators: dict[str, TypeAdapter[Any]] = {}

    def add_model(
        target: str,
        title: str,
        model_cls: type[Any],
        field_name: str,
        *,
        description: str = "",
        risk_tier: RiskTier = "T0",
        allowed_scopes: list[ControlScope] | None = None,
    ) -> None:
        spec, adapter = _model_spec(
            target,
            title,
            model_cls,
            field_name,
            description=description,
            risk_tier=risk_tier,
            allowed_scopes=allowed_scopes,
        )
        specs.append(spec)
        validators[target] = adapter

    specs.append(
        _custom_spec(
            "preset",
            "直播场次预设",
            {"type": "string", "enum": ["chat_only", "karaoke", "game", "custom"]},
            description="一键展开场次预设（纯聊天/听歌会/游戏专场）并支持后续字段覆盖",
            allowed_scopes=_SESSION_AND_SCHEDULE,
            kind="preset",
        )
    )
    specs.append(
        _custom_spec(
            "scene.obs_layout",
            "OBS 场景布局",
            {"type": "string", "enum": ["chat", "karaoke", "game"]},
            description="切换 OBS 舞台布局模式（chat / karaoke / game）",
        )
    )
    specs.append(
        _custom_spec(
            "scene.layout_locked",
            "锁定 OBS 布局",
            {"type": "boolean"},
            description="锁定当前 OBS 布局，防止节目单自动切换布局",
        )
    )
    specs.append(
        _custom_spec(
            "scene.oc_variant",
            "OC 立绘形象版本",
            {"type": "string", "enum": ["mature", "q"]},
            description="切换 OC 形象版本（mature 常规版 / q Q版）",
        )
    )

    for field_name, title in (
        ("background", "场景背景样式"),
        ("title", "直播舞台标题"),
        ("width", "画布宽度"),
        ("height", "画布高度"),
    ):
        add_model(f"scene.{field_name}", title, Scene, field_name)

    for field_name, title in (
        ("timezone", "直播时区"),
        ("web_fetch", "直播网页取材开关"),
        ("weather", "直播天气地点"),
        ("idle", "冷场自动接话开关"),
        ("idle_text", "固定冷场台词"),
        ("wind_down_timeout_minutes", "收尾下播等待超时 (分钟)"),
    ):
        add_model(f"options.{field_name}", title, LiveOptions, field_name)

    for field_name, title, desc in (
        ("duplex_barge_in_enabled", "双工语音打断开关", "开启或关闭直播原生双工实时打断能力"),
        ("game_planner_enabled", "游戏认知规划器开关", "开启或关闭直播游戏双脑认知规划器（关闭时回退静态步进）"),
        ("proactive_commentary_cooldown_seconds", "主动游戏解说冷却秒数", "游戏或事件变化触发主动解说之间的最小冷却时间（秒）"),
    ):
        add_model(
            f"live.{field_name}",
            title,
            LiveOptions,
            field_name,
            description=desc,
            risk_tier="T0",
            allowed_scopes=_PERSISTENT_AND_SESSION,
        )

    for field_name, title in (
        ("enabled_plugins", "已启用直播插件列表"),
        ("active_slot_plugins", "互斥槽位当前激活插件"),
        ("rotation_enabled", "插件自动轮播开关"),
        ("rotation_pool", "插件轮播候选池"),
        ("rotation_trigger", "插件轮播触发方式"),
        ("rotation_interval_minutes", "插件轮播间隔 (分钟)"),
        ("plugin_settings", "插件自定义参数"),
    ):
        add_model(f"plugins.{field_name}", title, LivePluginSessionConfig, field_name)

    specs.append(
        _custom_spec(
            "plugins.switch_active",
            "切换当前舞台插件",
            {"type": "string", "minLength": 1, "maxLength": 48},
            description="将指定插件切换为对应互斥槽位的当前活跃插件",
            allowed_scopes=_SESSION_ONLY,
            kind="action",
        )
    )

    for field_name, title in (
        ("rules", "礼物语义与效果映射规则"),
        ("unmatched_default_meaning", "未匹配礼物默认语义"),
    ):
        add_model(f"gifts.{field_name}", title, GiftCatalogConfig, field_name)

    add_model("music.enabled", "在线点歌总开关", SongRequestSettings, "enabled")
    for field_name, title in (
        ("default_mode", "默认点歌模式"),
        ("volume", "音乐播放音量"),
        ("queue_limit", "点歌队列上限"),
        ("cooldown_seconds", "同用户点歌冷却秒数"),
        ("request_ttl_seconds", "点歌排队有效秒数"),
    ):
        add_model(f"music.{field_name}", title, MusicSettings, field_name)

    for field_name, title in (
        ("usage", "在线点歌使用场景"),
        ("sources", "在线点歌音源列表"),
        ("quality", "在线点歌音质偏好"),
        ("fallback_bitrate", "在线点歌最低码率"),
        ("allow_lower_quality", "允许降级低码率音源"),
        ("cache_limit_mib", "在线音乐缓存上限 (MiB)"),
        ("max_download_mib", "单曲下载体积上限 (MiB)"),
        ("max_duration_seconds", "单曲时长上限 (秒)"),
    ):
        add_model(f"music.online.{field_name}", title, SongRequestSettings, field_name)

    for field_name, title in (
        ("mode", "点歌触发方式"),
        ("min_coin", "点歌最低礼物电池"),
        ("gift_names", "点歌指定礼物列表"),
        ("danmaku_command", "点歌弹幕指令"),
    ):
        add_model(f"interactive_rules.song_request.{field_name}", title, SongRequestRule, field_name)

    for field_name, title in (
        ("enabled", "你画我猜开关"),
        ("trigger_mode", "你画我猜触发模式"),
        ("min_coin", "你画我猜最低电池"),
        ("gift_names", "你画我猜指定礼物"),
        ("danmaku_command", "你画我猜弹幕指令"),
        ("guess_mode", "你画我猜猜词权限"),
        ("round_duration_sec", "你画我猜每轮时长"),
        ("cooldown_sec", "你画我猜冷却秒数"),
    ):
        add_model(f"interactive_rules.draw_and_guess.{field_name}", title, DrawAndGuessRule, field_name)

    for field_name, title in (
        ("enabled", "海龟汤开关"),
        ("trigger_mode", "海龟汤触发模式"),
        ("min_coin", "海龟汤最低电池"),
        ("gift_names", "海龟汤指定礼物"),
        ("danmaku_command", "海龟汤弹幕指令"),
        ("hint_command", "海龟汤提示指令"),
    ):
        add_model(f"interactive_rules.turtle_soup.{field_name}", title, TurtleSoupRule, field_name)

    for field_name, title in (
        ("enabled", "锐评电台开关"),
        ("trigger_mode", "锐评电台触发模式"),
        ("min_coin", "锐评电台最低电池"),
        ("gift_names", "锐评电台指定礼物"),
        ("debate_command", "开启辩论弹幕指令"),
        ("roast_command", "锐评吐槽弹幕指令"),
    ):
        add_model(f"interactive_rules.roast_radio.{field_name}", title, RoastRadioRule, field_name)

    for field_name, title in (
        ("enabled", "游戏直播互动开关"),
        ("active_game", "当前默认互动游戏"),
    ):
        add_model(f"interactive_rules.game_livestream.{field_name}", title, GameLivestreamRule, field_name)

    for field_name, title, schema in (
        ("duration_sec", "你画我猜默认轮时长", {"type": "integer", "minimum": 15, "maximum": 300}),
        ("use_llm", "你画我猜启用 LLM 出题与判词", {"type": "boolean"}),
        ("mode", "你画我猜默认模式", {"type": "string", "enum": ["aqua_draws", "viewer_draws"]}),
        ("hint_l2_ratio", "你画我猜二阶提示时间比例", {"type": "number", "minimum": 0.1, "maximum": 0.8}),
        ("hint_l3_ratio", "你画我猜三阶提示时间比例", {"type": "number", "minimum": 0.2, "maximum": 0.95}),
        ("default_theme", "你画我猜默认题库主题", {"type": "string", "maxLength": 60}),
    ):
        specs.append(_custom_spec(f"fine_settings.draw_and_guess.{field_name}", title, schema, model_binding=f"DrawAndGuessFineSettings.{field_name}"))

    for field_name, title, schema in (
        ("use_llm", "海龟汤启用 LLM 裁判", {"type": "boolean"}),
        ("default_genre", "海龟汤默认题材", {"type": "string", "maxLength": 30}),
        ("max_questions", "海龟汤最大提问轮数", {"type": "integer", "minimum": 5, "maximum": 100}),
        ("auto_hint_every_n_questions", "海龟汤自动提示间隔题数", {"type": "integer", "minimum": 0, "maximum": 30}),
    ):
        specs.append(_custom_spec(f"fine_settings.turtle_soup.{field_name}", title, schema, model_binding=f"TurtleSoupFineSettings.{field_name}"))

    for key, title, schema in (
        ("tier1_delay_sec", "冷场一级介入延迟 (秒)", {"type": "number", "minimum": 10, "maximum": 7200}),
        ("tier2_delay_sec", "冷场二级互动延迟 (秒)", {"type": "number", "minimum": 10, "maximum": 7200}),
        ("tier3_delay_sec", "冷场三级电台延迟 (秒)", {"type": "number", "minimum": 10, "maximum": 7200}),
        ("tier1_cooldown_sec", "冷场一级冷却 (秒)", {"type": "number", "minimum": 10, "maximum": 3600}),
        ("tier2_cooldown_sec", "冷场二级冷却 (秒)", {"type": "number", "minimum": 10, "maximum": 3600}),
        ("tier3_cadence_sec", "冷场三级电台间隔 (秒)", {"type": "number", "minimum": 120, "maximum": 600}),
    ):
        specs.append(_custom_spec(f"fine_settings.cold_director.{key}", title, schema))

    for key, title, schema in (
        ("threshold", "加班能量条阈值", {"type": "number", "minimum": 10, "maximum": 10000}),
        ("gift_coin_multiplier", "加班礼物能量倍率", {"type": "number", "minimum": 0.1, "maximum": 100}),
        ("chat_base_energy", "加班弹幕基础充能", {"type": "number", "minimum": 0.5, "maximum": 50}),
        ("chat_cooldown_seconds", "加班弹幕充能冷却 (秒)", {"type": "number", "minimum": 0, "maximum": 600}),
        ("decay_per_minute", "加班能量每分钟衰减", {"type": "number", "minimum": 0, "maximum": 100}),
        ("default_base_duration_minutes", "加班默认基础时长 (分钟)", {"type": "integer", "minimum": 1, "maximum": 1440}),
        ("default_max_overtime_minutes", "加班默认最大加时 (分钟)", {"type": "integer", "minimum": 0, "maximum": 720}),
        ("default_extension_step_minutes", "加班单次加时步长 (分钟)", {"type": "integer", "minimum": 1, "maximum": 120}),
    ):
        specs.append(_custom_spec(f"fine_settings.overtime.{key}", title, schema))

    specs.append(
        _custom_spec(
            "rundown.preset",
            "节目单预设模板",
            {"type": "string", "enum": list(_RUNDOWN_PRESET_IDS)},
            description="切换节目单预设模板",
        )
    )
    for field_name, title, schema in (
        ("name", "节目单名称", {"type": "string", "minLength": 1, "maxLength": 80}),
        (
            "enabled_games",
            "节目单启用游戏池",
            {
                "type": "array",
                "items": {
                    "type": "string",
                    "enum": ["draw_and_guess", "turtle_soup", "roast_radio", "song_party", "stardew_valley", "pvz"],
                },
                "maxItems": 10,
            },
        ),
        ("hold_on_last", "末段保持运行", {"type": "boolean"}),
        ("auto_switch_layout", "环节切换自动联动布局", {"type": "boolean"}),
    ):
        specs.append(
            _custom_spec(
                f"rundown.plan.{field_name}",
                title,
                schema,
                model_binding=f"RundownPlan.{field_name}",
            )
        )

    for target, title, schema in (
        ("rundown.extend_minutes", "延长当前节目单环节 (分钟)", {"type": "integer", "minimum": 1, "maximum": 360}),
        ("rundown.skip_segment", "跳过当前节目单环节", {"type": "boolean"}),
        ("rundown.jump_segment", "跳转至指定节目单环节", {"type": "string", "minLength": 1}),
        ("overrides.clear", "清除临时直播覆盖", {"type": "boolean"}),
    ):
        specs.append(_custom_spec(target, title, schema, allowed_scopes=_SESSION_ONLY, kind="action"))

    specs.append(
        _custom_spec(
            "session.start",
            "开启直播会话",
            {"type": ["boolean", "object", "null"]},
            description="启动当前直播会话并同步点歌与舞台画面",
            risk_tier="T1",
            allowed_scopes=_SESSION_ONLY,
            kind="action",
        )
    )
    specs.append(
        _custom_spec(
            "session.wind_down",
            "优雅收尾下播",
            {"type": ["boolean", "string", "object", "null"]},
            description="进入收尾下播阶段，等待当前回合或歌曲结束后自然告别并停止直播",
            risk_tier="T1",
            allowed_scopes=_SESSION_ONLY,
            kind="action",
        )
    )
    specs.append(
        _custom_spec(
            "schedule.create",
            "创建定时直播计划",
            LiveScheduleCreate.model_json_schema(),
            description="创建一次性、按时长或每日循环直播排班（可附带当场临时覆盖）",
            risk_tier="T1",
            allowed_scopes=_SCHEDULE_ONLY,
            kind="action",
            model_binding=LiveScheduleCreate.__name__,
        )
    )
    return specs, validators


_SPECS, _FIELD_VALIDATORS = _build_specs_and_validators()
_SPEC_BY_TARGET: dict[str, ControlFieldSpec] = {spec.target: spec for spec in _SPECS}

_ACTION_TARGETS = frozenset(
    {
        "rundown.extend_minutes",
        "rundown.skip_segment",
        "rundown.jump_segment",
        "overrides.clear",
        "plugins.switch_active",
        "session.start",
        "session.wind_down",
        "schedule.create",
    }
)


def _live_session(runtime: Any) -> Any:
    live = getattr(runtime, "live", None)
    if live is not None:
        return live
    session = getattr(runtime, "session", None)
    if session is not None:
        return session
    return runtime


def _get_nested(data: dict[str, Any], path: str) -> Any:
    cursor: Any = data
    for part in path.split("."):
        if not isinstance(cursor, dict) or part not in cursor:
            return None
        cursor = cursor[part]
    return cursor


def _validate_target_value(target: str, value: Any) -> Any:
    spec = _SPEC_BY_TARGET.get(target)
    if spec is None:
        raise ValueError(f"未知直播控制项: {target}")
    if target == "preset":
        if value not in {"chat_only", "karaoke", "game", "custom"}:
            raise ValueError(f"未知直播场次预设: {value}")
        return value
    if target == "scene.obs_layout":
        if value not in {"chat", "karaoke", "game"}:
            raise ValueError("scene.obs_layout 仅支持 chat、karaoke 或 game")
        return value
    if target == "scene.layout_locked":
        if type(value) is not bool:
            raise ValueError("scene.layout_locked 必须为布尔值")
        return value
    if target == "scene.oc_variant":
        if value not in {"mature", "q"}:
            raise ValueError("scene.oc_variant 仅支持 mature 或 q")
        return value
    if target == "rundown.preset":
        if value not in _RUNDOWN_PRESET_IDS:
            raise ValueError(f"未知节目单预设: {value}")
        return value
    if target == "live.proactive_commentary_cooldown_seconds" and type(value) is bool:
        raise ValueError("live.proactive_commentary_cooldown_seconds 必须为数值")
    if target in _FIELD_VALIDATORS:
        try:
            validated = _FIELD_VALIDATORS[target].validate_python(value)
        except ValidationError as exc:
            raise ValueError(f"{target} 参数校验失败: {exc}") from exc
        if hasattr(validated, "model_dump"):
            return validated.model_dump()
        return validated
    if target.startswith("fine_settings.cold_director.") or target.startswith("fine_settings.overtime."):
        if type(value) not in {int, float}:
            raise ValueError(f"{target} 必须为数值")
        return value
    if target == "rundown.extend_minutes":
        mins = int(value)
        if not (1 <= mins <= 360):
            raise ValueError("延长时间须在 1 到 360 分钟之间")
        return mins
    if target == "rundown.jump_segment":
        if not isinstance(value, str) or not value.strip():
            raise ValueError("请提供目标环节 ID")
        return value.strip()
    if target == "plugins.switch_active":
        if not isinstance(value, str) or not value.strip():
            raise ValueError("请提供目标插件 ID")
        return value.strip()
    return value


def _updated_plugin_config_patch(
    current_cfg: dict[str, Any], field: str, val: Any
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build candidate plugin config & session override patch while pruning stale disabled refs."""
    patch: dict[str, Any] = {f"plugins.{field}": val}
    candidate = dict(current_cfg)
    candidate[field] = val
    if field == "enabled_plugins":
        enabled_set = set(val or ())
        pool = [pid for pid in (candidate.get("rotation_pool") or ()) if pid in enabled_set]
        if pool != list(candidate.get("rotation_pool") or ()):
            candidate["rotation_pool"] = pool
            patch["plugins.rotation_pool"] = pool
        slots = {
            slot: pid
            for slot, pid in (candidate.get("active_slot_plugins") or {}).items()
            if pid in enabled_set
        }
        if slots != dict(candidate.get("active_slot_plugins") or {}):
            candidate["active_slot_plugins"] = slots
            patch["plugins.active_slot_plugins"] = slots
        if candidate.get("rotation_enabled") and len(pool) < 2:
            candidate["rotation_enabled"] = False
            patch["plugins.rotation_enabled"] = False
    return candidate, patch


class LiveControlProvider:
    """DomainControlProvider implementation for the L3 live domain."""

    domain: ControlDomain = "live"

    def bind_schedule(self, op: ControlOp, schedule_ref: dict | None) -> ControlOp:
        if op.target != "schedule.create":
            return op
        payload = dict(schedule_ref or {}) | (op.value if isinstance(op.value, dict) else {}) | op.params
        payload.pop("schedule_id", None)
        return op.model_copy(update={"value": payload, "params": {}})

    @staticmethod
    def _schedule_rule(payload, staged):
        payload = dict(payload)
        explicit = validate_session_override(payload.get("session_override"))
        staged = validate_session_override(staged)
        payload["session_override"] = validate_session_override(
            flatten_dotted_dict(staged) | flatten_dotted_dict(explicit),
        )
        return LiveScheduleCreate.model_validate(payload)

    def schedule_batch(self, runtime):
        return _live_session(runtime).overrides.schedule_batch()

    def preview_schedule_batch(self, runtime, ops):
        creates = [op for op in ops if op.target == "schedule.create"]
        if not creates:
            return {}
        fields = {op.target: op.value for op in ops if _SPEC_BY_TARGET[op.target].kind == "field"}
        if fields and len(creates) != 1:
            raise ValueError("排班临时设置需要对应唯一的创建排班操作")
        session = _live_session(runtime)
        result = {}
        for op in creates:
            rule = self._schedule_rule(op.value, fields)
            session.live_schedules.preview_create(rule)
            result[op.op_id] = rule.model_dump(mode="json", exclude_none=True)
        return result

    def specs(self) -> list[ControlFieldSpec]:
        return list(_SPECS)

    def internal_only_fields(self) -> dict[str, str]:
        return dict(LIVE_INTERNAL_ONLY_FIELDS)

    def resolve_risk_tier(
        self,
        target: str,
        value: Any = None,
        params: dict[str, Any] | None = None,
    ) -> RiskTier:
        spec = _SPEC_BY_TARGET.get(target)
        if spec is None:
            raise ValueError(f"未知直播控制项: {target}")
        return spec.risk_tier

    def expand_macros(self, ops: list[ControlOp]) -> list[ControlOp]:
        """Expand preset macros at batch head, preserve later overrides, and order lifecycle actions last."""
        head_ops: list[ControlOp] = []
        explicit_field_ops: list[ControlOp] = []
        tail_actions: list[ControlOp] = []

        for op in ops:
            if op.domain != "live":
                explicit_field_ops.append(op)
                continue
            if op.target == "preset":
                preset_id = str(op.value or "").strip()
                if preset_id and preset_id != "custom":
                    if preset_id not in _PRESET_MACROS:
                        raise ValueError(f"未知直播场次预设: {preset_id}")
                    for target_key, val in deepcopy(_PRESET_MACROS[preset_id]).items():
                        head_ops.append(
                            ControlOp(
                                op_id=f"{op.op_id}:{target_key}",
                                domain="live",
                                target=target_key,
                                value=val,
                            )
                        )
                continue
            if op.target in _ACTION_TARGETS:
                tail_actions.append(op)
            else:
                explicit_field_ops.append(op)

        dedup_fields: dict[str, ControlOp] = {}
        for op in head_ops + explicit_field_ops:
            dedup_fields[op.target] = op

        ordered_actions = [op for op in tail_actions if op.target not in {"schedule.create", "session.start"}]
        ordered_actions.extend(op for op in tail_actions if op.target == "schedule.create")
        ordered_actions.extend(op for op in tail_actions if op.target == "session.start")
        return list(dedup_fields.values()) + ordered_actions

    def read_snapshot(self, runtime: Any, *, scope: ControlScope = "session") -> dict[str, Any]:
        session = _live_session(runtime)
        if scope == "persistent":
            ls = session.media.base_layout_state()
            scene = session.media.base_scene()
            oc_var = session.oc_avatar.get_variant()
            opts = session.base_options().model_dump()
            music_cfg = session.media.base_config()
            online_cfg = session.online_songs.base_config()
            rules = session.interactive_rules.base_rules().model_dump()
            fine = session.base_fine_settings()
            plan = session.rundown.base_plan().model_dump()
            plugins_cfg = session.plugin_registry.base_config().model_dump()
            gifts_cfg = session.gift_catalog.base_catalog().model_dump()
            preset_id = None
            live_section = {k: opts[k] for k in _LIVE_RUNTIME_OPTION_FIELDS}
        else:
            ls = session.media.layout_state()
            scene = session.media.scene()
            oc_var = session.oc_variant()
            opts = session.options().model_dump()
            live_ov = session.overrides.effective_dict().get("live") or {}
            live_section = {
                k: live_ov[k] if (isinstance(live_ov, dict) and k in live_ov) else opts[k]
                for k in _LIVE_RUNTIME_OPTION_FIELDS
            }
            opts = opts | live_section
            music_cfg = session.media.config()
            online_cfg = session.online_songs.config()
            rules = session.interactive_rules.get_rules().model_dump()
            fine = session.fine_settings()
            plan = session.rundown.plan().model_dump()
            plugins_cfg = session.plugin_registry.config().model_dump()
            gifts_cfg = session.gift_catalog.catalog().model_dump()
            preset_id = (session.overrides.active() or {}).get("preset_id")

        return {
            "preset": preset_id,
            "live": live_section,
            "scene": {
                "obs_layout": ls["active_layout"],
                "layout_locked": ls["layout_locked"],
                "oc_variant": oc_var,
                "background": scene["background"],
                "title": scene["title"],
                "width": scene["width"],
                "height": scene["height"],
            },
            "options": opts,
            "plugins": plugins_cfg,
            "available_plugins": [
                {
                    "id": item["manifest"]["id"],
                    "name": item["manifest"]["name"],
                    "category": item["manifest"]["category"],
                    "exclusive_slots": item["manifest"]["exclusive_slots"],
                }
                for item in session.plugin_registry.list_plugins()
            ],
            "gifts": gifts_cfg,
            "music": {
                **music_cfg,
                "enabled": online_cfg["enabled"],
                "online": online_cfg,
            },
            "interactive_rules": rules,
            "fine_settings": fine,
            "rundown": {
                "preset": (session.overrides.effective_dict().get("rundown") or {}).get("preset")
                if scope != "persistent"
                else None,
                "plan": plan,
            },
            "state": session.state,
            "active_overrides": session.overrides.flat_overrides(),
        }

    def read_value(self, runtime: Any, target: str, *, scope: ControlScope = "session") -> Any:
        if target not in _SPEC_BY_TARGET:
            raise ValueError(f"未知直播控制项: {target}")
        session = _live_session(runtime)
        if target == "session.start":
            return session.state == "live"
        if target == "session.wind_down":
            return session.state == "winding_down"
        if target == "plugins.switch_active":
            return session.plugin_registry.config().active_slot_plugins.get("stage_activity")
        if target == "schedule.create":
            return None
        if target == "overrides.clear":
            return bool(session.overrides.active())
        if target in {"rundown.extend_minutes", "rundown.skip_segment", "rundown.jump_segment"}:
            return (session.rundown.state().get("current_segment") or {}).get("id")
        return _get_nested(self.read_snapshot(runtime, scope=scope), target)

    async def _apply_persistent_op(self, session: Any, target: str, val: Any) -> Any:
        if target == "scene.obs_layout":
            return session.media.set_layout(layout=val)
        if target == "scene.layout_locked":
            return session.media.set_layout(locked=val)
        if target == "scene.oc_variant":
            res = session.set_oc_variant(val, persistent=True)
            await session.send_overlay({"type": "scene"})
            return res
        if target.startswith("scene."):
            field = target.split(".", 1)[1]
            current = session.media.base_scene()
            saved = session.media.save_scene(current | {field: val})
            await session.send_overlay({"type": "scene", "scene": session.media.scene()})
            return saved
        if target.startswith("options."):
            field = target.split(".", 1)[1]
            updated = LiveOptions.model_validate(session.base_options().model_dump() | {field: val})
            return session.set_options(updated).model_dump()
        if target.startswith("live."):
            field = target.split(".", 1)[1]
            updated = LiveOptions.model_validate(session.base_options().model_dump() | {field: val})
            saved_opts = session.set_options(updated).model_dump()
            if field == "game_planner_enabled" and hasattr(session, "game_livestream"):
                session.game_livestream.set_planner_enabled(bool(val))
            return saved_opts
        if target == "music.enabled":
            cfg = session.online_songs.base_config()
            return await session.online_songs.configure(cfg | {"enabled": val})
        if target.startswith("music.online."):
            field = target.split(".", 2)[2]
            cfg = session.online_songs.base_config()
            return await session.online_songs.configure(cfg | {field: val})
        if target.startswith("music."):
            field = target.split(".", 1)[1]
            model = MusicSettings.model_validate(session.media.base_config() | {field: val})
            return session.media.save_music_settings(model, session.runtime.character)
        if target.startswith("interactive_rules."):
            _, group, field = target.split(".", 2)
            rules = session.interactive_rules.base_rules().model_dump()
            rules[group][field] = val
            return session.interactive_rules.save_rules(rules)
        if target.startswith("fine_settings."):
            _, group, field = target.split(".", 2)
            return session.save_fine_settings({group: {field: val}})
        if target == "rundown.preset":
            return session.rundown.save_plan({"preset_id": val}).model_dump()
        if target.startswith("rundown.plan."):
            field = target.split(".", 2)[2]
            plan = session.rundown.base_plan().model_dump()
            plan[field] = val
            return session.rundown.save_plan(plan).model_dump()
        if target.startswith("plugins."):
            field = target.split(".", 1)[1]
            cfg, _ = _updated_plugin_config_patch(
                session.plugin_registry.base_config().model_dump(), field, val
            )
            return session.plugin_registry.save_config(cfg, host=session).model_dump()
        if target.startswith("gifts."):
            field = target.split(".", 1)[1]
            cfg = session.gift_catalog.base_catalog().model_dump()
            cfg[field] = val
            return session.gift_catalog.save_catalog(cfg).model_dump()
        raise ValueError(f"持久模式不支持操作: {target}")

    async def apply_op(
        self,
        runtime: Any,
        op: ControlOp,
        *,
        scope: ControlScope = "session",
        schedule_ref: dict[str, Any] | None = None,
    ) -> Any:
        spec = _SPEC_BY_TARGET.get(op.target)
        if spec is None:
            raise ValueError(f"未知直播控制项: {op.target}")
        if spec.read_only:
            raise ValueError(f"{op.target} 为只读字段")
        if scope not in spec.allowed_scopes:
            raise ValueError(f"{op.target} 不支持作用域 {scope}")

        session = _live_session(runtime)
        val = _validate_target_value(op.target, op.value)

        if scope == "persistent":
            return await self._apply_persistent_op(session, op.target, val)

        if scope == "schedule":
            if op.target == "schedule.create":
                payload = self.bind_schedule(op, schedule_ref).value
                rule = self._schedule_rule(payload, session.overrides.pop_staged_schedule_patch())
                created = await session.live_schedules.create(rule)
                if isinstance(created, dict):
                    return {
                        key: created[key]
                        for key in (
                            "id",
                            "kind",
                            "label",
                            "status",
                            "start_local_display",
                            "end_local_display",
                            "start_time",
                            "end_time",
                            "duration_minutes",
                            "next_start_local_display",
                            "weekday_labels",
                            "session_override",
                        )
                        if key in created
                    }
                return created

            patch = (
                session.overrides.preset_patch(str(val))
                if (op.target == "preset" and val != "custom")
                else {op.target: val}
            )
            if schedule_ref and schedule_ref.get("schedule_id"):
                return session.live_schedules.update_session_override(str(schedule_ref["schedule_id"]), patch)
            return session.overrides.stage_schedule_patch(patch)

        # scope == "session"
        if op.target == "session.start":
            res = await session.control("start")
            state = res.get("state", "live") if isinstance(res, dict) else "live"
            return {"started": True, "state": str(state or "live")}
        if op.target == "session.wind_down":
            reason = val if isinstance(val, str) and val.strip() else str((op.params or {}).get("reason") or "对话指令触发收尾下播")
            return await session.request_wind_down(reason=reason, source="chat")
        if op.target == "plugins.switch_active":
            force = bool((op.params or {}).get("force", False))
            return await session.plugin_registry.activate_plugin(session, str(val), force=force)
        if op.target == "overrides.clear":
            return await self.clear_overrides(runtime)
        if op.target == "rundown.extend_minutes":
            return session.rundown.extend_current_segment(int(val))
        if op.target == "rundown.skip_segment":
            res = await session.rundown.skip_current_segment()
            if res.get("scene_changed"):
                await session.send_overlay({"type": "scene", "scene": session.media.scene()})
            return res
        if op.target == "rundown.jump_segment":
            res = await session.rundown.jump_to_segment(str(val))
            if res.get("scene_changed"):
                await session.send_overlay({"type": "scene", "scene": session.media.scene()})
            return res

        if op.target == "preset":
            if val == "custom" or not val:
                return session.overrides.summary()
            res = session.overrides.apply_session_patch(
                session.overrides.preset_patch(str(val)), preset_id=str(val)
            )
        else:
            if op.target.startswith("fine_settings."):
                _, group, field = op.target.split(".", 2)
                session.validate_fine_settings_patch({group: {field: val}})
            elif op.target.startswith("rundown.plan."):
                field = op.target.split(".", 2)[2]
                session.rundown.plan().model_copy(update={field: val})
                session.rundown.plan().model_validate(session.rundown.plan().model_dump() | {field: val})
            elif op.target.startswith("plugins."):
                field = op.target.split(".", 1)[1]
                candidate, plugin_patch = _updated_plugin_config_patch(
                    session.plugin_registry.config().model_dump(), field, val
                )
                validation = session.plugin_registry.validate_configuration(candidate, host=session)
                if not validation.valid:
                    reasons = "；".join(item.reason for item in validation.conflicts)
                    raise ValueError(f"插件配置互斥校验失败: {reasons}")
                res = session.overrides.apply_session_patch(plugin_patch)
            elif op.target.startswith("gifts."):
                field = op.target.split(".", 1)[1]
                GiftCatalogConfig.model_validate(session.gift_catalog.catalog().model_dump() | {field: val})
                res = session.overrides.apply_session_patch({op.target: val})
            else:
                res = session.overrides.apply_session_patch({op.target: val})
                if op.target == "live.game_planner_enabled" and hasattr(session, "game_livestream"):
                    session.game_livestream.set_planner_enabled(bool(val))

        if op.target == "preset" or op.target.startswith("scene."):
            await session.send_overlay({"type": "scene"})
        if op.target in {"preset", "music.enabled"} or op.target.startswith("music.online."):
            session.online_songs.sync()
            if session.online_songs.config()["enabled"]:
                with contextlib.suppress(ValueError):
                    await session.online_songs.open()
            elif op.target == "music.enabled" and val is False:
                await session.online_songs.cancel_preparation()
                await session.online_songs.component.stop()
        return res

    async def clear_overrides(self, runtime: Any) -> dict[str, Any]:
        session = _live_session(runtime)
        summary = session.overrides.clear()
        if callable(_clear_persona_overrides):
            _clear_persona_overrides(session.store)
        if hasattr(session, "game_livestream"):
            session.game_livestream.set_planner_enabled(bool(session.options().game_planner_enabled))
        session.online_songs.sync()
        await session.send_overlay({"type": "scene"})
        return summary

    def active_overrides(self, runtime: Any) -> dict[str, Any]:
        session = _live_session(runtime)
        return session.overrides.summary()
