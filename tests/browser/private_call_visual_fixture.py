"""Self-contained loopback Omni realtime visual fixture for Playwright browser acceptance."""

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
        "input_audio": 0,
        "received_frames": [],
        "clear_events": [],
        "visual_triggers": [],
        "interrupts": [],
        "played_by_response": {},
        "last_cached_frame": None,
        "closed": 0,
        "sequence": 0,
        "sockets": set(),
    }

    @app.post("/v1/browser-tickets")
    async def mint_browser_ticket(request: Request):
        auth = request.headers.get("authorization", "")
        if auth != "Bearer private-call-fixture":
            raise HTTPException(401, "invalid fixture key")
        ticket = token_urlsafe(24)
        state["tickets"].add(ticket)
        return {"ticket": ticket, "expires_in": 60}

    async def _send_reply(ws: WebSocket, response_id: str, transcript: str, *, metadata: dict | None = None):
        meta = {"model_speak": True, "epoch": state["sequence"], **(metadata or {})}
        await ws.send_json({"type": "response.created", "response": {"id": response_id, "metadata": meta}})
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
            "response": {"id": response_id, "status": "completed", "metadata": meta},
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
        await ws.send_json({
            "type": "session.created",
            "session": {
                "capabilities": {
                    "implementation_level": "model_native_duplex",
                    "chunk_period_ms": 1000,
                    "supports_video_clear": True,
                }
            },
        })
        state["sockets"].add(ws)
        try:
            while True:
                raw = await ws.receive_text()
                msg = json.loads(raw)
                kind = msg.get("type")
                if kind == "input_audio_buffer.append":
                    samples = base64.b64decode(msg["audio"], validate=True)
                    assert len(samples) == 32000 and msg.get("sample_rate_hz") == 16000
                    state["input_audio"] += 1
                    frames = msg.get("video_frames")
                    if msg.get("video_clear") or (isinstance(frames, list) and len(frames) == 0):
                        state["last_cached_frame"] = None
                        state["clear_events"].append({
                            "via": "append_clear",
                            "visual_epoch": msg.get("visual_epoch"),
                        })
                    elif isinstance(frames, list) and frames:
                        decoded = _decode_frame_color(frames[-1])
                        meta = (msg.get("video_frame_meta") or [{}])[-1]
                        record = {
                            **decoded,
                            "source": meta.get("source"),
                            "source_id": meta.get("source_id"),
                            "label": meta.get("label"),
                            "captured_at_ms": meta.get("captured_at_ms"),
                            "visual_epoch": meta.get("visual_epoch"),
                            "frame_seq": meta.get("frame_seq"),
                            "diff_score": meta.get("diff_score"),
                            "active_sources": meta.get("active_sources"),
                        }
                        state["last_cached_frame"] = record
                        state["received_frames"].append(record)
                elif kind == "input_video_buffer.clear":
                    state["last_cached_frame"] = None
                    state["clear_events"].append({
                        "via": "explicit_clear",
                        "source": msg.get("source"),
                        "visual_epoch": msg.get("visual_epoch"),
                        "reason": msg.get("reason"),
                    })
                elif kind == "response.create":
                    meta = (msg.get("response") or {}).get("metadata") or {}
                    state["visual_triggers"].append({
                        "metadata": meta,
                        "cached_frame": state["last_cached_frame"],
                    })
                    state["sequence"] += 1
                    resp_id = f"visual-{state['sequence']}"
                    cached = state["last_cached_frame"]
                    label = cached["color"] if cached else "none"
                    await _send_reply(
                        ws,
                        resp_id,
                        f"看到画面变化：{label}。",
                        metadata=meta,
                    )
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
    async def stimulus_late_stale(request: Request):
        body = await request.json()
        stale_epoch = int(body.get("visual_epoch", 1))
        if len(state["sockets"]) != 1:
            raise HTTPException(409, "no single active socket")
        ws = next(iter(state["sockets"]))
        state["sequence"] += 1
        resp_id = f"stale-visual-{state['sequence']}"
        await _send_reply(
            ws,
            resp_id,
            "这是停止共享前的旧画面描述。",
            metadata={"trigger": "visual_change", "visual_epoch": stale_epoch},
        )
        return {"response_id": resp_id, "last_cached_frame": state["last_cached_frame"]}

    @app.post("/stimulus/post_stop_question")
    async def stimulus_post_stop_question():
        if len(state["sockets"]) != 1:
            raise HTTPException(409, "no single active socket")
        ws = next(iter(state["sockets"]))
        state["sequence"] += 1
        resp_id = f"post-stop-{state['sequence']}"
        cached = state["last_cached_frame"]
        transcript = "现在没有看到共享画面。" if cached is None else f"旧画面残留：{cached['color']}。"
        await _send_reply(ws, resp_id, transcript, metadata={"trigger": "user_question"})
        return {"response_id": resp_id, "cached_frame": cached}

    @app.get("/observations")
    async def observations():
        return {
            "input_audio": state["input_audio"],
            "received_frames": state["received_frames"],
            "clear_events": state["clear_events"],
            "visual_triggers": state["visual_triggers"],
            "interrupts": state["interrupts"],
            "played_by_response": state["played_by_response"],
            "last_cached_frame": state["last_cached_frame"],
            "closed": state["closed"],
        }

    return app


if __name__ == "__main__":
    port = int(os.getenv("STUDIO_VISUAL_FIXTURE_PORT", "18966"))
    uvicorn.run(build_app(), host="127.0.0.1", port=port, log_level="warning")
