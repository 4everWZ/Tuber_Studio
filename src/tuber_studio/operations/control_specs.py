"""L3 operations domain control specifications, schema bindings, and execution provider."""

from __future__ import annotations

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
from ..persona.assets.illustration_policy import IllustrationPolicy
from .channels.direct_messages.models import MessagePolicy
from .channels.dynamics.repository import DynamicsPolicy
from .kernel.closeouts import OperationCloseoutConfig
from .kernel.control import OperationsPolicy
from .kernel.models import BrowsingPolicy
from .kernel.overrides import is_operation_t2_key, validate_operation_override
from .kernel.schedules import OperationScheduleCreate, OperationScheduleUpdate

OPERATIONS_INTERNAL_ONLY_FIELDS: dict[str, str] = {
    "OperationsPolicy.emergency": "紧急停止安全联锁状态由急停与显式解除接口控制，不通过通用控制项改写",
    "BrowsingPolicy.comment_handoff_enabled": "评论转私信联动开关由 messages.allow_comment_handoff 派生投影，不单独修改",
    "BrowsingPolicy.max_model_calls": "单轮模型调用次数预算由执行引擎内部有界调度控制",
    "BrowsingPolicy.max_input_tokens": "单轮模型输入 Token 预算由执行引擎内部有界调度控制",
    "BrowsingPolicy.max_output_tokens": "单轮模型输出 Token 预算由执行引擎内部有界调度控制",
    "BrowsingPolicy.decision_max_tokens": "决策结构化输出 Token 上限由执行引擎内部控制",
    "BrowsingPolicy.deadline_seconds": "单轮执行硬超时由执行引擎内部保障控制",
    "BrowsingPolicy.read_retries": "平台读取重试次数由读取网关内部退避策略控制",
    "BrowsingPolicy.max_takeovers": "接管次数上限为内部防重入保护阈值",
    "BrowsingPolicy.top_level_limit": "单视频主评硬上限为平台防刷保护常量",
    "BrowsingPolicy.recent_sample_limit": "近期评论抽样窗口为内部上下文采样参数",
    "MessagePolicy.channel_max_tokens": "私信通道模型单次生成 Token 上限由内部生成预算控制",
    "DynamicsPolicy.memory_summary_max_tokens": "动态记忆整理输出 Token 上限由内部生成预算控制",
}

_ALL_CONFIG_SCOPES: list[ControlScope] = ["persistent", "session", "schedule"]
_PERSISTENT_AND_SESSION: list[ControlScope] = ["persistent", "session"]
_SESSION_ONLY: list[ControlScope] = ["session"]
_SCHEDULE_ONLY: list[ControlScope] = ["schedule"]
_SESSION_AND_SCHEDULE: list[ControlScope] = ["session", "schedule"]
_PERSISTENT_ONLY: list[ControlScope] = ["persistent"]

_DYNAMIC_ENABLE_TARGETS = frozenset(
    {
        "automation.enabled",
        "pipelines.discovery_enabled",
        "pipelines.inbox_enabled",
        "messages.enabled",
        "dynamics.enabled",
    }
)

_ACTION_TARGETS = frozenset(
    {
        "automation.start",
        "automation.stop",
        "schedules.create",
        "schedules.update",
        "schedules.cancel",
        "overrides.clear",
    }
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
        domain="operations",
        target=target,
        title=title,
        description=description or title,
        value_schema=_field_schema(model_cls, field_name),
        risk_tier=risk_tier,
        allowed_scopes=list(allowed_scopes or _ALL_CONFIG_SCOPES),
        kind="field",
        settings_href="#automation",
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
        domain="operations",
        target=target,
        title=title,
        description=description or title,
        value_schema=value_schema,
        risk_tier=risk_tier,
        allowed_scopes=list(allowed_scopes or _ALL_CONFIG_SCOPES),
        kind=kind,
        settings_href="#automation",
        read_only=False,
        model_binding=model_binding,
    )


_CLOSEOUT_MODE_RISKS: dict[str, dict[str, RiskTier]] = {
    "dynamic_mode": {"off": "T1", "review": "T1", "automatic": "T2"},
    "video_mode": {"off": "T1", "manual": "T1", "automatic_review": "T1", "automatic_publish": "T2"},
}


