"""Operator-owned scene, licensed music catalog and immutable request snapshots."""

import asyncio
import hashlib
import re
import time
from collections.abc import Callable
from copy import deepcopy
from typing import Any, Literal

from pydantic import Field

from ..core.control_plane import merge_effective_dict
from ..core.models import StrictModel
from ..infra.inference.providers import Audio
from .music.audio import MAX_UPLOAD as MAX_UPLOAD
from .music.audio import MEDIA_TYPES as MEDIA_TYPES
from .music.audio import inspect_audio as inspect_audio
from .music.audio import inspect_wav as inspect_wav

BLOB = re.compile(r"^[a-f0-9]{64}$")


class SceneItem(StrictModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,39}$")
    kind: Literal["avatar", "title", "now", "lyrics", "queue", "chat", "gifts", "decoration"]
    x: float = Field(ge=0, le=3840)
    y: float = Field(ge=0, le=2160)
    width: float = Field(ge=40, le=3840)
    height: float = Field(ge=30, le=2160)
    z: int = Field(default=1, ge=0, le=100)
    visible: bool = True
    locked: bool = False
    text: str = Field(default="", max_length=120)


class Scene(StrictModel):
    width: int = Field(default=1920, ge=640, le=3840)
    height: int = Field(default=1080, ge=360, le=2160)
    title: str = Field(default="直播间舞台", max_length=80)
    background: Literal["aqua_journal", "ocean", "transparent"] = "aqua_journal"
    items: list[SceneItem] = Field(min_length=1, max_length=32)


def approved_reaction_assets(settings, character):
    """Only deliberately marked, described role assets are available to autonomous playback."""
    if settings.data.get("commercial_mode"):
        return []
    candidates = []
    for item in settings.assets(character):
        path = str(item.get("path") or "")
        description = str(item.get("reaction_description") or "").strip()
        if item.get("live_reaction") is not True or not path.lower().endswith(".wav") or not description or not item.get("id"):
            continue
        try:
            if settings.asset_path(path).is_file():
                candidates.append({"asset_id": item["id"], "description": description[:240]})
        except (OSError, ValueError):
            continue
    return candidates[:32]


def reaction_asset_binding(settings, character, identity):
    """Bind a selected WAV to its exact bytes and declared meaning; never hash other candidates."""
    candidate = next((item for item in approved_reaction_assets(settings, character) if item["asset_id"] == identity), None)
    if candidate is None:
        return None
    for item in settings.assets(character):
        if item.get("id") == identity:
            try:
                path = settings.asset_path(item["path"])
                if path.stat().st_size > MAX_UPLOAD:
                    return None
                return candidate | {"sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            except (OSError, ValueError, KeyError):
                return None
    return None


class MusicSettings(StrictModel):
    default_mode: Literal["direct", "sing"] = "direct"
    volume: float = Field(default=0.8, ge=0, le=1)
    queue_limit: int = Field(default=20, ge=1, le=100)
    cooldown_seconds: int = Field(default=30, ge=0, le=3600)
    request_ttl_seconds: int = Field(default=3600, ge=60, le=7200)


class Lyric(StrictModel):
    time: float = Field(ge=0, le=600)
    text: str = Field(max_length=200)


class Song(StrictModel):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,60}$")
    title: str = Field(min_length=1, max_length=100)
    artist: str = Field(default="", max_length=100)
    audio: str = Field(pattern=r"^[a-f0-9]{64}$")
    vocal: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    accompaniment: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    license_note: str = Field(min_length=1, max_length=500)
    live_allowed: bool = False
    commercial_allowed: bool = False
    lyrics: list[Lyric] = Field(default_factory=list, max_length=1000)


ObsLayoutId = Literal["chat", "karaoke", "game"]
VALID_LAYOUTS: tuple[ObsLayoutId, ...] = ("chat", "karaoke", "game")


def default_scene():
    """Bilibili-safe 1920x1080 Aqua Journal chat stage layout."""
    entries = [
        ("title", "title", 40, 16, 1840, 60, ""),
        ("avatar", "avatar", 120, 108, 1040, 780, ""),
        ("now", "now", 1276, 92, 604, 180, ""),
        ("queue", "queue", 1276, 288, 604, 608, ""),
        ("lyrics", "lyrics", 160, 904, 1080, 88, ""),
        ("chat", "chat", 1276, 92, 604, 804, ""),
        ("gifts", "gifts", 40, 904, 420, 64, ""),
    ]
    return Scene(
        title="直播间舞台",
        background="aqua_journal",
        items=[
            SceneItem(id=i, kind=k, x=x, y=y, width=w, height=h, text=t) for i, k, x, y, w, h, t in entries
        ],
    ).model_dump()


