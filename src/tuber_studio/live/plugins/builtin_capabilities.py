"""Built-in capability and music plugins (AmbientChat, SongParty, Overtime, ColdDirector)."""

from __future__ import annotations

import json
from typing import Any

from pydantic import Field

from ...core.live_plugins import (
    LIVE_SOURCE_PROOF_KEY,
    GiftResolution,
    LiveSessionHost,
    PluginActionSpec,
    PluginEventOutcome,
    PluginManifest,
)
from ...core.models import Animation, Emotion, Event, StrictModel, content_hash
from ...core.store import dump
from ...persona.memory.live_receipts import HANDOFF_PLATFORM, PRIVATE_LIVE_VOICE_PLATFORM
from ..media import approved_reaction_assets, reaction_asset_binding


class MediaReactionRequest(StrictModel):
    asset_id: str = Field(min_length=1, max_length=100)
    emotion: Emotion = "idle"
    animation_id: Animation = "idle"


def _event_field(event: Any, key: str, default: Any = "") -> Any:
    if isinstance(event, dict):
        return event.get(key, default)
    return getattr(event, key, default)


class AmbientChatPlugin:
    """Coexisting base capability enabling natural barrage chat replies."""

    manifest = PluginManifest(
        id="ambient_chat",
        name="弹幕陪伴闲聊",
        category="capability",
        description="直播间日常弹幕闲聊与氛围承接基础能力",
        exclusive_slots=["none"],
        can_rotate=False,
        graceful_boundary="immediate",
        default_enabled=True,
        default_layout="chat",
        actions=[PluginActionSpec(action="play_reaction", label="播放本角色授权的短音效反应",
                                  supports_silent=True, params_schema=MediaReactionRequest.model_json_schema(),
                                  description="仅依据当前真实直播事件和已授权音效语义可选。提交即入队，实际播放以媒体回执为准。")],
    )

    def status(self, host: LiveSessionHost) -> dict[str, Any]:
        return {"active": host.state in {"live", "paused", "winding_down"}}

    def is_active(self, host: LiveSessionHost) -> bool:
        return host.state in {"live", "paused", "winding_down"}

    def has_blocking_task(self, host: LiveSessionHost) -> bool:
        return False

    async def on_activate(self, host: LiveSessionHost) -> dict[str, Any]:
        return {"plugin_id": self.manifest.id, "active": True}

    async def on_deactivate(self, host: LiveSessionHost, *, graceful: bool = True) -> dict[str, Any]:
        return {"plugin_id": self.manifest.id, "active": False}

    async def on_event(
        self,
        host: LiveSessionHost,
        event: Any,
        gift_resolution: GiftResolution | None = None,
    ) -> PluginEventOutcome | None:
        return None

    async def on_tick(self, host: LiveSessionHost, *, now: float | None = None) -> dict[str, Any] | None:
        return None

    @staticmethod
    def _reaction_source(host):
        if host.state != "live" or not getattr(host, "current_id", None) or not host.session_id:
            return None
        job = host.store.job(host.current_id)
        char = host.runtime.character
        if (not job or job["session_id"] != host.session_id or job["character_id"] != char["id"]
                or job["character_version"] != char["version"]):
            return None
        source = host.store.event(job["event_id"])["payload"]
        if source["type"] not in {"chat", "gift", "activity"} or source["platform"] in {
            HANDOFF_PLATFORM, PRIVATE_LIVE_VOICE_PLATFORM, "live_reaction",
        }:
            return None
        return source

    def available_actions(self, host):
        return ["play_reaction"] if self._reaction_source(host) and approved_reaction_assets(host.settings, host.runtime.character) else []

    async def execute_action(self, host, action, params=None):
        if action != "play_reaction":
            raise ValueError(f"弹幕闲聊能力不支持动作: {action}")
        request = MediaReactionRequest.model_validate(params or {})
        source = self._reaction_source(host)
        char = host.runtime.character
        asset = reaction_asset_binding(host.settings, char, request.asset_id)
        if source is None or asset is None:
            raise ValueError("缺少本场真实互动来源或已授权角色音效")
        identity = content_hash([host.session_id, source["platform"], source["room_id"], source["event_id"]])
        source_ref = {k: source[k] for k in ("platform", "room_id", "event_id")}
        proof = content_hash([host.session_id, char["id"], char["version"], source_ref, asset])
        event = Event(type="sfx", platform="live_reaction", room_id=host.session_id,
                      event_id="reaction:" + identity, display_name="现场音效",
                      metadata={"asset_id": request.asset_id, "reaction_emotion": request.emotion,
                                "reaction_animation_id": request.animation_id,
                                "reaction_source": source_ref, LIVE_SOURCE_PROOF_KEY: {"plugin_id": self.manifest.id, "digest": proof}})
        result = await host.submit(event, internal=True)
        if result.get("status") == "duplicate":
            return {"changed": False, "summary": "原互动已提交过音效反应"}
        if result.get("status") != "queued" or not result.get("job_id"):
            raise ValueError("音效反应未入队")
        return {"changed": True, "status": "enqueued", "job_id": result["job_id"], "asset_id": request.asset_id,
                "summary": "本角色授权音效反应已排队，待实际播放回执"}

    def validate_source_proof(self, host, digest):
        # The exact source and selected media permission are recovered from the persisted reaction event.
        row = host.store.one("SELECT payload FROM events WHERE session_id=? AND json_extract(payload, '$.metadata._live_source_proof.digest')=?", (host.session_id, digest))
        if not row:
            return False
        meta = json.loads(row["payload"])["metadata"]
        source = meta.get("reaction_source") or {}
        origin = host.store.one("SELECT id FROM events WHERE event_key=? AND session_id=?",
                                (dump([source.get("platform"), source.get("room_id"), source.get("event_id")]), host.session_id))
        char = host.runtime.character
        asset = reaction_asset_binding(host.settings, char, meta.get("asset_id"))
        return bool(origin and asset and content_hash([host.session_id, char["id"], char["version"], source, asset]) == digest)

    def prompt_context(self, host, event=None):
        if not self._reaction_source(host):
            return None
        assets = approved_reaction_assets(host.settings, host.runtime.character)
        if not assets:
            return None
        return {"reaction_assets": assets, "hint": "自由选择是否使用短音效反应，依据当前真实事件与情绪；不按事件名称强制配音，不把排队当播完。"}


