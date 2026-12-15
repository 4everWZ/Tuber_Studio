"""Built-in MemeSourcePlugin registry assembly entrypoint."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .....core.meme_plugins import MemeSourcePlugin
from .....core.plugins import PluginMeta, PluginRegistry
from .bilibili_comments import BilibiliCommentsSourcePlugin, passes_comment_coarse_filter
from .bilibili_creator import BilibiliCreatorSourcePlugin
from .github_tree import GitHubTreeSourcePlugin
from .local_pack import LocalPackSourcePlugin
from .remote_manifest import RemoteManifestSourcePlugin


def register_builtin_meme_source_plugins(
    registry: PluginRegistry[MemeSourcePlugin],
    *,
    browsing_provider: Callable[[], Any] | None = None,
    fetch_bytes: Any = None,
    replace: bool = True,
) -> list[PluginMeta]:
    """Assemble and register all built-in pull/push MemeSourcePlugin implementations."""
    plugins: tuple[MemeSourcePlugin, ...] = (
        LocalPackSourcePlugin(),
        GitHubTreeSourcePlugin(fetch_bytes=fetch_bytes),
        RemoteManifestSourcePlugin(fetch_bytes=fetch_bytes),
        BilibiliCreatorSourcePlugin(browsing_provider=browsing_provider),
        BilibiliCommentsSourcePlugin(),
    )
    return [registry.register(plugin, replace=replace) for plugin in plugins]


__all__ = [
    "BilibiliCommentsSourcePlugin",
    "BilibiliCreatorSourcePlugin",
    "GitHubTreeSourcePlugin",
    "LocalPackSourcePlugin",
    "RemoteManifestSourcePlugin",
    "passes_comment_coarse_filter",
    "register_builtin_meme_source_plugins",
]
