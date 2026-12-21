"""Self-contained loopback Omni realtime visual fixture matching the real duplex.py wire protocol."""

from __future__ import annotations

import base64
import io
import json
import math
import os
import struct
from secrets import token_urlsafe

import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from PIL import Image

FORBIDDEN_FIELDS = frozenset({"video_clear", "video_frame_meta", "visual_epoch"})


def _classify_rgb(r: float, g: float, b: float) -> str:
    if r > 170 and g > 110 and b < 85 and abs(r - g) < 110:
        return "amber"
    if r - max(g, b) > 55:
        return "red"
    if b - max(r, g) > 45:
        return "blue"
    if g - max(r, b) > 40:
        return "green"
    return f"rgb({int(r)},{int(g)},{int(b)})"


def _decode_frame_color(data_url: str) -> dict:
    payload = data_url.split(",", 1)[1] if "," in data_url else data_url
    raw = base64.b64decode(payload, validate=True)
    with Image.open(io.BytesIO(raw)) as img:
        rgb = img.convert("RGB")
        w, h = rgb.size
        sample = rgb.resize((8, 8))
        pixels = list(sample.getdata())
        avg_r = sum(p[0] for p in pixels) / len(pixels)
        avg_g = sum(p[1] for p in pixels) / len(pixels)
        avg_b = sum(p[2] for p in pixels) / len(pixels)
        return {
            "width": w,
            "height": h,
            "bytes": len(raw),
            "color": _classify_rgb(avg_r, avg_g, avg_b),
        }


