"""Bind existing domain mutations to the runtime control lock and update stream."""

import hashlib

from fastapi import Depends, Request


def session_binding(request):
    # A preview must stay with the authenticated session that created it.
    credential = request.headers.get("authorization") or request.headers.get("cookie", "")
    return hashlib.sha256(credential.encode()).digest()


def control_dependencies(dependencies, runtime, *domains, scope=None):
    """Reuse the domain's input model and policy; signal only a successful mutation."""
    async def change(request: Request):
        controls = getattr(runtime, "control_service", None)
        if controls is None:
            # Isolated domain route fixtures need not assemble the control service.
            yield
            return
        async with controls.lock:
            resolved = scope or request.query_params.get("scope")
            if resolved is None and "application/json" in request.headers.get("content-type", "") and await request.body():
                payload = await request.json()
                if isinstance(payload, dict):
                    resolved = payload.get("scope")
            if resolved not in ("persistent", "session", "schedule"):
                resolved = "session" if any(
                    controls.registry.provider(domain).active_overrides(runtime).get("active")
                    for domain in domains
                ) else "persistent"
            yield
            controls.notify(domains, scope=resolved, action="updated")

    return [*dependencies, Depends(change)]
