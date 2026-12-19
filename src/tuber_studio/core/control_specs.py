"""High-risk storage maintenance remains an owner-only workbench action."""

from .control_plane import ControlFieldSpec
from .history_storage import HistoryRequest

DATABASE_CLEANUP_SPEC = ControlFieldSpec(
    domain="system",
    target="system.database_cleanup",
    title="运行库清理与重置",
    description="仅号主在工作台预览并授权历史归档、恢复或清理。",
    value_schema=HistoryRequest.model_json_schema(),
    risk_tier="T2",
    allowed_scopes=["persistent"],
    kind="action",
    settings_href="#settings",
    read_only=False,
)