def build_app() -> FastAPI:
    app = FastAPI()
    rate = 16000
    silence = bytes(rate // 4)
    tone = b"".join(
        struct.pack("<h", round(9000 * math.sin(index * math.tau * 240 / rate)))
        for index in range(5 * rate)
    )
    sound = base64.b64encode(silence + tone + silence).decode()

    state = {
        "tickets": set(),
        "legacy_mode": False,
        "input_audio": 0,
        "received_frames": [],
        "clear_events": [],
        "source_switches": [],
        "visual_triggers": [],
        "interrupts": [],
        "protocol_violations": [],
        "played_by_response": {},
        "active_video_source": None,
        "last_cached_frame": None,
        "last_visual_response_id": None,
        "closed": 0,
        "sequence": 0,
        "sockets": set(),
    }

    @app.post("/mode/{mode}")
    async def set_mode(mode: str):
        if mode not in {"modern", "legacy"}:
            raise HTTPException(400, "unknown mode")
        state["legacy_mode"] = mode == "legacy"
        return {"legacy_mode": state["legacy_mode"]}

    @app.post("/v1/browser-tickets")
    async def mint_browser_ticket(request: Request):
        auth = request.headers.get("authorization", "")
        if auth != "Bearer private-call-fixture":
            raise HTTPException(401, "invalid fixture key")
        ticket = token_urlsafe(24)
        state["tickets"].add(ticket)
        return {"ticket": ticket, "expires_in": 60}

    async def _send_reply(ws: WebSocket, response_id: str, transcript: str):
        meta = {"model_speak": True, "epoch": state["sequence"]}
        await ws.send_json({"type": "response.created", "response": {"id": response_id}})
        await ws.send_json({
            "type": "response.output_audio.delta",
            "response_id": response_id,
            "item_id": f"item_{response_id}",
            "content_index": 0,
            "format": "pcm16",
            "sample_rate_hz": rate,
            "metadata": meta,
            "delta": sound,
        })
        await ws.send_json({
            "type": "response.output_audio_transcript.delta",
            "response_id": response_id,
            "item_id": f"item_{response_id}",
            "content_index": 0,
            "metadata": meta,
            "delta": transcript,
        })
        await ws.send_json({
            "type": "response.output_audio.done",
            "response_id": response_id,
            "item_id": f"item_{response_id}",
            "content_index": 0,
            "metadata": meta,
        })
        await ws.send_json({
            "type": "response.output_audio_transcript.done",
            "response_id": response_id,
            "item_id": f"item_{response_id}",
            "content_index": 0,
            "metadata": meta,
            "transcript": transcript,
        })
        await ws.send_json({
            "type": "response.done",
            "response_id": response_id,
            "response": {"id": response_id, "status": "completed"},
        })

    @app.websocket("/v1/realtime")
    async def realtime(ws: WebSocket):
        ticket = ws.query_params.get("ticket", "")
        if ticket not in state["tickets"]:
            await ws.close(code=1008)
            return
        state["tickets"].discard(ticket)
        await ws.accept()
        hello = await ws.receive_json()
        assert hello["type"] == "session.update"
        capabilities = {
            "implementation_level": "model_native_duplex",
            "chunk_period_ms": 1000,
        }
        if not state["legacy_mode"]:
            capabilities["supports_video_frames"] = True
            capabilities["supports_video_source_switch"] = True
        await ws.send_json({"type": "session.created", "session": {"capabilities": capabilities}})
        state["sockets"].add(ws)
        try:
            while True:
                raw = await ws.receive_text()
                msg = json.loads(raw)
                kind = msg.get("type")
                if kind == "input_video_buffer.clear":
                    state["protocol_violations"].append("forbidden_event:input_video_buffer.clear")
                    continue
                if bad_keys := (set(msg) & FORBIDDEN_FIELDS):
                    state["protocol_violations"].append(f"forbidden_fields:{sorted(bad_keys)}")
                if kind == "input_audio_buffer.append":
                    audio_b64 = msg.get("audio", "")
                    frames = msg.get("video_frames")
                    assert msg.get("format") == "pcm16" and msg.get("sample_rate_hz") == 16000
                    if audio_b64 == "":
                        # Empty-audio clear packet: video_frames must be []
                        if isinstance(frames, list) and len(frames) == 0:
                            state["last_cached_frame"] = None
                            state["active_video_source"] = None
                            state["clear_events"].append({"via": "empty_audio_clear"})
                        else:
                            state["protocol_violations"].append("empty_audio_without_empty_video_frames")
                        continue
                    samples = base64.b64decode(audio_b64, validate=True)
                    assert len(samples) == 32000
                    state["input_audio"] += 1
                    if isinstance(frames, list) and len(frames) == 0:
                        state["last_cached_frame"] = None
                        state["active_video_source"] = None
                        state["clear_events"].append({"via": "audio_empty_frames_clear"})
                    elif isinstance(frames, list) and frames:
                        if state["legacy_mode"]:
                            state["protocol_violations"].append("video_frames_sent_to_legacy_gateway")
                        video_source = msg.get("video_source")
                        if not isinstance(video_source, str) or not video_source:
                            state["protocol_violations"].append("missing_video_source")
                        elif state["active_video_source"] and state["active_video_source"] != video_source:
                            state["source_switches"].append({
                                "from": state["active_video_source"],
                                "to": video_source,
                            })
                        state["active_video_source"] = video_source
                        decoded = _decode_frame_color(frames[-1])
                        record = {
                            **decoded,
                            "video_source": video_source,
                        }
                        state["last_cached_frame"] = record
                        state["received_frames"].append(record)
                elif kind == "response.create":
                    resp_obj = msg.get("response") or {}
                    if "metadata" in resp_obj:
                        state["protocol_violations"].append("forbidden_field:response.metadata")
                    state["visual_triggers"].append({
                        "cached_frame": state["last_cached_frame"],
                        "video_source": state["active_video_source"],
                    })
                    state["sequence"] += 1
                    resp_id = f"visual-{state['sequence']}"
                    state["last_visual_response_id"] = resp_id
                    cached = state["last_cached_frame"]
                    label = cached["color"] if cached else "none"
                    await _send_reply(ws, resp_id, f"看到画面变化：{label}。")
                elif kind in {"response.cancel", "output_audio_buffer.clear"}:
                    state["interrupts"].append(kind)
                    await ws.send_json({
                        "type": "output_audio_buffer.cleared",
                        "response_id": f"visual-{state['sequence']}",
                    })
                elif kind == "playback.ack":
                    rid = msg["response_id"]
                    state["played_by_response"][rid] = max(
                        state["played_by_response"].get(rid, 0), int(msg["played_ms"])
                    )
                elif kind == "session.close":
                    state["closed"] += 1
                    break
        except WebSocketDisconnect:
            pass
        finally:
            state["sockets"].discard(ws)

    @app.post("/stimulus/late_stale_visual")
    async def stimulus_late_stale():
        if len(state["sockets"]) != 1:
            raise HTTPException(409, "no single active socket")
        ws = next(iter(state["sockets"]))
        stale_id = state["last_visual_response_id"]
        if not stale_id:
            raise HTTPException(409, "no previous visual response id")
        # Re-emit late audio + transcript chunks for the already-cancelled response_id (no metadata!)
        await ws.send_json({
            "type": "response.output_audio.delta",
            "response_id": stale_id,
            "item_id": f"item_{stale_id}_late",
            "content_index": 0,
            "format": "pcm16",
            "sample_rate_hz": rate,
            "metadata": {"model_speak": True, "epoch": state["sequence"] + 1},
            "delta": sound,
        })
        await ws.send_json({
            "type": "response.output_audio_transcript.delta",
            "response_id": stale_id,
            "item_id": f"item_{stale_id}_late",
            "content_index": 0,
            "delta": "这是停止共享前的旧画面描述。",
        })
        return {"response_id": stale_id, "last_cached_frame": state["last_cached_frame"]}

    @app.post("/stimulus/post_stop_question")
    async def stimulus_post_stop_question():
        if len(state["sockets"]) != 1:
            raise HTTPException(409, "no single active socket")
        ws = next(iter(state["sockets"]))
        state["sequence"] += 1
        resp_id = f"post-stop-{state['sequence']}"
        cached = state["last_cached_frame"]
        transcript = "现在没有看到共享画面。" if cached is None else f"旧画面残留：{cached['color']}。"
        await _send_reply(ws, resp_id, transcript)
        return {"response_id": resp_id, "cached_frame": cached}

    @app.get("/observations")
    async def observations():
        return {
            "legacy_mode": state["legacy_mode"],
            "input_audio": state["input_audio"],
            "received_frames": state["received_frames"],
            "clear_events": state["clear_events"],
            "source_switches": state["source_switches"],
            "visual_triggers": state["visual_triggers"],
            "interrupts": state["interrupts"],
            "protocol_violations": state["protocol_violations"],
            "played_by_response": state["played_by_response"],
            "active_video_source": state["active_video_source"],
            "last_cached_frame": state["last_cached_frame"],
            "last_visual_response_id": state["last_visual_response_id"],
            "closed": state["closed"],
        }

    return app


if __name__ == "__main__":
    port = int(os.getenv("STUDIO_VISUAL_FIXTURE_PORT", "18966"))
    uvicorn.run(build_app(), host="127.0.0.1", port=port, log_level="warning")
