"""Read-only projections of persisted heartbeat settings."""

from ...core.control_plane import system_policy_specs
from .service import HeartbeatPolicy

HEARTBEAT_CONTROL_SPECS = system_policy_specs(HeartbeatPolicy, "heartbeat", {
    "enabled": ("常驻心跳", "T0"),
    "tick_interval_seconds": ("心跳间隔（秒）", "T0"),
    "pulse_cooldown_seconds": ("主动提醒冷却（秒）", "T0"),
    "event_cooldown_seconds": ("事件冷却（秒）", "T0"),
    "max_pulses_per_day": ("每日提醒上限", "T0"),
    "max_unreplied_pulses": ("未回复提醒上限", "T0"),
    "hot_topic_dedup_seconds": ("热点去重时长（秒）", "T0"),
    "quiet_hours_start": ("静默开始时间", "T0"),
    "quiet_hours_end": ("静默结束时间", "T0"),
    "curiosity_research_enabled": ("自主研究", "T0"),
    "curiosity_max_queries_per_tick": ("单次心跳研究查询上限", "T0"),
    "surface_to_chat": ("对话内显示提醒", "T0"),
    "liveness_stall_minutes": ("心跳停滞告警（分钟）", "T0"),
    "daily_digest_enabled": ("每日日报", "T0"),
    "daily_digest_time": ("日报时间", "T0"),
})
