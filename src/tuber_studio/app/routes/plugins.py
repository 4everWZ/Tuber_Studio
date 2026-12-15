"""L4 system plugin governance and channel profile routes (`/api/v1/system/plugins*`, `/api/v1/system/channels/profiles`)."""

from __future__ import annotations

from typing import Any

from fastapi import Depends, HTTPException, Query
from pydantic import Field

from ...agent.control.engine import _validate_against_schema
from ...agent.control.system_specs import (
    PluginConflictError,
    PluginNotFoundError,
    apply_runtime_plugin_update,
)
from ...core.channel_plugins import ChannelPluginRegistry, VisualChannelProfile
from ...core.models import StrictModel
from ...core.plugins import PluginDomain, PluginHealth, PluginHub, PluginMeta
from .system import ERROR_RESPONSES


class PluginListResponse(StrictModel):
    """Unified plugin metadata, health, and domain listing response."""

    plugins: list[PluginMeta]
    health: list[PluginHealth]
    domains: list[PluginDomain]


class PluginPatchRequest(StrictModel):
    """Partial update payload for enabling/disabling or configuring a plugin."""

    enabled: bool | None = None
    config: dict[str, Any] | None = None


class PluginUpdateResponse(StrictModel):
    """Updated plugin metadata, health snapshot, and saved configuration."""

    meta: PluginMeta
    health: PluginHealth
    config: dict[str, Any] = Field(default_factory=dict)


class ChannelProfilesResponse(StrictModel):
    """Declared visual channel capability profiles from the channel registry."""

    profiles: list[VisualChannelProfile]


def _require_hub(runtime: Any) -> PluginHub:
    hub = getattr(runtime, "plugins", None)
    if hub is None:
        raise HTTPException(503, "插件中心未初始化")
    return hub


def register_plugin_routes(app, runtime, auth) -> None:
    """Register `/api/v1/system/plugins*` and `/api/v1/system/channels/profiles`."""
    admin_dep = [Depends(auth.require_admin)]
    prefix = "/api/v1/system"

    @app.get(
        prefix + "/plugins",
        dependencies=admin_dep,
        response_model=PluginListResponse,
        responses=ERROR_RESPONSES,
        tags=["system"],
    )
    async def list_system_plugins(domain: str | None = Query(default=None)):
        hub = _require_hub(runtime)
        target_domain: Any = None
        if domain is not None:
            if hub.get_registry(domain) is None:  # type: ignore[arg-type]
                raise HTTPException(404, f"未知插件域: {domain}")
            target_domain = domain
        return PluginListResponse(
            plugins=hub.list_all_meta(target_domain),
            health=hub.list_all_health(target_domain),
            domains=hub.domains(),
        )

    @app.patch(
        prefix + "/plugins/{domain}/{plugin_id}",
        dependencies=admin_dep,
        response_model=PluginUpdateResponse,
        responses=ERROR_RESPONSES,
        tags=["system"],
    )
    async def update_system_plugin(domain: str, plugin_id: str, body: PluginPatchRequest):
        _require_hub(runtime)
        try:
            updated = apply_runtime_plugin_update(
                runtime,
                domain,
                plugin_id,
                enabled=body.enabled,
                config=body.config,
                validate_schema=_validate_against_schema,
            )
        except PluginNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except PluginConflictError as exc:
            detail: dict[str, Any] = {"code": "CONFLICT", "message": str(exc)}
            if exc.conflicts:
                detail["details"] = {"conflicts": exc.conflicts}
            raise HTTPException(409, detail) from None
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from None
        return PluginUpdateResponse(
            meta=updated["meta"],
            health=updated["health"],
            config=updated["config"],
        )

    @app.get(
        prefix + "/channels/profiles",
        dependencies=admin_dep,
        response_model=ChannelProfilesResponse,
        responses=ERROR_RESPONSES,
        tags=["system"],
    )
    async def list_channel_profiles():
        hub = _require_hub(runtime)
        registry = hub.get_registry("channel")
        if registry is None:
            return ChannelProfilesResponse(profiles=[])
        profiles: list[VisualChannelProfile] = []
        if isinstance(registry, ChannelPluginRegistry):
            for meta in registry.list_meta():
                plugin = registry.get(meta.id)
                if plugin is None:
                    continue
                ok, result, _ = registry.run_isolated(meta.id, plugin.visual_profile)
                if ok and result is not None:
                    profiles.append(VisualChannelProfile.model_validate(result))
        return ChannelProfilesResponse(profiles=profiles)