def _schedule_schema(model=OperationScheduleCreate) -> dict[str, Any]:
    """Expose typed rule fields with the same automatic publication risk gates."""
    schema = model.model_json_schema()
    if model is OperationScheduleUpdate:
        schema["properties"]["schedule_id"] = {"type": "string", "minLength": 1, "maxLength": 64}
        schema["required"] = ["schedule_id"]
    closeout = schema.pop("$defs")[OperationCloseoutConfig.__name__]
    for name, field in closeout["properties"].items():
        field["x-model-binding"] = f"{OperationCloseoutConfig.__name__}.{name}"
        if name in _CLOSEOUT_MODE_RISKS:
            field["x-risk-by-value"] = _CLOSEOUT_MODE_RISKS[name]
    schema["properties"]["closeout"] = closeout
    return schema


def _schedule_payload(value, params=None, schedule_ref=None):
    payload = dict(schedule_ref or {})
    if isinstance(value, dict):
        payload.update(value)
    payload.update(params or {})
    payload.pop("schedule_id", None)
    return payload


def _schedule_risk(payload: dict[str, Any]) -> RiskTier:
    closeout = payload.get("closeout")
    if isinstance(closeout, OperationCloseoutConfig):
        closeout = closeout.model_dump()
    if isinstance(closeout, dict):
        for key, risks in _CLOSEOUT_MODE_RISKS.items():
            if key in closeout and risks.get(str(closeout[key]), "T2") == "T2":
                return "T2"
    overrides = payload.get("session_override")
    if isinstance(overrides, dict) and any(is_operation_t2_key(key) for key in flatten_dotted_dict(overrides)):
        return "T2"
    return "T1"


