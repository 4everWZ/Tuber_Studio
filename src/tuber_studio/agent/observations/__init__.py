"""Observation plugin registry public exports (decoupled from concrete plugin submodules)."""

from .registry import ObservationPluginRegistry, register_builtin_observation_plugins

__all__ = [
    "ObservationPluginRegistry",
    "register_builtin_observation_plugins",
]
