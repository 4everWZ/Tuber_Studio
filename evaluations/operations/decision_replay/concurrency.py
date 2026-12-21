"""Concurrent chat + voice + background decision queue impact probe using real OperationTurns."""

from __future__ import annotations

import asyncio
import math
import statistics
import time
from typing import Any

from tuber_studio.core.config import chat_profile, operation_profile
from tuber_studio.infra.inference.api_providers import APIProvider
from tuber_studio.infra.inference.http_api import InferenceQueueBusy
from tuber_studio.operations.kernel.turns import OperationTurns


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(pct * len(ordered)) - 1))
    return round(ordered[idx], 2)


def _lane_summary(latencies_ms: list[float], queue_ms: list[float], busy_retries: int = 0) -> dict[str, Any]:
    if not latencies_ms:
        return {
            "requests": 0,
            "p50_ms": None,
            "p95_ms": None,
            "max_queue_ms": None,
            "mean_queue_ms": None,
            "busy_429_count": busy_retries,
            "note": "无样本",
        }
    return {
        "requests": len(latencies_ms),
        "p50_ms": round(statistics.median(latencies_ms), 2),
        "p95_ms": _percentile(latencies_ms, 0.95),
        "max_queue_ms": round(max(queue_ms), 2) if queue_ms else 0.0,
        "mean_queue_ms": round(sum(queue_ms) / len(queue_ms), 2) if queue_ms else 0.0,
        "busy_429_count": busy_retries,
        "note": None,
    }


async def _run_synthetic_topology(
    *,
    name: str,
    chat_service_s: float,
    voice_service_s: float,
    decision_service_s: float,
    shared_gpu_penalty: float,
    separate_decision_slot: bool,
    chat_count: int = 6,
    voice_count: int = 6,
    decision_count: int = 12,
) -> dict[str, Any]:
    """Exercise real OperationTurns lane scheduling under concurrent chat + voice + decision load."""
    lock = asyncio.Lock()
    voice_active = False
    turns = OperationTurns(lock, blocked=lambda: False)
    decision_lock = asyncio.Lock() if separate_decision_slot else None

    chat_lat: list[float] = []
    chat_q: list[float] = []
    voice_lat: list[float] = []
    voice_q: list[float] = []
    dec_lat: list[float] = []
    dec_q: list[float] = []

    async def run_chat(idx: int) -> None:
        await asyncio.sleep(idx * 0.014)
        t0 = time.perf_counter()
        ticket = await turns.acquire("chat")
        try:
            q_ms = (time.perf_counter() - t0) * 1000.0
            turns.started(ticket)
            penalty = shared_gpu_penalty if voice_active else 1.0
            await asyncio.sleep(chat_service_s * penalty)
            chat_q.append(q_ms)
            chat_lat.append((time.perf_counter() - t0) * 1000.0)
        finally:
            turns.release(ticket)

    async def run_voice(idx: int) -> None:
        nonlocal voice_active
        await asyncio.sleep(idx * 0.015 + 0.004)
        t0 = time.perf_counter()
        ticket = await turns.acquire("priority")
        try:
            q_ms = (time.perf_counter() - t0) * 1000.0
            turns.started(ticket)
            voice_active = True
            try:
                await asyncio.sleep(voice_service_s * shared_gpu_penalty)
            finally:
                voice_active = False
            voice_q.append(q_ms)
            voice_lat.append((time.perf_counter() - t0) * 1000.0)
        finally:
            turns.release(ticket)

    async def run_decision(idx: int) -> None:
        await asyncio.sleep(idx * 0.008)
        t0 = time.perf_counter()
        if decision_lock is not None:
            async with decision_lock:
                q_ms = (time.perf_counter() - t0) * 1000.0
                await asyncio.sleep(decision_service_s * shared_gpu_penalty)
                dec_q.append(q_ms)
                dec_lat.append((time.perf_counter() - t0) * 1000.0)
        else:
            ticket = await turns.acquire("background")
            try:
                q_ms = (time.perf_counter() - t0) * 1000.0
                turns.started(ticket)
                await asyncio.sleep(decision_service_s * shared_gpu_penalty)
                dec_q.append(q_ms)
                dec_lat.append((time.perf_counter() - t0) * 1000.0)
            finally:
                turns.release(ticket)

    await asyncio.gather(
        *(run_chat(i) for i in range(chat_count)),
        *(run_voice(i) for i in range(voice_count)),
        *(run_decision(i) for i in range(decision_count)),
    )
    return {
        "topology": name,
        "scheduler": "tuber_studio.operations.kernel.turns.OperationTurns",
        "chat": _lane_summary(chat_lat, chat_q),
        "voice": _lane_summary(voice_lat, voice_q),
        "decision": _lane_summary(dec_lat, dec_q),
        "scheduler_stats": {
            lane: {
                "calls": stat["calls"],
                "max_queue_ms": round(stat["max_queue_seconds"] * 1000.0, 2),
            }
            for lane, stat in turns.stats.items()
        },
    }