def _schedule_create_rule(value, staged_override):
    payload = dict(value)
    explicit = validate_operation_override(payload.get("session_override"))
    staged = validate_operation_override(staged_override)
    combined = validate_operation_override(flatten_dotted_dict(staged) | flatten_dotted_dict(explicit))
    payload["session_override"] = combined
    return OperationScheduleCreate.model_validate(payload)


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

    # Lifecycle & Schedule Actions
    add_model(
        "browsing.public_owner_mentions_enabled", "发现分享时公开提及号主", BrowsingPolicy,
        "public_owner_mentions_enabled",
        description="允许在自主视频主评中选择原生 @ 绑定的主账号，仍按主评权限审核或发布，与私聊分享独立",
        risk_tier="T1", allowed_scopes=_PERSISTENT_ONLY,
    )
    add_model(
        "browsing.autonomous_window", "每日自主运营窗口", BrowsingPolicy, "autonomous_window",
        description="每日按时区开启自主运营，窗外仅收集消息、核对回执及处理绑定号主互动",
        risk_tier="T1", allowed_scopes=_PERSISTENT_ONLY,
    )
    specs.append(
        _custom_spec(
            "automation.start",
            "开启自主运营",
            {"type": ["boolean", "object", "null"]},
            description="完成前置核验并启动自主运营调度器",
            risk_tier="T1",
            allowed_scopes=_SESSION_ONLY,
            kind="action",
        )
    )
    specs.append(
        _custom_spec(
            "automation.stop",
            "停止自主运营",
            {"type": ["boolean", "object", "null"]},
            description="优雅收尾并停止当前自主运营，同时清理本次临时覆盖",
            risk_tier="T0",
            allowed_scopes=_SESSION_ONLY,
            kind="action",
        )
    )
    add_model(
        "automation.enabled",
        "自主运营总开关",
        OperationsPolicy,
        "enabled",
        description="开启或关闭自主运营总开关（开启为 T1 确认，关闭为 T0 立即生效）",
        risk_tier="T1",
        allowed_scopes=_PERSISTENT_AND_SESSION,
    )
    specs.append(
        _custom_spec(
            "schedules.create",
            "创建定时运营计划",
            _schedule_schema(),
            description="创建按时长、单次时间段或每日循环的自主运营排班（可附带当次临时覆盖）",
            risk_tier="T1",
            allowed_scopes=_SCHEDULE_ONLY,
            kind="action",
            model_binding=OperationScheduleCreate.__name__,
        )
    )
    specs.append(
        _custom_spec(
            "schedules.update",
            "修改定时运营计划",
            _schedule_schema(OperationScheduleUpdate),
            description="指定 schedule_id，合并后校验时区、起止、星期、结束动作、收尾与临时覆盖",
            risk_tier="T1",
            allowed_scopes=_SCHEDULE_ONLY,
            kind="action",
            model_binding=OperationScheduleUpdate.__name__,
        )
    )
    specs.append(
        _custom_spec(
            "schedules.cancel",
            "取消定时运营计划",
            {"type": ["string", "object", "null"]},
            description="取消指定或当前生效中的定时运营计划并还原基础配置",
            risk_tier="T0",
            allowed_scopes=_SESSION_AND_SCHEDULE,
            kind="action",
        )
    )
    specs.append(
        _custom_spec(
            "overrides.clear",
            "清除临时运营覆盖",
            {"type": "boolean"},
            description="清除当前运营会话/排班的临时覆盖设置，恢复基础配置",
            risk_tier="T0",
            allowed_scopes=_SESSION_ONLY,
            kind="action",
        )
    )

    # Pipelines
    add_model(
        "pipelines.discovery_enabled",
        "主动探索管道开关",
        BrowsingPolicy,
        "discovery_enabled",
        description="开启或关闭主动刷视频与发现管道（开启为 T1，关闭为 T0）",
        risk_tier="T1",
    )
    add_model(
        "pipelines.inbox_enabled",
        "消息响应管道开关",
        BrowsingPolicy,
        "inbox_enabled",
        description="开启或关闭评论通知、提及与私信响应管道（开启为 T1，关闭为 T0）",
        risk_tier="T1",
    )

    # Operations Quotas (0 = 不限 where supported)
    for field_name, title, desc in (
        ("max_per_hour", "全渠道每小时发送上限", "全账号每小时外发条数上限，0 表示不限"),
        ("max_per_day", "全渠道每日发送上限", "全账号滚动 24 小时外发条数上限，0 表示不限"),
        ("direct_quota_reserve", "直接互动配额预留", "为收件箱直接互动保留的额度，0 表示不预留"),
        ("recipient_cooldown_seconds", "同用户跨渠道冷却 (秒)", "同一用户跨渠道回复冷却时间，0 表示不限"),
        ("min_comment_interval_seconds", "评论最小发送间隔 (秒)", "两次公开评论间的最小间隔秒数，0 表示不限"),
        ("min_reaction_interval_seconds", "点赞收藏最小间隔 (秒)", "两次点赞/收藏间的最小间隔秒数，0 表示不限"),
        ("max_recoveries", "失败自动续跑上限", "单任务允许自动续跑的最大次数"),
    ):
        add_model(f"quotas.{field_name}", title, OperationsPolicy, field_name, description=desc)

    # Channels
    specs.append(
        _custom_spec(
            "channels.comment_transport",
            "评论发布通道",
            {"type": "string", "enum": ["auto", "http_api", "browser_ui"]},
            description="选择公开评论发布通道（auto 自动 / http_api 接口 / browser_ui 浏览器）",
        )
    )

    # Browsing T0 settings & filters
    browsing_t0_defs: tuple[tuple[str, str, str], ...] = (
        ("sources", "内容发现来源", "发现视频的来源通道列表"),
        ("keywords", "探索搜索关键词", "按关键词搜索视频时的关键词列表"),
        ("watch_videos", "指定观看视频列表", "指定关注的 BV/URL 列表"),
        ("autonomous_topics", "自主选题探索", "是否允许根据角色兴趣自主延伸搜索话题"),
        ("top_level_enabled", "视频主评功能开关", "是否允许拟定视频主评草稿"),
        ("reply_enabled", "楼内回复功能开关", "是否允许拟定评论区楼内回复草稿"),
        ("comment_like_enabled", "评论点赞功能开关", "是否允许对他人评论点赞"),
        ("comment_dislike_enabled", "评论点踩功能开关", "是否允许对存在明确错误或误导的评论点踩（需渠道核实操作与回执）"),
        ("video_like_enabled", "视频点赞功能开关", "是否允许为视频点赞"),
        ("dynamic_like_enabled", "动态点赞功能开关", "是否允许为动态点赞"),
        ("video_fav_enabled", "视频收藏功能开关", "是否允许收藏视频"),
        ("video_coin_enabled", "视频投币功能开关", "是否允许给视频投币"),
        ("daily_coin_limit", "每日视频投币上限", "每日视频投币个数上限，0 表示不限"),
        ("follow_draft_enabled", "关注草稿建议开关", "是否允许模型提议新增关注草稿（需号主逐条审批，绝不自动关注）"),
        ("like_feed_enabled", "收到的赞汇总开关", "是否在消息中心聚合收到的赞通知"),
        ("system_notice_enabled", "系统通知读取开关", "是否只读同步官方系统通知列表（不标已读）"),
        ("follower_feed_enabled", "新增粉丝关注读取开关", "是否监控并聚合近期新增粉丝列表"),
        ("follow_feed_enabled", "关注UP主更新流开关", "是否聚合已关注UP主的最新投稿与动态"),
        ("work_milestone_enabled", "自己作品里程碑播报开关", "是否基于统计快照检测近期投稿里程碑并触发脉冲播报"),
        ("max_replies_per_video", "单视频最大回复数", "单个视频允许回复的最大次数，0 表示不限"),
        ("daily_watch_limit", "每日观看视频上限", "每日自动观看视频数量上限，0 表示不限"),
        ("business_timezone", "运营业务时区", "统计每日额度与排班窗口的 IANA 时区"),
        ("auto_downgrade_on_error", "风控异常自动降级审核", "触发风控或不可见风险时自动降级为人工审核"),
        ("mentions_enabled", "艾特提及监控开关", "是否监控并接收 @ 提及通知"),
        ("mention_reply_enabled", "公开提及回应开关", "是否允许回应 @ 提及内容"),
        ("replies_enabled", "评论回复通知监控开关", "是否监控并接收评论区回复通知"),
        ("frame_sampling", "视频抽帧策略", "视频观看抽帧策略（baseline / adaptive）"),
        ("workers", "并发探索任务数", "主动探索轮次的并行任务并发数"),
        ("candidate_limit", "单轮候选视频数上限", "单轮发现筛选的视频候选最大数量"),
        ("max_search_terms", "单轮最大搜索词数", "单轮搜索使用的关键词数量上限"),
        ("max_pages", "单轮翻页上限", "单次发现翻页的最大页数"),
        ("max_reads", "单轮读取次数上限", "单轮允许的平台读取预算（0 表示不限）"),
        ("interval_seconds", "探索巡检间隔 (秒)", "主动探索轮次之间的等待间隔秒数"),
        ("notification_interval_seconds", "收件箱轮询间隔 (秒)", "消息通知与评论回复轮询间隔秒数"),
        ("max_per_hour", "评论每小时上限", "公开评论通道每小时最大发送条数，0 表示不限"),
        ("max_per_day", "评论每日上限", "公开评论通道滚动 24 小时最大发送条数，0 表示不限"),
        ("recipient_cooldown_seconds", "评论同用户冷却 (秒)", "公开评论针对同一用户的冷却时间，0 表示不限"),
        ("exclude_words", "屏蔽排除词列表", "命中后跳过视频的排除关键词列表"),
        ("allowed_author_uids", "允许的 UP 主 UID 白名单", "仅查看指定 UP 主 UID 列表"),
        ("excluded_author_uids", "屏蔽的 UP 主 UID 黑名单", "跳过指定 UP 主 UID 列表"),
        ("allowed_categories", "允许的视频分区列表", "仅保留指定视频分区"),
        ("min_duration_seconds", "视频最短时长 (秒)", "过滤视频的最短时长限制"),
        ("max_duration_seconds", "视频最长时长 (秒)", "过滤视频的最长时长限制"),
        ("published_after", "最早发布时间戳", "仅发现该时间戳之后发布的视频（0 表示不限）"),
        ("published_before", "最晚发布时间戳", "仅发现该时间戳之前发布的视频（0 表示不限）"),
        ("languages", "目标语言列表", "优先筛选的视频语言列表"),
        ("report_enabled", "轮次摘要报告开关", "是否生成本轮浏览摘要记录"),
        ("audience_self_forget_enabled", "观众自助遗忘记忆开关", "允许观众通过明确指令清除或恢复对其的个性化记忆"),
    )
    for field_name, title, desc in browsing_t0_defs:
        add_model(f"browsing.{field_name}", title, BrowsingPolicy, field_name, description=desc)

    add_model(
        "browsing.trusted_uids",
        "亲友与熟人 UID 白名单",
        BrowsingPolicy,
        "trusted_uids",
        description="手动指定的亲友/熟人 B 站 UID 列表（持久生效）",
        risk_tier="T0",
        allowed_scopes=_PERSISTENT_ONLY,
    )
    add_model(
        "browsing.social_graph_sync_enabled",
        "自动同步社交关系图谱",
        BrowsingPolicy,
        "social_graph_sync_enabled",
        description="是否定期只读同步关注、特别关注与互关关系缓存（持久生效）",
        risk_tier="T0",
        allowed_scopes=_PERSISTENT_ONLY,
    )
    add_model(
        "browsing.activity_routing",
        "消息事件与关系分层二维路由策略",
        BrowsingPolicy,
        "activity_routing",
        description="按事件类型×关系层级配置 archive_only / pulse_only / interact 路由规则（持久生效）",
        risk_tier="T0",
        allowed_scopes=_PERSISTENT_ONLY,
    )

    # Browsing T2 auto-publish switches (strictly persistent + #automation only)
    for field_name, title in (
        ("top_level_auto_publish", "视频主评自动发布"),
        ("reply_auto_publish", "楼内回复自动发布"),
        ("owner_mention_auto_publish", "号主用主账号在评论中 @ 我时允许自动回复"),
        ("comment_like_auto_publish", "评论点赞自动执行"),
        ("comment_dislike_auto_publish", "评论点踩自动执行"),
        ("video_like_auto_publish", "视频点赞自动执行"),
        ("video_fav_auto_publish", "视频收藏自动执行"),
        ("video_coin_auto_publish", "视频投币自动执行"),
        ("dynamic_like_auto_publish", "动态点赞自动执行"),
    ):
        add_model(
            f"browsing.{field_name}",
            title,
            BrowsingPolicy,
            field_name,
            description=f"{title}属于高风险自动外发权限，仅可在自动化设置页修改",
            risk_tier="T2",
            allowed_scopes=_PERSISTENT_ONLY,
        )

    # Direct Messages
    add_model(
        "messages.enabled",
        "私信通道总开关",
        MessagePolicy,
        "enabled",
        description="开启或关闭私信通道（开启为 T1，关闭为 T0）",
        risk_tier="T1",
    )
    add_model("messages.auto_poll", "自动轮询新私信", MessagePolicy, "auto_poll")
    add_model(
        "messages.auto_send",
        "私信自动发送",
        MessagePolicy,
        "auto_send",
        description="私信自动发送属于高风险自动外发权限，仅可在自动化设置页修改",
        risk_tier="T2",
        allowed_scopes=_PERSISTENT_ONLY,
    )
    add_model("messages.allow_comment_handoff", "允许评论转私信", MessagePolicy, "allow_comment_handoff")
    add_model("messages.poll_interval_seconds", "私信轮询间隔 (秒)", MessagePolicy, "poll_interval_seconds")
    add_model("messages.max_per_hour", "私信每小时发送上限", MessagePolicy, "max_per_hour")
    add_model("messages.max_per_day", "私信每日发送上限", MessagePolicy, "max_per_day")
    add_model("messages.recipient_cooldown_seconds", "私信同用户冷却 (秒)", MessagePolicy, "recipient_cooldown_seconds")

    # Dynamics
    add_model(
        "dynamics.enabled",
        "动态运营总开关",
        DynamicsPolicy,
        "enabled",
        description="开启或关闭自主动态运营（开启为 T1，关闭为 T0）",
        risk_tier="T1",
    )
    add_model(
        "dynamics.auto_publish",
        "动态自动发布",
        DynamicsPolicy,
        "auto_publish",
        description="动态自动发布属于高风险自动外发权限，仅可在自动化设置页修改",
        risk_tier="T2",
        allowed_scopes=_PERSISTENT_ONLY,
    )
    add_model(
        "dynamics.quiet_window_enabled",
        "动态夜间静默开关",
        DynamicsPolicy,
        "quiet_window_enabled",
        description="开启后 23:30–09:00（业务时区）顺延日常自动动态评估，收尾与手动草稿不受限",
    )
    add_model("dynamics.evaluate_interval_seconds", "动态评估间隔 (秒)", DynamicsPolicy, "evaluate_interval_seconds")
    add_model("dynamics.min_post_interval_seconds", "动态最小发布间隔 (秒)", DynamicsPolicy, "min_post_interval_seconds")
    add_model("dynamics.max_posts_per_day", "动态每日最大发布数", DynamicsPolicy, "max_posts_per_day")

    # Illustrations
    add_model("illustrations.use_memes", "自动配图使用共享表情包", IllustrationPolicy, "use_memes")
    add_model("illustrations.generate_images", "自动配图启用文生图", IllustrationPolicy, "generate_images")

    return specs, validators