def default_karaoke_scene():
    """Bilibili-safe 1920x1080 Aqua Journal karaoke layout highlighting song queue and lyrics."""
    entries = [
        ("title", "title", 40, 16, 1840, 60, "", True),
        ("avatar", "avatar", 100, 108, 1060, 780, "", True),
        ("now", "now", 1276, 92, 604, 240, "", True),
        ("queue", "queue", 1276, 348, 604, 548, "", True),
        ("lyrics", "lyrics", 120, 904, 1120, 88, "", True),
        ("chat", "chat", 1276, 92, 604, 804, "", False),
        ("gifts", "gifts", 40, 16, 320, 56, "", False),
    ]
    return Scene(
        title="浅海听歌会",
        background="aqua_journal",
        items=[
            SceneItem(id=i, kind=k, x=x, y=y, width=w, height=h, text=t, visible=v)
            for i, k, x, y, w, h, t, v in entries
        ],
    ).model_dump()


def default_game_scene():
    """Compact bottom-right PiP transparent layout leaving >=80% canvas clear for games/shows."""
    entries = [
        ("title", "title", 40, 16, 1200, 56, "", True),
        ("now", "now", 40, 16, 420, 56, "", False),
        ("avatar", "avatar", 1520, 632, 360, 360, "", True),
        ("lyrics", "lyrics", 240, 904, 1240, 88, "", True),
        ("chat", "chat", 1276, 92, 604, 520, "", False),
        ("gifts", "gifts", 40, 82, 360, 52, "", False),
        ("queue", "queue", 1276, 92, 604, 520, "", False),
    ]
    return Scene(
        title="游戏节目",
        background="transparent",
        items=[
            SceneItem(id=i, kind=k, x=x, y=y, width=w, height=h, text=t, visible=v)
            for i, k, x, y, w, h, t, v in entries
        ],
    ).model_dump()


def _normalize_layout(layout: str) -> ObsLayoutId:
    if layout not in VALID_LAYOUTS:
        raise ValueError("未知场景布局，仅支持 chat、karaoke 或 game")
    return layout  # type: ignore[return-value]


def _default_for_layout(layout: ObsLayoutId) -> dict:
    if layout == "game":
        return default_game_scene()
    if layout == "karaoke":
        return default_karaoke_scene()
    return default_scene()


def _validate_scene_dict(value) -> dict:
    scene = Scene.model_validate(value).model_dump()
    ids = [item["id"] for item in scene["items"]]
    if len(ids) != len(set(ids)):
        raise ValueError("场景组件ID不可重复")
    for item in scene["items"]:
        if item["x"] + item["width"] > scene["width"] or item["y"] + item["height"] > scene["height"]:
            raise ValueError("组件须位于画布范围内")
    return scene