class SongPartyPlugin:
    """Music stage plugin managing song request readiness and song_end wind-down boundary."""

    manifest = PluginManifest(
        id="song_party",
        name="点歌听歌会",
        category="music",
        description="弹幕点歌、歌曲排队与歌词陪伴播放",
        exclusive_slots=["audio_stage"],
        can_rotate=False,
        graceful_boundary="song_end",
        default_enabled=True,
        default_layout="karaoke",
    )

    @staticmethod
    def _has_queued_song(host: LiveSessionHost) -> bool:
        for job_id in getattr(host, "queue", ()) or ():
            job = host.store.job(job_id)
            if job and job.get("media"):
                return True
        current_id = getattr(host, "current_id", None)
        if current_id:
            job = host.store.job(current_id)
            if job and job.get("media"):
                return True
        playback = getattr(host, "playback", None)
        return bool(isinstance(playback, dict) and playback.get("song"))

    def status(self, host: LiveSessionHost) -> dict[str, Any]:
        return host.online_songs.status()

    def is_active(self, host: LiveSessionHost) -> bool:
        return bool(host.online_songs.config().get("enabled") or self._has_queued_song(host))

    def has_blocking_task(self, host: LiveSessionHost) -> bool:
        return self._has_queued_song(host)

    async def on_activate(self, host: LiveSessionHost) -> dict[str, Any]:
        return {"plugin_id": self.manifest.id, "status": self.status(host)}

    async def on_deactivate(self, host: LiveSessionHost, *, graceful: bool = True) -> dict[str, Any]:
        if not graceful and hasattr(host, "clear_online_queue"):
            host.clear_online_queue()
        return {"plugin_id": self.manifest.id, "graceful": graceful}

    async def on_event(
        self,
        host: LiveSessionHost,
        event: Any,
        gift_resolution: GiftResolution | None = None,
    ) -> PluginEventOutcome | None:
        return None

    async def on_tick(self, host: LiveSessionHost, *, now: float | None = None) -> dict[str, Any] | None:
        return None

    async def execute_action(
        self,
        host: LiveSessionHost,
        action: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        raise ValueError(f"点歌插件不支持动作: {action}")

    def prompt_context(self, host: LiveSessionHost, event: Any = None) -> dict[str, Any] | None:
        playback = getattr(host, "playback", None)
        if not isinstance(playback, dict) or not playback.get("song"):
            return None
        song = playback["song"].get("song") if isinstance(playback["song"], dict) else None
        return {"now_playing": song.get("title") if isinstance(song, dict) else None}


class OvertimePlugin:
    """Coexisting capability plugin driving OvertimeTheater energy and shift extensions."""

    manifest = PluginManifest(
        id="overtime",
        name="加班能量条",
        category="capability",
        description="观众弹幕/礼物充能延长直播时长的透明加班小剧场",
        exclusive_slots=["none"],
        can_rotate=False,
        graceful_boundary="immediate",
        default_enabled=True,
        actions=[
            PluginActionSpec(action="start_window", label="开启加班能量条"),
            PluginActionSpec(action="stop_window", label="停止加班能量条"),
        ],
    )

    def status(self, host: LiveSessionHost) -> dict[str, Any]:
        return host.overtime_theater.status()

    def is_active(self, host: LiveSessionHost) -> bool:
        return bool(host.overtime_theater.active)

    def has_blocking_task(self, host: LiveSessionHost) -> bool:
        return False

    async def on_activate(self, host: LiveSessionHost) -> dict[str, Any]:
        if not host.overtime_theater.active:
            return host.overtime_theater.start_window()
        return host.overtime_theater.status()

    async def on_deactivate(self, host: LiveSessionHost, *, graceful: bool = True) -> dict[str, Any]:
        if host.overtime_theater.active:
            return host.overtime_theater.stop()
        return host.overtime_theater.status()

    async def on_event(
        self,
        host: LiveSessionHost,
        event: Any,
        gift_resolution: GiftResolution | None = None,
    ) -> PluginEventOutcome | None:
        if host.state == "winding_down" or not host.overtime_theater.active:
            return None
        if gift_resolution is not None and gift_resolution.executed and gift_resolution.effect_kind in {
            "overtime_extend",
            "overtime_energy",
        }:
            res = gift_resolution.effect_result
            if res.get("extended"):
                return PluginEventOutcome(
                    plugin_id=self.manifest.id,
                    kind="overtime_extended",
                    needs_llm_reply=True,
                    summary=f"礼物触发加班延长 {res.get('added_minutes', 0)} 分钟",
                    data=dict(res),
                    fallback_text=res.get("spoken_text"),
                    suppress_further_dispatch=False,
                )
            return None

        ev_type = _event_field(event, "type")
        display_name = str(_event_field(event, "display_name", "观众") or "观众")
        user_id = _event_field(event, "platform_user_id", None)
        text = str(_event_field(event, "text", "") or "")

        ot_res = None
        if ev_type == "gift":
            gname, coin, _ = host.interactive_rules.extract_gift_info(event)
            ot_res = host.overtime_theater.on_gift(
                user_id=user_id or display_name,
                display_name=display_name,
                gift_name=gname,
                coins=coin,
            )
        elif ev_type == "chat":
            ot_res = host.overtime_theater.on_chat(
                user_id=user_id or display_name,
                display_name=display_name,
                text=text,
            )
        if ot_res and ot_res.get("extended"):
            return PluginEventOutcome(
                plugin_id=self.manifest.id,
                kind="overtime_extended",
                needs_llm_reply=True,
                summary=f"加班能量条已满，延长 {ot_res.get('added_minutes', 0)} 分钟",
                data=dict(ot_res),
                fallback_text=ot_res.get("spoken_text"),
                suppress_further_dispatch=False,
            )
        return None

    async def on_tick(self, host: LiveSessionHost, *, now: float | None = None) -> dict[str, Any] | None:
        return None

    async def execute_action(
        self,
        host: LiveSessionHost,
        action: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = dict(params or {})
        if action == "start_window":
            if host.state == "winding_down":
                raise ValueError("直播正在收尾下播，不能开启加班窗口")
            return host.overtime_theater.start_window(
                base_duration_minutes=payload.get("base_duration_minutes"),
                max_overtime_minutes=payload.get("max_overtime_minutes"),
                extension_step_minutes=payload.get("extension_step_minutes"),
            )
        if action == "stop_window":
            return host.overtime_theater.stop()
        raise ValueError(f"加班能量条插件不支持动作: {action}")

    def prompt_context(self, host: LiveSessionHost, event: Any = None) -> dict[str, Any] | None:
        if not host.overtime_theater.active:
            return None
        st = host.overtime_theater.status()
        return {"remaining_seconds": st.get("remaining_seconds"), "overtime_minutes": st.get("overtime_minutes")}


class ColdDirectorPlugin:
    """Coexisting capability plugin driving cold-room activity recovery and escalation."""

    manifest = PluginManifest(
        id="cold_director",
        name="冷场自动导演",
        category="capability",
        description="观众冷场时分级暖场与回归接话",
        exclusive_slots=["none"],
        can_rotate=False,
        graceful_boundary="immediate",
        default_enabled=True,
    )

    def status(self, host: LiveSessionHost) -> dict[str, Any]:
        return host.cold_director.status()

    def is_active(self, host: LiveSessionHost) -> bool:
        return host.state == "live"

    def has_blocking_task(self, host: LiveSessionHost) -> bool:
        return False

    async def on_activate(self, host: LiveSessionHost) -> dict[str, Any]:
        return {"plugin_id": self.manifest.id, "status": self.status(host)}

    async def on_deactivate(self, host: LiveSessionHost, *, graceful: bool = True) -> dict[str, Any]:
        host.cold_director.reset()
        return {"plugin_id": self.manifest.id, "reset": True}

    async def on_event(
        self,
        host: LiveSessionHost,
        event: Any,
        gift_resolution: GiftResolution | None = None,
    ) -> PluginEventOutcome | None:
        if _event_field(event, "type") not in {"chat", "gift", "song"}:
            return None
        wakeup = host.cold_director.on_viewer_activity()
        if not wakeup:
            return None
        return PluginEventOutcome(
            plugin_id=self.manifest.id,
            kind="cold_wakeup",
            needs_llm_reply=True,
            summary="观众从冷场阶段回归发言",
            data=dict(wakeup),
            fallback_text=wakeup.get("spoken_text"),
            suppress_further_dispatch=False,
        )

    async def on_tick(self, host: LiveSessionHost, *, now: float | None = None) -> dict[str, Any] | None:
        return None

    async def execute_action(
        self,
        host: LiveSessionHost,
        action: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        raise ValueError(f"冷场导演插件不支持动作: {action}")

    def prompt_context(self, host: LiveSessionHost, event: Any = None) -> dict[str, Any] | None:
        return None