_SPECS, _FIELD_VALIDATORS = _build_specs_and_validators()
_SPEC_BY_TARGET: dict[str, ControlFieldSpec] = {spec.target: spec for spec in _SPECS}


def schedule_override_fields() -> list[dict[str, Any]]:
    """Render editable scalar fields directly from the schedule control contract."""
    fields = []
    for spec in _SPECS:
        if (
            spec.kind != "field" or spec.read_only or "schedule" not in spec.allowed_scopes
            or spec.risk_tier == "T2" or spec.target.startswith("pipelines.")
        ):
            continue
        schema = spec.value_schema
        kind = {"boolean": "bool", "integer": "number"}.get(schema.get("type"))
        if not kind:
            continue
        field = dict(key=spec.target, label=spec.title, description=spec.description, kind=kind)
        if kind == "number":
            field.update(minimum=schema.get("minimum"), maximum=schema.get("maximum"))
        fields.append(field)
    return fields


def _operations_service(runtime: Any) -> Any:
    browsing = getattr(runtime, "browsing", None)
    if browsing is not None:
        return browsing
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
        raise ValueError(f"未知运营控制项: {target}")
    if target == "channels.comment_transport":
        if not isinstance(value, str) or value.strip().lower() not in {"auto", "http_api", "browser_ui"}:
            raise ValueError("channels.comment_transport 仅支持 auto、http_api 或 browser_ui")
        return value.strip().lower()
    if target in _FIELD_VALIDATORS:
        try:
            validated = _FIELD_VALIDATORS[target].validate_python(value)
        except ValidationError as exc:
            raise ValueError(f"{target} 参数校验失败: {exc}") from exc
        if hasattr(validated, "model_dump"):
            return validated.model_dump()
        return validated
    return value