class LiveMedia:
    def __init__(
        self,
        settings,
        store,
        *,
        singing_provider=None,
        override_provider: Callable[[], dict[str, Any]] | None = None,
    ):
        self.settings, self.store = settings, store
        self._override_provider = override_provider
        self._situation_decoration: dict | None = None
        self.directory = settings.runtime / "music"
        if self.directory.is_symlink():
            raise ValueError("音乐目录不能使用链接")
        self.directory.mkdir(exist_ok=True)
        from .music.singing import SingingService

        self.singing = SingingService(settings, self, singing_provider)

    def _overrides(self) -> dict[str, Any]:
        if self._override_provider is None:
            return {}
        data = self._override_provider()
        return data if isinstance(data, dict) else {}

    def blob(self, identity):
        if not isinstance(identity, str) or not BLOB.fullmatch(identity):
            raise ValueError("未知音乐素材ID")
        for directory in (self.directory, self.settings.runtime / "online_music"):
            if directory.is_symlink():
                raise ValueError("音乐目录不能使用链接")
            for suffix in MEDIA_TYPES:
                path = directory / (identity + suffix)
                if path.is_symlink():
                    raise ValueError("音乐文件不能使用链接")
                if path.is_file() and path.resolve().parent == directory.resolve():
                    return path
        raise ValueError("音乐素材不存在")

    def base_config(self):
        return MusicSettings.model_validate(self.store.get("music_settings", {})).model_dump()

    def config(self):
        base = self.base_config()
        music_ov = self._overrides().get("music")
        if not isinstance(music_ov, dict):
            return base
        music_fields = {k: v for k, v in music_ov.items() if k in MusicSettings.model_fields}
        if not music_fields:
            return base
        try:
            return MusicSettings.model_validate(merge_effective_dict(base, music_fields)).model_dump()
        except Exception:
            return base

    def save_music_settings(self, data, character):
        if data.default_mode == "sing" and not self.singing.describe(character)["available"]:
            raise ValueError("演唱模型尚未接入，当前点歌使用直接播放")
        self.store.set("music_settings", data.model_dump())
        return self.base_config()

    def base_layout_state(self) -> dict:
        raw = self.store.get("live_scene_layout", {})
        if not isinstance(raw, dict):
            raw = {}
        active = raw.get("active_layout")
        return {
            "active_layout": active if active in VALID_LAYOUTS else "chat",
            "layout_locked": bool(raw.get("layout_locked", False)),
        }

    def layout_state(self) -> dict:
        state = self.base_layout_state()
        scene_ov = self._overrides().get("scene")
        if isinstance(scene_ov, dict):
            obs_layout = scene_ov.get("obs_layout")
            if obs_layout in VALID_LAYOUTS:
                state["active_layout"] = obs_layout
            if "layout_locked" in scene_ov and isinstance(scene_ov["layout_locked"], bool):
                state["layout_locked"] = scene_ov["layout_locked"]
        return state

    def set_layout(self, layout: str | None = None, locked: bool | None = None) -> dict:
        state = self.base_layout_state()
        if layout is not None:
            state["active_layout"] = _normalize_layout(layout)
        if locked is not None:
            state["layout_locked"] = bool(locked)
        self.store.set("live_scene_layout", state)
        return self.layout_state()

    def _profiles(self) -> dict[str, dict]:
        raw = self.store.get("live_scene_profiles")
        raw_dict = raw if isinstance(raw, dict) else {}
        chat_scene = raw_dict.get("chat") or self.store.get("live_scene") or default_scene()
        karaoke_scene = raw_dict.get("karaoke") or default_karaoke_scene()
        game_scene = raw_dict.get("game") or default_game_scene()
        return {"chat": chat_scene, "karaoke": karaoke_scene, "game": game_scene}

    def scene_for(self, layout: str) -> dict:
        target = _normalize_layout(layout)
        return self._profiles()[target]

    def save_scene_for(self, layout: str, value) -> dict:
        target = _normalize_layout(layout)
        # Editor saves never make a temporary scene item permanent.
        if isinstance(value, dict) and self._situation_decoration:
            identity = self._situation_decoration["item_id"]
            if not any(item["id"] == identity for item in self.scene_for(target)["items"]):
                value = value | {"items": [item for item in value.get("items", []) if item["id"] != identity]}
        scene = _validate_scene_dict(value)
        profiles = self._profiles()
        profiles[target] = scene
        self.store.set("live_scene_profiles", profiles)
        if target == self.layout_state()["active_layout"]:
            self.store.set("live_scene", scene)
        return scene

    def scene_profiles(self) -> dict:
        ls = self.layout_state()
        return {
            "active_layout": ls["active_layout"],
            "layout_locked": ls["layout_locked"],
            "profiles": self._profiles(),
            "defaults": {
                "chat": default_scene(),
                "karaoke": default_karaoke_scene(),
                "game": default_game_scene(),
            },
        }

    def base_scene(self, layout: str | None = None):
        target = _normalize_layout(layout) if layout is not None else self.base_layout_state()["active_layout"]
        return deepcopy(self.scene_for(target))

    def scene(self, layout: str | None = None, *, include_temporary=True):
        target = _normalize_layout(layout) if layout is not None else self.layout_state()["active_layout"]
        base = deepcopy(self.scene_for(target))
        scene_ov = self._overrides().get("scene")
        if isinstance(scene_ov, dict):
            patch = {k: v for k, v in scene_ov.items() if k in {"background", "title", "width", "height"}}
            if patch:
                try:
                    base = Scene.model_validate(base | patch).model_dump()
                except ValueError:
                    pass
        decoration = self._situation_decoration
        if include_temporary and decoration and decoration["expires_at"] > time.time() and target == self.layout_state()["active_layout"]:
            item = self._decoration_item(base, decoration["item_id"], decoration["text"])
            if item is not None:
                base["items"].append(item)
        return base

    @staticmethod
    def _decoration_item(scene, identity, text):
        """Fit a small existing decoration component in real free space, never cover owned items."""
        if len(scene["items"]) >= 32 or any(item["id"] == identity for item in scene["items"]):
            return None
        width, height = min(320, scene["width"] // 3), 56
        pad = 16
        for y in (scene["height"] - height - pad, pad):
            for x in (scene["width"] - width - pad, pad):
                if any(item["visible"] and x < item["x"] + item["width"] and x + width > item["x"]
                       and y < item["y"] + item["height"] and y + height > item["y"] for item in scene["items"]):
                    continue
                return SceneItem(id=identity, kind="decoration", x=x, y=y, width=width,
                                 height=height, z=90, locked=True, text=text).model_dump()
        return None

    def situational_decoration(self):
        return deepcopy(self._situation_decoration)

    def set_situational_decoration(self, *, scope, opportunity, text, expires_at):
        identity = "session_situation_decoration"
        item = self._decoration_item(self.scene(include_temporary=False), identity, text)
        if item is None or expires_at <= time.time():
            raise ValueError("当前舞台无可用装饰位置或情境已过期")
        self._situation_decoration = {"item_id": identity, "scope": scope, "opportunity": opportunity,
                                      "text": text, "expires_at": expires_at}
        return item

    def clear_situational_decoration(self):
        changed = self._situation_decoration is not None
        self._situation_decoration = None
        return changed

    def save_scene(self, value, layout: str | None = None):
        target = _normalize_layout(layout) if layout is not None else self.layout_state()["active_layout"]
        return self.save_scene_for(target, value)

    def songs(self):
        return self.store.get("music_catalog", [])

    async def save_song(self, value):
        song = Song.model_validate(value).model_dump()
        for field in ("audio", "vocal", "accompaniment"):
            if song[field]:
                inspector = inspect_audio if field == "audio" else inspect_wav
                await asyncio.to_thread(inspector, self.blob(song[field]))
        times = [line["time"] for line in song["lyrics"]]
        if times != sorted(times) or len(times) != len(set(times)):
            raise ValueError("歌词时间须严格递增")
        songs = [entry for entry in self.songs() if entry["id"] != song["id"]]
        if len(songs) >= 200:
            raise ValueError("曲库上限200首")
        self.store.set("music_catalog", songs + [song])
        if getattr(self, "cache", None):
            self.cache.release_uploads(song)
        return song

    def request(self, event, character):
        config = self.config()
        requested = event.metadata.get("song_id")
        candidates = (
            [s for s in self.songs() if s["id"] == requested]
            if requested
            else [s for s in self.songs() if s["title"].casefold() == event.text.strip().casefold()]
        )
        if len(candidates) != 1:
            raise ValueError("请从曲库确认具体歌曲；没有匹配或存在同名候选")
        song = candidates[0]
        if not song["live_allowed"] or (
            self.settings.data.get("commercial_mode") and not song["commercial_allowed"]
        ):
            raise ValueError("歌曲尚未确认相应用途许可")
        mode = event.metadata.get("mode", config["default_mode"])
        if not isinstance(mode, str) or mode not in {"direct", "sing"}:
            raise ValueError("未知点歌模式")
        if mode == "sing":
            capability = self.singing.describe(character)
            if not capability["available"]:
                raise ValueError(capability["reason"])
        path = self.blob(song["audio"])
        info = inspect_audio(path, scan=False)
        snapshot = {
            "song": song,
            "mode": mode,
            "voice_id": character["voice_profile"],
            "duration": info["duration"],
            "requester": event.display_name,
            "ttl": config["request_ttl_seconds"],
        }
        if mode == "sing":
            snapshot["singing"] = self.singing.identity(character)
        return snapshot

    def prepare(self, snapshot):
        song = snapshot["song"]
        path = self.blob(song["audio"])
        if hashlib.sha256(path.read_bytes()).hexdigest() != song["audio"]:
            raise ValueError("歌曲音频内容已改变，请重新导入")
        info = inspect_audio(path)
        activity = inspect_wav(self.blob(song["vocal"]), envelope=True) if song.get("vocal") else None
        return Audio(path, info["duration"], song["title"]), activity
