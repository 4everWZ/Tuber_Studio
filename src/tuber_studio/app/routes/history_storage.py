"""Owner-only, single-use plans for the history maintenance service."""

import hashlib

from fastapi import Request

from ...core.history_storage import (
    HistoryConfirmation,
    HistoryPreview,
    HistoryRequest,
    HistoryResult,
    HistoryStatus,
)
from .control_sync import control_dependencies


def _session(request):
    # A preview must stay with the authenticated session that created it.
    credential = request.headers.get("authorization") or request.headers.get("cookie", "")
    return hashlib.sha256(credential.encode()).digest()


def register_history_storage(app, runtime, admin, errors):
    path = "/api/v1/system/history-storage"
    common = {"responses": errors, "tags": ["system"]}

    @app.get(path, dependencies=admin, **common)
    async def history_storage() -> HistoryStatus:
        return await runtime.history_storage.status()

    @app.post(path + "/preview", dependencies=admin, **common)
    async def preview_history_storage(data: HistoryRequest, request: Request) -> HistoryPreview:
        return await runtime.history_storage.preview(data, _session(request))

    @app.post(path + "/apply", dependencies=control_dependencies(admin, runtime, "system", scope="persistent"), **common)
    async def apply_history_storage(data: HistoryConfirmation, request: Request) -> HistoryResult:
        return await runtime.history_storage.apply(data, _session(request))
