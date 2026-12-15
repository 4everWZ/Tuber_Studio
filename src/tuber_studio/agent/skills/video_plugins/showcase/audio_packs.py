"""FilesystemAudioPackPlugin loading curated BGM/SFX packs from `assets/bgm/<pack_id>/pack.json`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .....core.plugins import PluginHealth, PluginMeta
from .....core.validation import linked
from .....core.video_plugins import VideoAudioPackPlugin


class FilesystemAudioPackPlugin:
    """VideoAudioPackPlugin reading `assets/bgm/<pack_id>/pack.json` with symlink rejection."""

    meta = PluginMeta(
        id="filesystem_audio_pack",
        domain="video_audio_pack",
        name="本地 BGM/SFX 音轨包",
        version="1.0.0",
        description="读取 assets/bgm/<pack_id>/pack.json 提供的自定义 BGM 与音效包；缺失时自动回退至合成音轨。",
        capabilities=["bgm", "sfx"],
    )

    def __init__(self, *, assets_root: Path | str | None = None) -> None:
        self.assets_root = Path(assets_root) if assets_root is not None else None

    @staticmethod
    def _safe_pack_file(pack_dir: Path, rel_name: Any) -> Path | None:
        raw = str(rel_name or "").strip()
        if not raw or "/" in raw or "\\" in raw or ".." in raw:
            return None
        cand = pack_dir / raw
        if linked(cand) or not cand.is_file():
            return None
        try:
            resolved_dir = pack_dir.resolve()
            resolved_file = cand.resolve()
        except OSError:
            return None
        if not resolved_file.is_relative_to(resolved_dir):
            return None
        return resolved_file

    def _bgm_root(self, assets_root: Path | str | None = None) -> Path | None:
        base = Path(assets_root) if assets_root is not None else self.assets_root
        if base is None:
            return None
        bgm_root = base / "assets" / "bgm"
        if linked(base) or linked(base / "assets") or linked(bgm_root) or not bgm_root.is_dir():
            return None
        return bgm_root

    def resolve_pack(
        self, pack_id: str, *, assets_root: Path | str | None = None
    ) -> dict[str, Any] | None:
        """Resolve validated non-symlink BGM & SFX file paths for `pack_id`, or None to trigger fallback."""
        clean_id = str(pack_id or "").strip()
        if not clean_id or "/" in clean_id or "\\" in clean_id or ".." in clean_id:
            return None
        bgm_root = self._bgm_root(assets_root)
        if bgm_root is None:
            return None
        pack_dir = bgm_root / clean_id
        manifest_path = pack_dir / "pack.json"
        if linked(pack_dir) or linked(manifest_path) or not pack_dir.is_dir() or not manifest_path.is_file():
            return None
        try:
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return None
        if not isinstance(payload, dict):
            return None

        bgm_path = self._safe_pack_file(pack_dir, payload.get("bgm"))
        sfx_paths: dict[str, Path] = {}
        raw_sfx = payload.get("sfx")
        if isinstance(raw_sfx, dict):
            for sfx_name, rel_file in raw_sfx.items():
                key = str(sfx_name or "").strip()
                if key and (resolved := self._safe_pack_file(pack_dir, rel_file)) is not None:
                    sfx_paths[key] = resolved

        if bgm_path is None and not sfx_paths:
            return None
        return {
            "id": clean_id,
            "name": str(payload.get("name") or clean_id),
            "bgm_path": bgm_path,
            "sfx_paths": sfx_paths,
        }

    def list_tracks(self) -> list[dict[str, Any]]:
        bgm_root = self._bgm_root()
        if bgm_root is None:
            return []
        packs: list[dict[str, Any]] = []
        for child in sorted(bgm_root.iterdir(), key=lambda p: p.name):
            if child.is_dir() and not linked(child):
                if resolved := self.resolve_pack(child.name, assets_root=self.assets_root):
                    packs.append(resolved)
        return packs

    def resolve_track(self, track_id: str) -> dict[str, Any] | None:
        return self.resolve_pack(track_id)

    def health(self) -> PluginHealth:
        return PluginHealth(
            plugin_id=self.meta.id,
            domain="video_audio_pack",
            enabled=True,
            status="ready",
        )


assert isinstance(FilesystemAudioPackPlugin(), VideoAudioPackPlugin)