def _wake_operations(service: Any) -> None:
    if hasattr(service, "sync_comment_transport"):
        service.sync_comment_transport()
    for attr in ("changed", "interactions_changed", "notification_schedule"):
        ev = getattr(service, attr, None)
        if ev is not None:
            ev.set()
    for sub in ("sends", "messages", "dynamics"):
        obj = getattr(service, sub, None)
        ev = getattr(obj, "changed", None)
        if ev is not None:
            ev.set()
    comments = getattr(service, "comments", None)
    if comments is not None and getattr(comments, "policy_changed", None) is not None:
        comments.policy_changed.set()


class OperationsControlProvider:
    """DomainControlProvider implementation for the L3 operations domain."""

    domain: ControlDomain = "operations"

    def specs(self) -> list[ControlFieldSpec]:
        return list(_SPECS)

    def internal_only_fields(self) -> dict[str, str]:
        return dict(OPERATIONS_INTERNAL_ONLY_FIELDS)

    def bind_schedule(self, op: ControlOp, schedule_ref: dict[str, Any] | None) -> ControlOp:
        """Resolve the exact effective schedule before both risk checks and the displayed preview."""
        if op.target == "schedules.update":
            value = dict(schedule_ref or {}) | (op.value if isinstance(op.value, dict) else {}) | op.params
            return op.model_copy(update={"value": value, "params": {}})
        if op.target != "schedules.create":
            return op
        return op.model_copy(update={"value": _schedule_payload(op.value, op.params, schedule_ref), "params": {}})

    def _checked_update(self, svc, value):
        patch = dict(value)
        sid = str(patch.pop("schedule_id", "")).strip()
        if not sid or not patch:
            raise ValueError("修改运营排班时需提供编号和调整内容")
        model = OperationScheduleUpdate.model_validate(patch)
        row, rule, *_ = svc.schedules.preview_update(sid, model)
        # A timing-only edit must not re-arm an existing automatic publication.
        for closeout in (rule.closeout, svc.schedules.closeouts.config(row)):
            if _schedule_risk({"closeout": closeout}) == "T2":
                raise ValueError("包含自动发布收尾的排班请在工作台修改")
        return sid, model

    def preview_value(self, runtime, target, value, params, *, scope):
        if target == "schedules.update":
            sid, model = self._checked_update(_operations_service(runtime), value)
            return {"schedule_id": sid, **model.model_dump(mode="json", exclude_unset=True)}
        return None

    def preview_schedule_batch(self, runtime, ops):
        creates = [op for op in ops if op.target == "schedules.create"]
        if not creates:
            return {}
        fields = {op.target: op.value for op in ops if _SPEC_BY_TARGET[op.target].kind == "field"}
        if fields and len(creates) != 1:
            raise ValueError("排班临时设置需要同时选择唯一的创建排班操作")
        svc = _operations_service(runtime)
        result = {}
        for op in creates:
            rule = _schedule_create_rule(op.value, fields)
            svc.schedules.preview_create(rule)
            result[op.op_id] = rule.model_dump(mode="json", exclude_none=True)
        return result

    def schedule_batch(self, runtime):
        return _operations_service(runtime).overrides.schedule_batch()

    def resolve_risk_tier(
        self,
        target: str,
        value: Any = None,
        params: dict[str, Any] | None = None,
    ) -> RiskTier:
        spec = _SPEC_BY_TARGET.get(target)
        if spec is None:
            raise ValueError(f"未知运营控制项: {target}")
        if is_operation_t2_key(target) or spec.risk_tier == "T2":
            return "T2"
        if target in {"schedules.create", "schedules.update"}:
            return _schedule_risk(_schedule_payload(value, params))
        if target in _DYNAMIC_ENABLE_TARGETS:
            if type(value) is bool:
                return "T1" if value else "T0"
            return spec.risk_tier
        return spec.risk_tier

    def expand_macros(self, ops: list[ControlOp]) -> list[ControlOp]:
        """Keep field ops ordered before lifecycle/schedule actions."""
        field_ops: list[ControlOp] = []
        actions: list[ControlOp] = []
        for op in ops:
            if op.domain == "operations" and op.target in _ACTION_TARGETS:
                actions.append(op)
            else:
                field_ops.append(op)

        ordered_actions = [op for op in actions if op.target in {"overrides.clear", "schedules.cancel"}]
        if any(op.target == "schedules.update" for op in actions) and len(ops) != 1:
            raise ValueError("单次仅能修改一条运营排班，请将临时配置合并到排班中")
        ordered_actions.extend(op for op in actions if op.target in {"schedules.create", "schedules.update"})
        ordered_actions.extend(op for op in actions if op.target in {"automation.start", "automation.stop"})
        return field_ops + ordered_actions

    def read_snapshot(self, runtime: Any, *, scope: ControlScope = "session") -> dict[str, Any]:
        svc = _operations_service(runtime)
        if scope == "persistent":
            ops_pol = svc.operations.base_policy()
            browsing_pol = svc.base_policy()
            msg_pol = svc.messages.base_policy()
            dyn_pol = svc.dynamics.base_policy()
            ill_pol = svc.base_illustration_policy()
            transport = svc.base_comment_transport()
        else:
            ops_pol = svc.operations.policy()
            browsing_pol = svc.policy()
            msg_pol = svc.messages.policy()
            dyn_pol = svc.dynamics.policy()
            ill_pol = svc.illustration_policy()
            transport = svc.comment_transport()

        return {
            "automation": {
                "enabled": bool(ops_pol.get("enabled", False)),
                "emergency": bool(ops_pol.get("emergency", False)),
            },
            "pipelines": {
                "discovery_enabled": bool(browsing_pol.get("discovery_enabled", False)),
                "inbox_enabled": bool(browsing_pol.get("inbox_enabled", False)),
            },
            "quotas": {
                key: ops_pol[key]
                for key in (
                    "max_per_hour",
                    "max_per_day",
                    "direct_quota_reserve",
                    "recipient_cooldown_seconds",
                    "min_comment_interval_seconds",
                    "min_reaction_interval_seconds",
                    "max_recoveries",
                )
                if key in ops_pol
            },
            "channels": {
                "comment_transport": transport,
            },
            "browsing": browsing_pol,
            "messages": msg_pol,
            "dynamics": dyn_pol,
            "illustrations": ill_pol,
            "active_overrides": svc.overrides.flat_overrides(),
            **({"schedule_revisions": svc.schedules.revisions()} if scope == "schedule" else {}),
        }

    def read_value(self, runtime: Any, target: str, *, scope: ControlScope = "session") -> Any:
        if target not in _SPEC_BY_TARGET:
            raise ValueError(f"未知运营控制项: {target}")
        svc = _operations_service(runtime)
        if target in {"automation.start", "automation.stop"}:
            return bool(svc.operations.policy().get("enabled", False))
        if target in {"schedules.create", "schedules.update"}:
            return None
        if target == "schedules.cancel":
            active = svc.schedules.active()
            return active.get("id") if active else None
        if target == "overrides.clear":
            return bool(svc.overrides.active())
        return _get_nested(self.read_snapshot(runtime, scope=scope), target)

    async def _apply_persistent_op(self, svc: Any, target: str, val: Any) -> Any:
        if target == "automation.enabled":
            return await svc.set_enabled(bool(val))
        if target == "pipelines.discovery_enabled":
            return await svc.configure({"discovery_enabled": bool(val)}, scope="persistent")
        if target == "pipelines.inbox_enabled":
            return await svc.configure({"inbox_enabled": bool(val)}, scope="persistent")
        if target.startswith("quotas."):
            field = target.split(".", 1)[1]
            res = svc.operations.configure(
                {field: val},
                account_id=svc.account,
                character=svc.runtime.character,
            )
            _wake_operations(svc)
            return res
        if target == "channels.comment_transport":
            return svc.set_comment_transport(str(val), scope="persistent")
        if target.startswith("browsing."):
            field = target.split(".", 1)[1]
            res = await svc.configure({field: val}, scope="persistent")
            if field in {"max_per_hour", "max_per_day"}:
                svc.operations.configure(
                    {field: val},
                    account_id=svc.account,
                    character=svc.runtime.character,
                )
                _wake_operations(svc)
            return res
        if target.startswith("messages."):
            field = target.split(".", 1)[1]
            return await svc.messages.configure(svc.messages.base_policy() | {field: val})
        if target.startswith("dynamics."):
            field = target.split(".", 1)[1]
            return await svc.dynamics.set_policy({field: val})
        if target.startswith("illustrations."):
            field = target.split(".", 1)[1]
            res = svc.set_illustration_policy({field: val}, scope="persistent")
            _wake_operations(svc)
            return res
        raise ValueError(f"持久模式不支持操作: {target}")

    async def _apply_schedule_op(
        self,
        svc: Any,
        op: ControlOp,
        val: Any,
        schedule_ref: dict[str, Any] | None,
    ) -> Any:
        if op.target == "schedules.cancel":
            sid = None
            if isinstance(val, str) and val.strip():
                sid = val.strip()
            elif isinstance(val, dict) and val.get("schedule_id"):
                sid = str(val["schedule_id"])
            elif isinstance(op.params, dict) and op.params.get("schedule_id"):
                sid = str(op.params["schedule_id"])
            elif schedule_ref and schedule_ref.get("schedule_id"):
                sid = str(schedule_ref["schedule_id"])
            else:
                active = svc.schedules.active()
                sid = active["id"] if active else None
            if not sid:
                raise ValueError("当前没有正在运行或可取消的定时运营计划")
            return await svc.schedules.update(sid, {"action": "cancel"})

        if op.target == "schedules.update":
            sid, changes = self._checked_update(svc, val)
            return await svc.schedules.update(sid, changes)
        if op.target == "schedules.create":
            rule = _schedule_create_rule(val, svc.overrides.pop_staged_schedule_patch())
            return await svc.schedules.create(rule)

        patch = {op.target: val}
        validate_operation_override(patch)
        if schedule_ref and schedule_ref.get("schedule_id"):
            return svc.schedules.update_session_override(str(schedule_ref["schedule_id"]), patch)
        return svc.overrides.stage_schedule_patch(patch)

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
            raise ValueError(f"未知运营控制项: {op.target}")
        if spec.read_only:
            raise ValueError(f"{op.target} 为只读字段")
        op = self.bind_schedule(op, schedule_ref)
        if self.resolve_risk_tier(op.target, op.value, op.params) == "T2":
            raise ValueError(f"「{spec.title}」含高风险自动外发设置，请在工作台手动操作")
        if scope not in spec.allowed_scopes:
            raise ValueError(f"{op.target} 不支持作用域 {scope}")

        svc = _operations_service(runtime)
        val = _validate_target_value(op.target, op.value)

        if scope == "persistent":
            return await self._apply_persistent_op(svc, op.target, val)

        if scope == "schedule":
            return await self._apply_schedule_op(svc, op, val, schedule_ref)

        # scope == "session"
        if op.target == "automation.start":
            res = await svc.set_enabled(True)
            state = res.get("state") if isinstance(res, dict) else None
            policy = res.get("policy") if isinstance(res, dict) and isinstance(res.get("policy"), dict) else {}
            return {
                "enabled": True,
                "state": str(state or "running"),
                "emergency": bool(policy.get("emergency", False)),
            }
        if op.target == "automation.stop":
            emergency = False
            if isinstance(val, dict):
                emergency = bool(val.get("emergency", False))
            elif isinstance(op.params, dict):
                emergency = bool(op.params.get("emergency", False))
            res = await svc.stop(emergency=emergency)
            state = res.get("state") if isinstance(res, dict) else None
            policy = res.get("policy") if isinstance(res, dict) and isinstance(res.get("policy"), dict) else {}
            return {
                "enabled": False,
                "state": str(state or ("emergency" if emergency else "off")),
                "emergency": bool(policy.get("emergency", emergency)),
            }
        if op.target == "automation.enabled":
            return await svc.set_enabled(bool(val))
        if op.target == "overrides.clear":
            return await self.clear_overrides(runtime)
        if op.target == "schedules.cancel":
            return await self._apply_schedule_op(svc, op, val, schedule_ref)

        patch = validate_operation_override({op.target: val})
        res = svc.overrides.apply_session_patch(patch)
        _wake_operations(svc)
        return res

    async def clear_overrides(self, runtime: Any) -> dict[str, Any]:
        svc = _operations_service(runtime)
        summary = svc.overrides.clear()
        _wake_operations(svc)
        return summary

    def active_overrides(self, runtime: Any) -> dict[str, Any]:
        svc = _operations_service(runtime)
        return svc.overrides.summary()
