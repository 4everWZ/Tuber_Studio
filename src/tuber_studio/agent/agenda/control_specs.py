"""Studio edits a complete revision. Chat reads the same values, without granting authority."""

from ...core.control_plane import system_policy_specs
from .models import AgendaPolicy, AgendaWindow

AGENDA_CONTROL_SPECS = system_policy_specs(
    AgendaPolicy,
    "agenda",
    {
        "enabled": ("共用日程", "T1"),
        "paused": ("暂停日程", "T1"),
        "sleep_start": ("就寝时间", "T0"),
        "wake_time": ("起床时间", "T0"),
        "late_minutes": ("晚睡最多延长（分钟）", "T0"),
        "late_nights_per_week": ("每周最多晚睡（次）", "T0"),
        "modes": ("活动安排", "T1"),
        "windows": ("固定场次", "T1"),
    },
    settings_href="#automation",
)

WINDOW_CONTROL_SPECS = system_policy_specs(
    AgendaWindow,
    "agenda_window",
    {
        "id": ("场次编号", "T0"),
        "activity": ("活动", "T1"),
        "label": ("场次名称", "T0"),
        "enabled": ("启用场次", "T1"),
        "start_time": ("开始时间", "T0"),
        "end_time": ("结束时间", "T0"),
        "weekdays": ("重复星期", "T0"),
        "date": ("指定日期", "T0"),
    },
    settings_href="#automation",
)
