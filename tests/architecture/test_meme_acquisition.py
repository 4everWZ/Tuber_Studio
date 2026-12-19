"""Acquisition contracts shared by the owner UI, scheduled imports and passive sources."""

import ast
from pathlib import Path

from tuber_studio.core.plugins import PluginRegistry
from tuber_studio.persona.assets.harvester import (
    HarvesterConfigUpdate,
    MemeHarvesterConfigPatch,
    register_builtin_meme_source_plugins,
)


def test_acquisition_does_not_dispatch_or_authorize_by_builtin_id():
    registry = PluginRegistry("meme_source")
    metas = register_builtin_meme_source_plugins(registry)
    ids = {meta.id for meta in metas}
    root = Path(__file__).resolve().parents[2] / "src/tuber_studio/persona/assets"
    paths = [root / "harvester" / name for name in ("kernel.py", "dispatch.py", "queue.py")]
    paths.append(root / "meme_policy.py")
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert node.value not in ids, (path.name, node.lineno, node.value)
            if isinstance(node, ast.ImportFrom):
                assert ".sources." not in ("." * node.level + (node.module or "")), (path.name, node.lineno)
    assert MemeHarvesterConfigPatch.model_json_schema()["properties"] == HarvesterConfigUpdate.model_json_schema()["properties"]
