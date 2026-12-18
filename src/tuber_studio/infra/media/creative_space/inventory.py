"""Map owned media roots onto physical files without following links or deleting on scan."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from ....core.validation import linked
from .models import AssetStatus

# The settings directory itself contains credentials and a database. Never enumerate it.
ROOTS = {
    "creative_space": "unclassified",
    "video_renders": "project",
    "memes": "gallery",
    "meme_inbox": "meme_inbox",
    "private-artifacts": "artwork",
    "private-call-previews": "assets",
    "live_oc_cache": "avatar",
    "live2d": "avatar",
    "audio": "speech",
    "music": "music",
    "online_music": "music",
    "singing/cache": "music",
    "singing/output": "temporary",
    "browsing": "browsing",
}


def safe_file(root: Path, path: Path) -> os.stat_result:
    """Only a regular single-owner file under a trusted root can be read or removed."""
    if not path.is_relative_to(root) or ".." in path.parts or linked(root):
        raise ValueError("创作文件超出了允许的目录")
    parent = root
    for part in path.relative_to(root).parts:
        parent = parent / part
        if linked(parent):
            raise ValueError("创作文件不能经过链接目录")
    info = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("创作文件必须为独占的普通文件")
    return info


def _walk(folder: Path | str, relative: str):
    try:
        entries = os.scandir(folder)
    except FileNotFoundError:
        return
    with entries:
        for entry in entries:
            try:
                if linked(entry):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    yield from _walk(entry.path, f"{relative}/{entry.name}")
                elif entry.is_file(follow_symlinks=False):
                    # Windows DirEntry.stat may return an empty file index.
                    info = os.stat(entry.path, follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode):
                        yield entry.path, f"{relative}/{entry.name}", info
            except FileNotFoundError:
                continue


@dataclass(frozen=True)
class File:
    path: Path
    relative: str
    category: str
    info: os.stat_result

    @property
    def stamp(self):
        return self.info.st_dev, self.info.st_ino, self.info.st_size, self.info.st_mtime_ns

    @property
    def identity(self):
        return self.stamp[:2] if self.info.st_ino else self.relative


def _physical(root: Path):
    for relative, category in ROOTS.items():
        folder = root / relative
        if linked(folder) or (folder.parent != root and linked(folder.parent)):
            continue
        for path, key, info in _walk(folder, relative):
            yield path, key, category, info


def usage(root: Path):
    seen = set()
    total = 0
    for _path, key, _category, info in _physical(root):
        identity = (info.st_dev, info.st_ino) if info.st_ino else key
        if identity not in seen:
            total += info.st_size
            seen.add(identity)
    return total


def _tracked(record, refs, file, now):
    missing = file is None
    changed = not missing and (
        file.info.st_nlink != 1
        or file.info.st_size != record["size"]
        or file.info.st_mtime_ns != record["mtime"]
    )
    state = "missing" if missing else "changed" if changed else "ready"
    protected = bool(record["protected"])
    can_delete = not protected and not refs and state == "ready"
    reclaimable = can_delete and (
        record["category"] == "temporary"
        or record["category"] == "recording"
        and record["expires"] is not None
        and record["expires"] <= now
    )
    return AssetStatus(
        id=record["id"],
        name=Path(record["path"]).name,
        category=record["category"],
        size_bytes=0 if missing else file.info.st_size,
        source=record["source"],
        protected=protected,
        references=refs,
        expires_at=record["expires"],
        state=state,
        reclaimable=reclaimable,
        can_delete=can_delete,
        can_protect=state == "ready",
    )


def _legacy(file, jobs, busy):
    category, name = file.category, file.path.name
    source, state = "既有素材", "managed"
    if category == "project":
        parts = file.relative.split("/")
        job_id = parts[1] if len(parts) >= 3 else ""
        if job_id in jobs:
            source = job_id
            state = "writing" if job_id in busy else "ready"
            if name.startswith("cover"):
                category = "cover"
            elif name.endswith((".mp4", ".webm", ".mov")) and len(parts) == 3:
                category = "video"
        else:
            state = "unclassified"
    elif category == "unclassified":
        state = "unclassified"
    if file.info.st_nlink != 1:
        state = "unclassified"
    return AssetStatus(
        id="legacy-" + uuid5(NAMESPACE_URL, file.relative).hex,
        name=name,
        category=category,
        size_bytes=file.info.st_size,
        source=source,
        protected=state != "ready",
        references=[],
        expires_at=None,
        state=state,
        reclaimable=False,
        can_delete=state == "ready",
        can_protect=False,
    )


def inventory(root, store, cache, *, now):
    """One entry per physical file. Preserve stale and missing database entries for inspection."""
    entries = {key: File(Path(path), key, category, info) for path, key, category, info in _physical(root)}
    seen = set()
    found = {}
    references = {}
    for row in store.all("SELECT asset_id,reference FROM creative_references ORDER BY reference"):
        references.setdefault(row["asset_id"], []).append(row["reference"])
    for record in store.all("SELECT * FROM creative_assets"):
        file = entries.pop(record["path"], None)
        status = _tracked(record, references.get(record["id"], []), file, now)
        if file:
            if file.identity in seen:
                status.size_bytes = 0
            seen.add(file.identity)
        found[status.id] = (status, file)
    jobs = set()
    if store.one("SELECT 1 FROM sqlite_master WHERE name='remotion_video_jobs'"):
        jobs = {row["id"] for row in store.all("SELECT id FROM remotion_video_jobs")}
    busy = cache.protected_video_jobs() if cache else set()
    for file in entries.values():
        if file.identity in seen:
            continue
        seen.add(file.identity)
        status = _legacy(file, jobs, busy)
        found[status.id] = (status, file)
    return found
