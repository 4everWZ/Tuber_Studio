"""L4 live routes (`/api/v1/live/*`), live media endpoints, and overlay WebSocket (`/ws/overlay`)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import Body, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import Field

from ...core.live_plugins import LivePluginSessionConfig, RoomStatusSection
from ...core.models import Event, StrictModel
from ...live.activity_filter import LivePoll
from ...live.avatar import LiveAvatar
from ...live.facade import live_facade
from ...live.games.stardew_device import DeviceCommand, create_stardew_device
from ...live.media import (
    MAX_UPLOAD,
    MEDIA_TYPES,
    MusicSettings,
    ObsLayoutId,
    default_game_scene,
    default_karaoke_scene,
    default_scene,
    inspect_audio,
)
from ...live.music.online_songs import SongRequestSettings
from ...live.oc_avatar import LiveOcAvatar
from ...live.options import LiveOptions
from ...live.session import VoiceBridgeStartOptions, VoiceBridgeUtterance
from ...live.session.schedules import LiveScheduleCreate, LiveScheduleUpdate
from ...live.studio import room_feed
from ...persona.characters.performance import performance
from ...persona.memory.live_receipts import PRIVATE_LIVE_VOICE_PLATFORM, private_live_event_sql
from .control_sync import control_dependencies
from .system import ERROR_RESPONSES


class ConfirmSong(StrictModel):
    token: str = Field(min_length=20, max_length=50, pattern=r"^[a-zA-Z0-9_-]+$")
    number: int = Field(ge=1, le=20, strict=True)


class OcVariantUpdate(StrictModel):
    variant: Literal["mature", "q"]


def register_live_routes(app, settings, runtime, auth, *, on_stardew_device=None) -> None:
    """Register all `/api/v1/live/*` routes, live media routes, and `WS /ws/overlay`."""
    device = create_stardew_device()
    app.state.stardew_device = device
    if device.directory and on_stardew_device is not None:
        on_stardew_device(device)
    if getattr(runtime, "live_facade", None) is not None:
        runtime.live_facade.attach_stardew_device(device)

    media, store = runtime.live.media, runtime.store
    facade = live_facade(runtime)
    avatar = LiveAvatar(settings)
    oc_avatar = LiveOcAvatar(settings, store)
    admin_dep = [Depends(auth.require_admin)]
    view_dep = [Depends(auth.require_view)]
    prefix = "/api/v1/live"

    def _overrides_payload() -> dict:
        return facade.active_overrides()

    def _effective_oc_projection(character_id: str) -> dict:
        oc_proj_fn = getattr(facade, "oc_projection", None)
        if callable(oc_proj_fn):
            return oc_proj_fn(character_id)
        raw_variant = getattr(facade, "oc_variant", None)
        effective_variant = raw_variant() if callable(raw_variant) else raw_variant
        if effective_variant and effective_variant != oc_avatar.get_variant():
            class _VariantStore:
                def get(self, key: str, default=None):
                    if key == "live_oc_variant":
                        return effective_variant
                    return store.get(key, default)

            return LiveOcAvatar(settings, _VariantStore()).projection(character_id)
        return oc_avatar.projection(character_id)

    def view(*, operator: bool = False, layout: ObsLayoutId | None = None):
        queued = []
        for identity in runtime.live.queue:
            job = store.job(identity)
            event = store.event(job["event_id"])["payload"]
            if event.get("platform") == PRIVATE_LIVE_VOICE_PLATFORM:
                continue
            snapshot = json.loads(job["media"]) if job.get("media") else None
            if not operator and snapshot is None:
                continue
            is_online = bool(snapshot and snapshot.get("online"))
            if snapshot:
                snapshot = {
                    "mode": snapshot["mode"],
                    "song": {key: snapshot["song"][key] for key in ("id", "title", "artist")},
                }
            queued.append(
                {
                    "id": identity,
                    "type": event["type"],
                    "text": event["text"] if operator else snapshot["song"]["title"],
                    "requester": event["display_name"],
                    "media": snapshot,
                    "preparation": runtime.live.online_songs.preparation_status(identity)
                    if is_online and operator
                    else None,
                }
            )
        events = store.all(
            "SELECT json_extract(payload,'$.type') AS type, "
            "json_extract(payload,'$.display_name') AS display_name, "
            "json_extract(payload,'$.text') AS text "
            "FROM events WHERE session_id=? AND status NOT IN ('filtered','expired','dropped') "
            f"AND NOT ({private_live_event_sql('payload')}) "
            "AND json_extract(payload,'$.type') IN ('chat','gift') ORDER BY id DESC LIMIT 20",
            (runtime.live.session_id,),
        )
        character = runtime.character
        show = performance(store)
        return {
            "scene": facade.scene_config(layout=layout),
            "scene_layout": facade.layout_state(),
            "queue": queued,
            "events": list(reversed(events)),
            "character": {
                "id": character["id"],
                "version": character["version"],
                "name": store.display_name(character["id"]),
            },
            "performance": show,
            "lip_sync": {
                "provider": "ditto",
                "status": "tbd" if show["avatar_enabled"] else "off",
                "renderer": "pet" if show["pets_enabled"] else "none",
            },
            "assets": settings.assets(character) if show["pets_enabled"] else [],
            "live2d": None,
            "oc_avatar": _effective_oc_projection(character["id"]),
            "playback": runtime.live.playback,
            "state": runtime.live.state,
            "muted": runtime.live.muted,
            "server_time": time.time(),
            "overlay_connected": runtime.live.overlay is not None,
            "activities": list(runtime.live.recent_activities),
            "poll": runtime.live.activity_filter.public_poll(),
            "weather_attribution": bool(facade.live_options().get("weather") and not settings.data.get("commercial_mode")),
        }

    async def receive_upload(request: Request, allowed: int):
        descriptor, name = tempfile.mkstemp(prefix=".upload-", dir=media.directory)
        temporary = Path(name)
        size, digest = 0, hashlib.sha256()
        try:
            with os.fdopen(descriptor, "wb") as output:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > min(MAX_UPLOAD, allowed):
                        raise HTTPException(413, "音频上限96MiB")
                    digest.update(chunk)
                    output.write(chunk)
            info = await asyncio.to_thread(inspect_audio, temporary)
            identity = digest.hexdigest()
            target = media.directory / (identity + "." + info["format"])
            if target.is_symlink():
                raise ValueError("音乐文件不能使用链接")
            if not target.exists():
                os.replace(temporary, target)
            runtime.cache.touch(target, seconds=300)
            return {"id": identity, **info, "bytes": size}
        finally:
            temporary.unlink(missing_ok=True)

    @app.get(prefix + "/status", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def live_status():
        return facade.status() | {"active_overrides": _overrides_payload()}

    @app.get(prefix + "/brain", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def live_brain_status():
        return facade.brain_status()

    @app.post(prefix + "/voice-bridge/start", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def start_voice_bridge(
        request: Request,
        options: VoiceBridgeStartOptions = Body(default_factory=VoiceBridgeStartOptions),
    ):
        request_origin = f"{'wss' if request.url.scheme == 'https' else 'ws'}://{request.url.netloc}"
        root_path = request.scope.get("root_path", "")
        try:
            return await facade.start_voice_bridge(
                request_origin=request_origin, root_path=root_path, options=options
            )
        except LookupError as exc:
            raise HTTPException(503, str(exc)) from None
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(409, str(exc)) from None

    @app.post(prefix + "/voice-bridge/stop", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def stop_voice_bridge():
        return await facade.stop_voice_bridge()

    @app.post(prefix + "/voice-bridge/utterances", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def ingest_voice_bridge_utterance(body: VoiceBridgeUtterance):
        try:
            return await facade.ingest_voice_bridge_utterance(
                body.origin, speaker_name=body.speaker_name
            )
        except LookupError as exc:
            raise HTTPException(503, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.get(prefix + "/view", dependencies=view_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def live_view(request: Request, layout: ObsLayoutId | None = Query(default=None)):
        return view(operator=auth.admin_ok(request), layout=layout)

    @app.get(prefix + "/studio", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def live_studio():
        return (
            view(operator=True)
            | room_feed(runtime.live)
            | {
                "live_enabled": settings.data.get("features", {}).get("live_enabled", False),
                "inference_transitioning": False,
                "active_overrides": _overrides_payload(),
                "winding_down": runtime.live.wind_down_status(),
                "blocking_tasks": runtime.live.blocking_tasks(),
                "plugins": facade.list_plugins(),
            }
        )

    @app.get("/media/live2d/{group}/{relative:path}", dependencies=view_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def live2d_file(group: str, relative: str):
        try:
            path = avatar.file(runtime.character["id"], group, relative)
        except (OSError, KeyError, TypeError, ValueError, AttributeError):
            raise HTTPException(404, "Live2D 文件未安装") from None
        return FileResponse(path, headers={"Cache-Control": "private, max-age=60"})

    @app.get(
        "/media/oc/{character_id}/{variant}/model.glb",
        dependencies=view_dep,
        responses=ERROR_RESPONSES,
        tags=["live"],
    )
    async def oc_avatar_model_file(character_id: str, variant: str):
        try:
            path = oc_avatar.model_file(character_id, variant)
        except (OSError, KeyError, TypeError, ValueError, FileNotFoundError):
            raise HTTPException(404, "OC 3D 模型文件未安装") from None
        return FileResponse(
            path,
            media_type="model/gltf-binary",
            headers={"Cache-Control": "private, max-age=300"},
        )

    @app.get(
        "/media/oc/{character_id}/{variant}/{state}.png",
        dependencies=view_dep,
        responses=ERROR_RESPONSES,
        tags=["live"],
    )
    async def oc_avatar_file(character_id: str, variant: str, state: str):
        try:
            path = oc_avatar.file(character_id, variant, state)
        except (OSError, KeyError, TypeError, ValueError, FileNotFoundError):
            raise HTTPException(404, "OC 形象文件未安装") from None
        return FileResponse(path, media_type="image/png", headers={"Cache-Control": "private, max-age=300"})

    @app.get("/media/music/{identity}", dependencies=view_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def music_file(identity: str):
        path = media.blob(identity)
        runtime.cache.touch(path)
        return FileResponse(path, media_type=MEDIA_TYPES[path.suffix])

    @app.get(prefix + "/scene/profiles", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def scene_profiles():
        return media.scene_profiles()

    @app.get(prefix + "/scene", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def get_scene(layout: ObsLayoutId | None = Query(default=None)):
        return facade.scene_config(layout=layout) | {"active_overrides": _overrides_payload()}

    @app.put(prefix + "/scene", dependencies=control_dependencies(admin_dep, runtime, "live"), responses=ERROR_RESPONSES, tags=["live"])
    async def save_scene(
        data: dict = Body(...),
        layout: ObsLayoutId | None = Query(default=None),
    ):
        payload = dict(data)
        payload.pop("active_overrides", None)
        body_layout = payload.pop("layout", None)
        resolved = layout or body_layout
        saved = facade.save_scene_config(payload, layout=resolved)
        if resolved is None or resolved == facade.layout_state()["active_layout"]:
            await runtime.live.send_overlay({"type": "scene", "scene": saved})
        return saved | {"active_overrides": _overrides_payload()}

    @app.get(prefix + "/scene/default", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def reset_scene(layout: ObsLayoutId | None = Query(default=None)):
        if layout == "game":
            return default_game_scene()
        if layout == "karaoke":
            return default_karaoke_scene()
        return default_scene()

    @app.post(prefix + "/scene/layout", dependencies=control_dependencies(admin_dep, runtime, "live"), responses=ERROR_RESPONSES, tags=["live"])
    async def set_scene_layout(data: dict = Body(default_factory=dict)):
        state = facade.set_layout(layout=data.get("layout"), locked=data.get("locked"))
        scene = facade.scene_config()
        await runtime.live.send_overlay({"type": "scene", "scene": scene})
        return state | {"scene": scene, "active_overrides": _overrides_payload()}

    @app.post(prefix + "/scene/oc-variant", dependencies=control_dependencies(admin_dep, runtime, "live"), responses=ERROR_RESPONSES, tags=["live"])
    async def set_scene_oc_variant(data: OcVariantUpdate):
        result = facade.set_oc_variant(data.variant)
        projection = _effective_oc_projection(runtime.character["id"])
        await runtime.live.send_overlay({"type": "scene"})
        return result | {"oc_avatar": projection, "active_overrides": _overrides_payload()}

    @app.get(prefix + "/music", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def music():
        return {
            "settings": facade.music_config(),
            "songs": media.songs(),
            "singing": media.singing.describe(runtime.character),
        }

    @app.put(prefix + "/music", dependencies=control_dependencies(admin_dep, runtime, "live"), responses=ERROR_RESPONSES, tags=["live"])
    async def save_music(data: MusicSettings):
        return facade.save_music_settings(data.model_dump(), runtime.character)

    @app.put(prefix + "/songs/{identity}", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def save_song(identity: str, data: dict = Body(...)):
        if data.get("id") != identity:
            raise ValueError("歌曲ID不一致")
        return await media.save_song(data)

    @app.delete(prefix + "/songs/{identity}", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def remove_song(identity: str):
        store.set("music_catalog", [song for song in media.songs() if song["id"] != identity])
        return {"removed": identity}

    @app.post(prefix + "/uploads", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def upload(request: Request):
        try:
            async with (
                asyncio.timeout(90),
                runtime.cache.write("music", int(request.headers.get("content-length") or MAX_UPLOAD)) as allowed,
            ):
                return await receive_upload(request, allowed)
        except TimeoutError:
            raise ValueError("歌曲上传超过90秒，已取消并释放临时文件") from None

    @app.get(prefix + "/online", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def online_status():
        return facade.online_music_status()

    @app.put(prefix + "/online", dependencies=control_dependencies(admin_dep, runtime, "live"), responses=ERROR_RESPONSES, tags=["live"])
    async def configure_online(data: SongRequestSettings):
        return await facade.save_online_music_config(data.model_dump())

    @app.post(prefix + "/online/restart", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def restart_online():
        if not runtime.live.online_songs.config()["enabled"]:
            raise ValueError("请先启用在线点歌")
        return await runtime.live.online_songs.configure(runtime.live.online_songs.config(), restart=True)

    @app.get(prefix + "/online/search", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def online_search(q: str):
        if not q.strip() or len(q) > 100:
            raise ValueError("请输入100字以内的歌名／歌手")
        return {"songs": await runtime.live.online_songs.search(q)}

    @app.post(prefix + "/online/confirm", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def confirm_online(data: ConfirmSong):
        event, snapshot = runtime.live.online_songs.confirm(data.token, data.number)
        return await runtime.submit(event, online_snapshot=snapshot)

    @app.put(prefix + "/queue", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def reorder(data: list[str] = Body(...)):
        if len(data) != len(set(data)) or set(data) != set(runtime.live.queue):
            raise ValueError("队列已改变，请刷新后重排完整待播队列")
        runtime.live.queue[:] = data
        runtime.live.online_songs.sync()
        return {"queue": data}

    @app.delete(prefix + "/queue/{identity}", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def remove_queued(identity: str):
        if identity not in runtime.live.queue:
            raise ValueError("该任务已开始或不在队列中")
        runtime.live.queue.remove(identity)
        job = store.job(identity)
        store.update_job(identity, status="cancelled", error="人工移除待播任务")
        store.execute("UPDATE events SET status='cancelled',reason=? WHERE id=?", ("人工移除", job["event_id"]))
        runtime.live.online_songs.sync()
        return {"removed": identity}

    @app.post(prefix + "/mock-event", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def mock_event(event: Event):
        return await runtime.submit(event)

    @app.get(prefix + "/options", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def live_options():
        return facade.live_options()

    @app.put(prefix + "/options", dependencies=control_dependencies(admin_dep, runtime, "live"), responses=ERROR_RESPONSES, tags=["live"])
    async def set_live_options(data: LiveOptions):
        return facade.update_live_options(data.model_dump())

    @app.post(prefix + "/poll/start", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def start_poll(data: LivePoll):
        return runtime.live.start_poll(data)

    @app.post(prefix + "/poll/finish", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def finish_poll():
        return runtime.live.finish_poll()

    def cold_director_snapshot() -> dict:
        raw = runtime.live.cold_director.status()
        return raw | {
            "idle_seconds": raw.get("elapsed_seconds", 0.0),
            "next_action_in_seconds": raw.get("seconds_until_next"),
            "cadence_seconds": getattr(runtime.live.cold_director, "tier3_cadence", 300.0),
            "active": runtime.live.state == "live",
        }

    @app.get(prefix + "/schedules", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def list_live_schedules():
        return runtime.live.live_schedules.status()

    @app.post(prefix + "/schedules", dependencies=control_dependencies(admin_dep, runtime, "live", scope="schedule"), responses=ERROR_RESPONSES, tags=["live"])
    async def create_live_schedule(body: LiveScheduleCreate):
        schedule = await runtime.live.live_schedules.create(body)
        return {
            "schedule": schedule,
            "status": runtime.live.live_schedules.status(),
        }

    @app.patch(prefix + "/schedules/{schedule_id}", dependencies=control_dependencies(admin_dep, runtime, "live", scope="schedule"), responses=ERROR_RESPONSES, tags=["live"])
    async def update_live_schedule(schedule_id: str, body: LiveScheduleUpdate):
        schedule = await runtime.live.live_schedules.update(schedule_id, body)
        return {
            "schedule": schedule,
            "status": runtime.live.live_schedules.status(),
        }

    @app.delete(prefix + "/schedules/{schedule_id}", dependencies=control_dependencies(admin_dep, runtime, "live", scope="schedule"), responses=ERROR_RESPONSES, tags=["live"])
    async def delete_live_schedule(schedule_id: str):
        deleted = await runtime.live.live_schedules.delete(schedule_id)
        return {
            "deleted": deleted["id"],
            "status": runtime.live.live_schedules.status(),
        }

    @app.get(prefix + "/overtime", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def get_overtime_status():
        return runtime.live.overtime_theater.status()

    @app.post(prefix + "/overtime/start", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def start_overtime_window(data: dict = Body(default_factory=dict)):
        return await facade.execute_plugin_action(
            "overtime",
            "start_window",
            params={
                "base_duration_minutes": int(data.get("base_duration_minutes", 60)),
                "max_overtime_minutes": int(data.get("max_overtime_minutes", 120)),
                "extension_step_minutes": int(data.get("extension_step_minutes", 15)),
            },
        )

    @app.post(prefix + "/overtime/stop", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def stop_overtime_window():
        return runtime.live.overtime_theater.stop()

    async def _push_scene_if_changed(result: dict | None) -> None:
        if result and result.get("scene_changed"):
            await runtime.live.send_overlay({"type": "scene", "scene": facade.scene_config()})

    async def _sync_rundown() -> None:
        if runtime.live.rundown.active and not runtime.live.rundown.paused:
            transition = await runtime.live.rundown.tick()
            await _push_scene_if_changed(transition)

    @app.get(prefix + "/shows/status", responses=ERROR_RESPONSES, tags=["live"])
    async def get_live_shows_status():
        await _sync_rundown()
        return {
            "character": store.display_name(runtime.character["id"]),
            "draw_and_guess": runtime.live.draw_and_guess.get_overlay_state(),
            "turtle_soup": runtime.live.turtle_soup.get_overlay_state(),
            "roast_radio": runtime.live.roast_radio.get_overlay_state(),
            "cold_director": cold_director_snapshot(),
            "overtime": runtime.live.overtime_theater.status(),
            "poll": runtime.live.activity_filter.public_poll(),
            "rundown": runtime.live.rundown.state(),
            "scene_layout": facade.layout_state(),
            "winding_down": runtime.live.wind_down_status(),
            "blocking_tasks": runtime.live.blocking_tasks(),
            "plugins": facade.list_plugins(),
        }

    @app.get(prefix + "/rundown", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def get_rundown():
        await _sync_rundown()
        return facade.rundown_status() | {"active_overrides": _overrides_payload()}

    @app.put(prefix + "/rundown", dependencies=control_dependencies(admin_dep, runtime, "live"), responses=ERROR_RESPONSES, tags=["live"])
    async def put_rundown(data: dict = Body(...)):
        payload = dict(data)
        payload.pop("active_overrides", None)
        facade.save_rundown_plan(payload)
        return facade.rundown_status() | {"active_overrides": _overrides_payload()}

    @app.post(prefix + "/rundown/start", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def start_rundown(data: dict = Body(default_factory=dict)):
        res = await runtime.live.rundown.start(mode=data.get("mode"))
        await _push_scene_if_changed(res)
        return facade.rundown_status()

    @app.post(prefix + "/rundown/pause", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def pause_rundown():
        runtime.live.rundown.pause()
        return facade.rundown_status()

    @app.post(prefix + "/rundown/resume", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def resume_rundown():
        runtime.live.rundown.resume()
        return facade.rundown_status()

    @app.post(prefix + "/rundown/stop", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def stop_rundown():
        runtime.live.rundown.stop()
        return facade.rundown_status()

    @app.post(prefix + "/rundown/next", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def next_rundown(data: dict = Body(default_factory=dict)):
        res = await runtime.live.rundown.next(force=bool(data.get("force", True)))
        await _push_scene_if_changed(res)
        return facade.rundown_status()

    @app.post(prefix + "/rundown/jump", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def jump_rundown(data: dict = Body(...)):
        res = await runtime.live.rundown.jump(index=data.get("index"), segment_id=data.get("segment_id"))
        await _push_scene_if_changed(res)
        return facade.rundown_status()

    @app.post(prefix + "/rundown/vote-now", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def vote_now_rundown(data: dict = Body(default_factory=dict)):
        res = await runtime.live.rundown.open_game_vote(duration_seconds=data.get("duration_seconds"))
        return facade.rundown_status() | {"poll": res["poll"]}

    @app.post(prefix + "/rundown/settle-vote", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def settle_vote_rundown():
        res = await runtime.live.rundown.settle_vote()
        await _push_scene_if_changed(res)
        return facade.rundown_status() | {
            "vote_result": res.get("vote_result"),
            "fallback": res.get("fallback", False),
        }

    @app.post(prefix + "/rundown/extend-chat", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def extend_chat_rundown(data: dict = Body(default_factory=dict)):
        raw_mins = data.get("minutes")
        res = await runtime.live.rundown.extend_chat(
            minutes=None if raw_mins is None else int(raw_mins)
        )
        await _push_scene_if_changed(res)
        return facade.rundown_status()

    @app.post(prefix + "/rundown/adjust-time", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def adjust_time_rundown(data: dict = Body(...)):
        runtime.live.rundown.adjust_time(
            delta_minutes=data.get("delta_minutes"),
            set_remaining_minutes=data.get("set_remaining_minutes"),
        )
        return facade.rundown_status()

    @app.get(prefix + "/fine-settings", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def get_fine_settings():
        return facade.fine_settings()

    @app.put(prefix + "/fine-settings", dependencies=control_dependencies(admin_dep, runtime, "live"), responses=ERROR_RESPONSES, tags=["live"])
    async def put_fine_settings(data: dict = Body(...)):
        payload = dict(data)
        payload.pop("active_overrides", None)
        return facade.update_fine_settings(payload)

    @app.post(prefix + "/shows/turtle-soup/start", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def start_turtle_soup(data: dict = Body(default_factory=dict)):
        params = {key: data[key] for key in ("trigger_user", "genre", "use_llm") if key in data}
        return await facade.execute_plugin_action("turtle_soup", "start_round", params=params)

    @app.post(prefix + "/shows/turtle-soup/hint", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def hint_turtle_soup():
        return runtime.live.turtle_soup.give_hint()

    @app.post(prefix + "/shows/turtle-soup/reveal", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def reveal_turtle_soup(data: dict = Body(default_factory=dict)):
        return runtime.live.turtle_soup.reveal_and_stop(winner=data.get("winner"))

    @app.post(prefix + "/shows/roast-radio/start-debate", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def start_roast_radio_debate(data: dict = Body(default_factory=dict)):
        params = {key: data[key] for key in ("topic", "side_a", "side_b", "trigger_user") if key in data}
        return await facade.execute_plugin_action("roast_radio", "start_debate", params=params)

    @app.post(prefix + "/shows/roast-radio/roast", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def trigger_roast_radio(data: dict = Body(default_factory=dict)):
        params = {key: data[key] for key in ("topic",) if key in data}
        return await facade.execute_plugin_action("roast_radio", "generate_roast", params=params)

    @app.post(prefix + "/shows/roast-radio/stop", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def stop_roast_radio():
        return runtime.live.roast_radio.stop()

    @app.get(prefix + "/cold-director/status", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def get_cold_director_status():
        return cold_director_snapshot()

    @app.post(prefix + "/cold-director/trigger", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def trigger_cold_director(data: dict = Body(default_factory=dict)):
        director = runtime.live.cold_director
        tier_override = data.get("tier")
        now_ts = time.monotonic()
        if tier_override is not None:
            tier_val = int(tier_override)
            tier_offsets = {1: 95.0, 2: 305.0, 3: 905.0}
            offset = tier_offsets.get(tier_val, 95.0)
            director.last_viewer_activity = now_ts - offset
            director.last_action_at = None
            target_now = now_ts
        else:
            if director.current_tier(now_ts) == 0:
                director.last_viewer_activity = now_ts - 95.0
            due = director.next_action_due(now_ts)
            target_now = max(now_ts, due) if due is not None else now_ts
        segment = await director.next_segment(
            now=target_now,
            llm=runtime.llm,
            draw_and_guess=runtime.live.draw_and_guess,
            turtle_soup=runtime.live.turtle_soup,
            roast_radio=runtime.live.roast_radio,
            options=runtime.live.options(),
        )
        return {
            "spoken_text": (segment or {}).get("spoken_text"),
            "segment": segment,
            "status": cold_director_snapshot(),
        }

    @app.get(prefix + "/plugins", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def list_live_plugins():
        return {
            "plugins": facade.list_plugins(),
            "config": facade.plugin_config(),
            "available_games": facade.available_chat_games(),
            "available_actions": facade.available_plugin_actions(),
            "active_overrides": _overrides_payload(),
        }

    @app.post(prefix + "/plugins/validate", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def validate_live_plugins(data: LivePluginSessionConfig):
        return facade.validate_plugin_config(data)

    @app.put(prefix + "/plugins/config", dependencies=control_dependencies(admin_dep, runtime, "live"), responses=ERROR_RESPONSES, tags=["live"])
    async def save_live_plugins_config(data: dict = Body(...)):
        payload = dict(data)
        payload.pop("active_overrides", None)
        scope = payload.pop("scope", None)
        saved = facade.save_plugin_config(payload, scope=scope)
        return {
            "config": saved,
            "plugins": facade.list_plugins(),
            "active_overrides": _overrides_payload(),
        }

    @app.post(prefix + "/plugins/{plugin_id}/activate", dependencies=control_dependencies(admin_dep, runtime, "live"), responses=ERROR_RESPONSES, tags=["live"])
    async def activate_live_plugin(plugin_id: str, data: dict = Body(default_factory=dict)):
        res = await facade.switch_active_plugin(plugin_id, force=bool(data.get("force", False)))
        return res | {"config": facade.plugin_config(), "plugins": facade.list_plugins()}

    @app.post(prefix + "/plugins/{plugin_id}/action", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def execute_live_plugin_action(plugin_id: str, data: dict = Body(...)):
        action = str(data.get("action") or "").strip()
        if not action:
            raise ValueError("缺少 action")
        return await facade.execute_plugin_action(
            plugin_id,
            action,
            params=data.get("params"),
            request_id=data.get("request_id"),
        )

    @app.get(prefix + "/gifts/catalog", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def get_gift_catalog():
        return facade.gift_catalog() | {"active_overrides": _overrides_payload()}

    @app.put(prefix + "/gifts/catalog", dependencies=control_dependencies(admin_dep, runtime, "live"), responses=ERROR_RESPONSES, tags=["live"])
    async def put_gift_catalog(data: dict = Body(...)):
        payload = dict(data)
        payload.pop("active_overrides", None)
        scope = payload.pop("scope", None)
        saved = facade.save_gift_catalog(payload, scope=scope)
        return saved | {"active_overrides": _overrides_payload()}

    @app.get(prefix + "/room-status", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def get_room_status(section: RoomStatusSection = Query("all")):
        return facade.room_status_snapshot(section)

    @app.post(prefix + "/{action}", dependencies=control_dependencies(admin_dep, runtime, "live", "persona", scope="session"), responses=ERROR_RESPONSES, tags=["live"])
    async def control(action: str, data: dict | None = Body(default=None)):
        if action == "wind_down":
            payload = data or {}
            reason = str(payload.get("reason") or "人工触发收尾下播")
            source = str(payload.get("source") or "manual")
            await facade.request_wind_down(reason=reason, source=source)
            return runtime.status()
        return await runtime.control(action)

    @app.get(prefix + "/events", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def events(limit: int = Query(50, ge=1, le=200)):
        rows = store.all("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
        for row in rows:
            row["payload"] = json.loads(row["payload"])
        return rows

    @app.get(prefix + "/jobs", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def jobs(limit: int = Query(50, ge=1, le=200)):
        rows = store.all("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,))
        for row in rows:
            row.pop("playback_token", None)
        return rows

    @app.get(prefix + "/interactive-rules", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def get_interactive_rules():
        return facade.interactive_rules() | {"active_overrides": _overrides_payload()}

    @app.put(prefix + "/interactive-rules", dependencies=control_dependencies(admin_dep, runtime, "live"), responses=ERROR_RESPONSES, tags=["live"])
    async def put_interactive_rules(data: dict = Body(...)):
        payload = dict(data)
        payload.pop("active_overrides", None)
        return facade.update_interactive_rules(payload) | {"active_overrides": _overrides_payload()}

    @app.get(prefix + "/games/status", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def get_games_status():
        return runtime.live.game_livestream.status()

    @app.post(prefix + "/games/control", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def control_game(data: dict = Body(...)):
        return runtime.live.game_livestream.transfer_control(data.get("owner"))

    @app.post(prefix + "/games/switch", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def switch_game(data: dict = Body(...)):
        target = data.get("game_id")
        if not target:
            raise ValueError("缺少 game_id")
        return runtime.live.game_livestream.switch_game(target, reason="主播后台手动切换")

    @app.post(prefix + "/games/action", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def execute_game_action(data: dict = Body(...)):
        action = data.get("action")
        if not action:
            raise ValueError("缺少 action")
        return runtime.live.game_livestream.manual_action(action, data.get("params"))

    @app.post(prefix + "/games/step", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def step_game():
        return runtime.live.game_livestream.step_game()

    @app.get(prefix + "/draw-and-guess/status", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def get_draw_and_guess_status():
        return runtime.live.draw_and_guess.get_overlay_state()

    @app.post(prefix + "/draw-and-guess/start", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def start_draw_and_guess(data: dict = Body(default_factory=dict)):
        params = {
            key: data[key]
            for key in ("trigger_user", "duration_sec", "theme", "mode", "use_llm", "gift_name")
            if key in data
        }
        if "use_llm" not in params:
            params["use_llm"] = False
        return await facade.execute_plugin_action("draw_and_guess", "start_round", params=params)

    @app.post(prefix + "/draw-and-guess/stop", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    async def stop_draw_and_guess():
        return runtime.live.draw_and_guess.stop_round()

    @app.get(prefix + "/draw-and-guess/overlay", responses=ERROR_RESPONSES, tags=["live"])
    async def draw_and_guess_overlay_data():
        return runtime.live.draw_and_guess.get_overlay_state() | {
            "character": store.display_name(runtime.character["id"])
        }

    @app.get(prefix + "/games/device/stardew", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    def stardew_state():
        return device.status()

    @app.post(prefix + "/games/device/stardew/actions", dependencies=admin_dep, responses=ERROR_RESPONSES, tags=["live"])
    def stardew_submit(command: DeviceCommand):
        try:
            return device.submit(command)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get(
        prefix + "/games/device/stardew/actions/{session}/{identity}",
        dependencies=admin_dep,
        responses=ERROR_RESPONSES,
        tags=["live"],
    )
    def stardew_receipt(session: UUID, identity: UUID):
        result = device.receipt(session, identity)
        if result is None:
            raise HTTPException(404, "没有这个实机会话的动作记录")
        return result

    @app.websocket("/ws/overlay")
    async def overlay_ws(websocket: WebSocket):
        if not auth.same_origin(websocket) or not (auth.admin_ok(websocket) or auth.overlay_ok(websocket)):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        owner = await runtime.live.attach_overlay(websocket)
        try:
            while True:
                raw = await websocket.receive_text()
                if len(raw) > 4096:
                    await websocket.close(code=1009)
                    break
                try:
                    data = json.loads(raw)
                    if isinstance(data, dict):
                        await runtime.live.acknowledge(owner, data)
                except json.JSONDecodeError:
                    pass
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            await runtime.live.detach_overlay(owner)
