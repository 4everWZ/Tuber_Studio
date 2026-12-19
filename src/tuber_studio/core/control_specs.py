"""High-risk storage maintenance remains an owner-only workbench action."""

from .backup_rotation import BackupRequest
from .control_plane import ControlFieldSpec
from .history_storage import HistoryRequest

DATABASE_CLEANUP_SPEC = ControlFieldSpec(
    domain="system",
    target="system.database_cleanup",
    title="运行库清理与重置",
    description="仅号主在工作台预览并授权历史归档、恢复、清理或草稿自动清理期限。",
    value_schema=HistoryRequest.model_json_schema(),
    risk_tier="T2",
    allowed_scopes=["persistent"],
    kind="action",
    model_binding="HistoryRequest",
    settings_href="#settings",
    read_only=False,
)

BACKUP_ROTATION_SPEC = ControlFieldSpec(
    domain="system",
    target="system.backup_rotation",
    title="部署备份保护和轮转",
    description="仅号主可在存储与维护中确认调整保留策略、保护回退点或执行轮转。",
    value_schema=BackupRequest.model_json_schema(),
    risk_tier="T2",
    allowed_scopes=["persistent"],
    kind="action",
    model_binding="BackupRequest",
    settings_href="#settings",
)
