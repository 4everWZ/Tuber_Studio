"""Concurrent chat + voice + background decision queue probe using OperationTurns & canonical profiles."""

from __future__ import annotations

import asyncio
import json
import math
import statistics
import time
from typing import Any

from tuber_studio.core.config import ROOT, chat_profile, omni_base, operation_profile
from tuber_studio.infra.inference.api_providers import APIProvider
from tuber_studio.infra.inference.http_api import InferenceQueueBusy
from tuber_studio.operations.kernel.turns import OperationTurns


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(pct * len(ordered)) - 1))
    return round(ordered[idx], 2)


def _lane_summary(latencies_ms: list[float], busy_retries: int = 0) -> dict[str, Any]:
    if not latencies_ms:
        return {
            "requests": 0,
            "p50_ms": None,
            "p95_ms": None,
            "busy_429_count": busy_retries,
            "measured": False,
            "note": "无样本",
        }
    return {
        "requests": len(latencies_ms),
        "p50_ms": round(statistics.median(latencies_ms), 2),
        "p95_ms": _percentile(latencies_ms, 0.95),
        "busy_429_count": busy_retries,
        "measured": True,
        "note": None,
    }


async def run_fixture_concurrency_probe() -> dict[str, Any]:
    """Verify real OperationTurns lane scheduling without fabricating GPU latency or VRAM metrics."""
    lock = asyncio.Lock()
    turns = OperationTurns(lock, blocked=lambda: False)
    completion_order: list[str] = []

    async def run_lane(lane: str, count: int) -> None:
        for _ in range(count):
            ticket = await turns.acquire(lane)
            try:
                turns.started(ticket)
                completion_order.append(lane)
                await asyncio.sleep(0)
            finally:
                turns.release(ticket)

    await asyncio.gather(
        run_lane("chat", 3),
        run_lane("priority", 3),
        run_lane("background", 4),
    )
    return {
        "execution_mode": "fixture_pipeline",
        "measured_on_device": False,
        "acceptable": False,
        "reason": "fixture_pipeline_mode_no_live_concurrency",
        "scheduler": "tuber_studio.operations.kernel.turns.OperationTurns",
        "scheduler_calls": {lane: stat["calls"] for lane, stat in turns.stats.items()},
        "completed_events": len(completion_order),
        "baseline": {"status": "unmeasured_fixture", "note": "未测（夹具模式）"},
        "with_lightweight_model": {"status": "missing_model", "note": "未测（夹具模式）"},
        "vram_headroom_mb": None,
        "note": "夹具模式仅验证 OperationTurns 车道调度链路，不产出任何延迟或显存数值。",
    }