async def run_synthetic_concurrency_probe() -> dict[str, Any]:
    """Compare single shared primary slot vs extra lightweight model under concurrent chat & voice load."""
    baseline = await _run_synthetic_topology(
        name="baseline_primary_shared_slot",
        chat_service_s=0.018,
        voice_service_s=0.016,
        decision_service_s=0.022,
        shared_gpu_penalty=1.0,
        separate_decision_slot=False,
    )
    shared_gpu = await _run_synthetic_topology(
        name="extra_lightweight_shared_gpu",
        chat_service_s=0.018,
        voice_service_s=0.016,
        decision_service_s=0.008,
        shared_gpu_penalty=1.22,  # Models realistic co-resident memory/SM contention on one GPU
        separate_decision_slot=True,
    )
    chat_delta_p95 = round(
        (shared_gpu["chat"]["p95_ms"] or 0.0) - (baseline["chat"]["p95_ms"] or 0.0), 2
    )
    voice_delta_p95 = round(
        (shared_gpu["voice"]["p95_ms"] or 0.0) - (baseline["voice"]["p95_ms"] or 0.0), 2
    )
    dec_delta_p95 = round(
        (shared_gpu["decision"]["p95_ms"] or 0.0) - (baseline["decision"]["p95_ms"] or 0.0), 2
    )
    return {
        "execution_mode": "synthetic_local",
        "measured_on_device": False,
        "acceptable": False,  # Synthetic probe cannot certify real workstation GPU headroom
        "reason": "local_synthetic_queue_probe_only",
        "baseline": baseline,
        "with_lightweight_model": shared_gpu,
        "deltas_ms": {
            "chat_p95_delta_ms": chat_delta_p95,
            "voice_p95_delta_ms": voice_delta_p95,
            "decision_p95_delta_ms": dec_delta_p95,
        },
        "vram_headroom_mb": None,
        "note": "基于真实 OperationTurns 调度器与合成延迟的本地排队对照；未测实机显存与真实并发推理争用。",
    }


async def run_live_concurrency_probe(
    *,
    base_url: str,
    api_key: str | None,
    primary_model: str,
    lightweight_model: str,
    voice_model: str | None = None,
    requests_per_lane: int = 3,
    max_chat_p95_regression_ms: float = 500.0,
    max_voice_p95_regression_ms: float = 500.0,
) -> dict[str, Any]:
    """Send bounded synthetic concurrent chat + voice/live + decision requests to a live gateway."""
    chat_cfg = chat_profile(
        {
            "kind": "openai_compatible",
            "base_url": base_url,
            "model": primary_model,
            "responses_model": primary_model,
            "context_source": "model_card",
            "structured_output": "json_schema",
            "prompt_token_endpoint": True,
            "enable_thinking": False,
            "temperature": 0.1,
        }
    )
    voice_alias = voice_model or primary_model
    voice_cfg = chat_cfg | {"model": voice_alias}
    dec_cfg = operation_profile(chat_cfg | {"model": lightweight_model, "responses_model": lightweight_model})

    chat_provider = APIProvider(chat_cfg, api_key=api_key)
    voice_provider = APIProvider(voice_cfg, api_key=api_key)
    dec_provider = APIProvider(dec_cfg, api_key=api_key, background=True)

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
            t0 = time.perf_counter()
            try:
                await dec_provider.generate_json(probe_msg, dec_schema, max_tokens=32, enable_thinking=False)
                dec_lat.append((time.perf_counter() - t0) * 1000.0)
            except InferenceQueueBusy:
                busy_counts["decision"] += 1

        tasks = [call_chat() for _ in range(requests_per_lane)] + [call_voice() for _ in range(requests_per_lane)]
        if include_lightweight:
            tasks.extend(call_dec() for _ in range(requests_per_lane * 2))
        await asyncio.gather(*tasks)
        return {
            "chat": _lane_summary(chat_lat, [], busy_counts["chat"]),
            "voice": _lane_summary(voice_lat, [], busy_counts["voice"]),
            "decision": _lane_summary(dec_lat, [], busy_counts["decision"]),
        }

    try:
        baseline = await measure_pass(include_lightweight=False)
        with_light = await measure_pass(include_lightweight=True)
    finally:
        await chat_provider.close()
        await voice_provider.close()
        await dec_provider.close()

    chat_delta = round((with_light["chat"]["p95_ms"] or 0.0) - (baseline["chat"]["p95_ms"] or 0.0), 2)
    voice_delta = round((with_light["voice"]["p95_ms"] or 0.0) - (baseline["voice"]["p95_ms"] or 0.0), 2)
    any_busy = (
        with_light["chat"]["busy_429_count"] > 0
        or with_light["voice"]["busy_429_count"] > 0
    )
    acceptable = (
        not any_busy
        and chat_delta <= max_chat_p95_regression_ms
        and voice_delta <= max_voice_p95_regression_ms
    )
    reason = "acceptable_live_queue_impact" if acceptable else (
        "gateway_busy_429_on_foreground" if any_busy else "foreground_p95_regression_exceeded"
    )
    return {
        "execution_mode": "live_gateway",
        "measured_on_device": True,
        "acceptable": acceptable,
        "reason": reason,
        "baseline": baseline,
        "with_lightweight_model": with_light,
        "deltas_ms": {
            "chat_p95_delta_ms": chat_delta,
            "voice_p95_delta_ms": voice_delta,
        },
        "note": None,
    }
