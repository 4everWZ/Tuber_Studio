"""Built-in live plugin and entry adapter registration assembly boundary."""

from __future__ import annotations

from typing import Any

from .builtin_capabilities import (
    AmbientChatPlugin,
    ColdDirectorPlugin,
    OvertimePlugin,
    SongPartyPlugin,
)
from .builtin_games import build_game_plugins
from .builtin_program import LiveProgramPlugin
from .builtin_shows import DrawAndGuessPlugin, RoastRadioPlugin, TurtleSoupPlugin
from .entry_sources import build_builtin_entry_source_plugins
from .registry import LivePluginRegistry
from .situational_stage import SituationalStagePlugin


def register_builtin_live_plugins(
    registry: LivePluginRegistry,
    *,
    game_livestream: Any,
) -> None:
    """Register all built-in live plugins and entry source adapters on the given registry."""
    for plugin in (
        *build_game_plugins(game_livestream),
        DrawAndGuessPlugin(),
        TurtleSoupPlugin(),
        RoastRadioPlugin(),
        AmbientChatPlugin(),
        SituationalStagePlugin(),
        LiveProgramPlugin(),
        SongPartyPlugin(),
        OvertimePlugin(),
        ColdDirectorPlugin(),
        *build_builtin_entry_source_plugins(),
    ):
        registry.register(plugin)