def _build_concurrency_profiles(
    *,
    gateway_url: str,
    primary_model: str,
    lightweight_model: str | None,
    voice_model: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    defaults = json.loads((ROOT / "config/studio.example.json").read_text(encoding="utf-8"))["omni"]
    omni_cfg = defaults | {
        "base_url": omni_base(gateway_url),
        "model": voice_model,
        "responses_model": primary_model,
    }
    chat_cfg = chat_profile(omni_cfg) | {"enable_thinking": False}
    voice_cfg = omni_cfg | {"enable_thinking": False}
    dec_cfg = (
        operation_profile(omni_cfg | {"responses_model": lightweight_model}) | {"enable_thinking": False}
        if lightweight_model
        else None
    )
    return chat_cfg, voice_cfg, dec_cfg


async def run_live_concurrency_probe(
    *,
    gateway_url: str,
    api_key: str | None,
    primary_model: str,
    lightweight_model: str | None = None,
    voice_model: str = "omni-default",
    requests_per_lane: int = 2,
    max_chat_p95_regression_ms: float = 500.0,
    max_voice_p95_regression_ms: float = 500.0,
) -> dict[str, Any]:
    """Run bounded synthetic concurrent chat + voice (+ lightweight if available) probes on live gateway."""
    chat_cfg, voice_cfg, dec_cfg = _build_concurrency_profiles(
        gateway_url=gateway_url,
        primary_model=primary_model,
        lightweight_model=lightweight_model,
        voice_model=voice_model,
    )
    chat_provider = APIProvider(chat_cfg, api_key=api_key)
    voice_provider = APIProvider(voice_cfg, api_key=api_key)
    dec_provider = APIProvider(dec_cfg, api_key=api_key, background=True) if dec_cfg else None

    probe_msg = [{"role": "user", "content": "只回复数字 1。"}]
    dec_schema = {
        "type": "object",
        "properties": {"action": {"type": "string", "enum": ["skip", "reply_public"]}},
        "required": ["action"],
        "additionalProperties": False,
    }

    async def measure_pass(*, include_lightweight: bool) -> dict[str, Any]:
        chat_lat: list[float] = []
        voice_lat: list[float] = []
        dec_lat: list[float] = []
        busy_counts = {"chat": 0, "voice": 0, "decision": 0}

        async def call_chat() -> None:
            t0 = time.perf_counter()
            try:
                await chat_provider.generate_text(probe_msg, max_tokens=16, enable_thinking=False)
                chat_lat.append((time.perf_counter() - t0) * 1000.0)
            except InferenceQueueBusy:
                busy_counts["chat"] += 1

        async def call_voice() -> None:
            t0 = time.perf_counter()
            try:
                await voice_provider.generate_text(probe_msg, max_tokens=16, enable_thinking=False)
                voice_lat.append((time.perf_counter() - t0) * 1000.0)
            except InferenceQueueBusy:
                busy_counts["voice"] += 1

        async def call_dec() -> None:
            assert dec_provider is not None
            t0 = time.perf_counter()
            try:
                await dec_provider.generate_json(probe_msg, dec_schema, max_tokens=32, enable_thinking=False)
                dec_lat.append((time.perf_counter() - t0) * 1000.0)
            except InferenceQueueBusy:
                busy_counts["decision"] += 1

        tasks = [call_chat() for _ in range(requests_per_lane)] + [call_voice() for _ in range(requests_per_lane)]
        if include_lightweight and dec_provider is not None:
            tasks.extend(call_dec() for _ in range(requests_per_lane * 2))
        await asyncio.gather(*tasks)
        return {
            "chat": _lane_summary(chat_lat, busy_counts["chat"]),
            "voice": _lane_summary(voice_lat, busy_counts["voice"]),
            "decision": _lane_summary(dec_lat, busy_counts["decision"]),
        }

    try:
        baseline = await measure_pass(include_lightweight=False)
        if dec_provider is None:
            return {
                "execution_mode": "live_gateway",
                "measured_on_device": True,
                "acceptable": False,
                "reason": "lightweight_model_unavailable_on_gateway",
                "baseline": baseline,
                "with_lightweight_model": {
                    "status": "missing_model",
                    "note": "独立轻量模型未在网关就绪，仅测得主模型基线，未执行额外轻量模型并发对照",
                },
                "deltas_ms": {"chat_p95_delta_ms": None, "voice_p95_delta_ms": None},
                "note": "仅运行基线；轻量模型未就绪，禁止给出并发可承受结论。",
            }
        with_light = await measure_pass(include_lightweight=True)
    finally:
        await chat_provider.close()
        await voice_provider.close()
        if dec_provider is not None:
            await dec_provider.close()

    chat_delta = round((with_light["chat"]["p95_ms"] or 0.0) - (baseline["chat"]["p95_ms"] or 0.0), 2)
    voice_delta = round((with_light["voice"]["p95_ms"] or 0.0) - (baseline["voice"]["p95_ms"] or 0.0), 2)
    any_busy = with_light["chat"]["busy_429_count"] > 0 or with_light["voice"]["busy_429_count"] > 0
    acceptable = (
        not any_busy
        and chat_delta <= max_chat_p95_regression_ms
        and voice_delta <= max_voice_p95_regression_ms
    )
    reason = (
        "acceptable_live_queue_impact"
        if acceptable
        else "gateway_busy_429_on_foreground"
        if any_busy
        else "foreground_p95_regression_exceeded"
    )
    return {
        "execution_mode": "live_gateway",
        "measured_on_device": True,
        "acceptable": acceptable,
        "reason": reason,
        "baseline": baseline,
        "with_lightweight_model": with_light,
        "deltas_ms": {"chat_p95_delta_ms": chat_delta, "voice_p95_delta_ms": voice_delta},
        "note": None,
    }
