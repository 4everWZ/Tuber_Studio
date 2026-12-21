"""Built-in L1 image backend plugin registration and public exports."""

from __future__ import annotations

from typing import Any

from ....core.image_plugins import ImageBackendPlugin
from ....core.plugins import PluginRegistry
from .omni_gateway import (
    OmniGatewayImageBackend,
    default_legacy_capabilities,
    parse_capabilities_payload,
    parse_image_size,
)


def register_builtin_image_backends(
    registry: PluginRegistry[ImageBackendPlugin],
    *,
    settings: Any = None,
    prepare_resource=None,
) -> None:
    """Register built-in image generation backends into the `image_backend` registry."""
    registry.register(OmniGatewayImageBackend(settings=settings, prepare_resource=prepare_resource), replace=True)


__all__ = [
    "OmniGatewayImageBackend",
    "default_legacy_capabilities",
    "parse_capabilities_payload",
    "parse_image_size",
    "register_builtin_image_backends",
]
