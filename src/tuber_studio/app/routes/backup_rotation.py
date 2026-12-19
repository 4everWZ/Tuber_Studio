"""Administrative controls. Files, paths and deployment secrets stay off the wire."""

from fastapi import Request

from ...core.backup_rotation import BackupPreview, BackupRequest, BackupStatus
from ...core.history_storage import HistoryConfirmation
from .control_sync import control_dependencies, session_binding


def register_backup_rotation(app, runtime, admin, errors):
    path = "/api/v1/system/backup-rotation"
    common = {"responses": errors, "tags": ["system"]}

    @app.get(path, dependencies=admin, **common)
    async def backup_rotation() -> BackupStatus:
        return await runtime.backup_rotation.status()

    @app.post(path + "/preview", dependencies=admin, **common)
    async def preview_backup_rotation(data: BackupRequest, request: Request) -> BackupPreview:
        return await runtime.backup_rotation.preview(data, session_binding(request))

    @app.post(path + "/apply", dependencies=control_dependencies(admin, runtime, "system", scope="persistent"), **common)
    async def apply_backup_rotation(data: HistoryConfirmation, request: Request) -> BackupStatus:
        return await runtime.backup_rotation.apply(data, session_binding(request))
