"""Route verified microphone turns to Chats, and read back the same task card."""

import asyncio
import logging
import re
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx
from fastapi import HTTPException
from pydantic import Field

from ...core.identity import without_model_identity
from ...core.models import StrictModel
from ...core.store import dump
from ...infra.inference.http_api import InferenceQueueBusy
from ...infra.inference.omni_speech import sentences
from ...persona.interaction import Interaction
from ..owner_model import generate_owner_command, routing_client, text_generation_slot
from ..tasks.delegation import function
from .origin import CallOrigin, VoiceOrigin, verify_call, verify_origin


class Utterance(StrictModel):
    origin: VoiceOrigin
    confirmation: str | None = Field(default=None, min_length=1, max_length=2000)


class Readback(StrictModel):
    call: CallOrigin
    revision: int = Field(strict=True, ge=1)


class VoicePlan(StrictModel):
    action: Literal["conversation", "delegate", "revise", "cancel"]
    quote: str = Field(default="", max_length=2000)
    task_id: UUID | None = None


VOICE_ROUTING = (
    "判断当前这句来话是否明确交给后台处理一项工作。只作分流。"
    "原话里的「我」是说话人，「你」是助手。由对方明确交给你去做时才交办。"
    "对方说自己要去做、把结果发给听者、或者复述他人的吩咐，属于 conversation。"
    "普通接话、事实问答、讨论、转述、否定和假设归 conversation。"
    "要求接下来查找并交付资料、制作成果或稍后执行具体工作，可以交办。"
    "新交办选 delegate，目标和交付动作都须明确。改口选 revise，停止选 cancel，这两类都须指向本次通话里的唯一任务。"
    "quote 原样摘录能确定受托方和工作目标的连续原话。任务列表仅用于识别改口和取消。"
)


log = logging.getLogger("uvicorn.error").getChild("private_call")


async def classify(binding, words: str, tasks: list[dict]) -> VoicePlan:
    """Classify a signed voice utterance via unified background router."""
    packet = {"utterance": words, "call_tasks": tasks}
    runtime = binding.runtime
    client = routing_client(runtime)
    if client is None:
        return await generate_owner_command(runtime, VOICE_ROUTING, packet, VoicePlan, max_tokens=192)
    quote = {"type": "string", "minLength": 2, "maxLength": 2000}

    def voice_tool(name, description, properties):
        schema = {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        }
        return function(name, description, schema)

    menu = [
        voice_tool("conversation", "继续当前语音对话。", {}),
        voice_tool("delegate", "对方明确交办新工作并说明目标。", {"quote": quote}),
    ]
    if tasks:
        target = {"quote": quote, "task_id": {"type": "string", "enum": [item["id"] for item in tasks]}}
        menu.extend([
            voice_tool("revise", "对方明确修改指定交办的要求。", target),
            voice_tool("cancel", "对方明确停止指定交办。", target),
        ])
    slot = getattr(runtime, "chat_routing_generation", None)
    slot_ctx = slot() if callable(slot) else text_generation_slot(runtime)
    async with slot_ctx:
        with without_model_identity():
            reply = await client(
                input=[
                    {"role": "system", "content": VOICE_ROUTING},
                    {"role": "user", "content": dump(packet)},
                ],
                tools=menu,
                tool_choice="required",
                parallel_tool_calls=False,
                max_output_tokens=256,
                store=False,
                thinking=False,
                temperature=0.0,
            )
    if len(reply.calls) != 1:
        raise ValueError("expected one voice route")
    call, = reply.calls
    if call.name not in {item["name"] for item in menu}:
        raise ValueError("unknown voice route")
    return VoicePlan.model_validate(call.arguments | {"action": call.name})


def _call_scope(runtime, call):
    key = runtime.settings.provider_key("omni")
    if not key:
        raise HTTPException(409, "通话授权已变化，请重新开始通话")
    grant = runtime.tasks.scope()
    verify_call(call, key, grant)
    return key, grant


async def process_call_utterance(runtime, handoff, data: Utterance):
    """Route a verified private-call microphone turn into operator chat tasks."""
    origin = data.origin
    key, grant = _call_scope(runtime, origin)
    verify_origin(origin, key, grant, for_routing=data.confirmation is None)
    request_id = uuid5(NAMESPACE_URL, f"studio.private-call/{origin.ticket_hash}/{origin.capture_id}")
    source = {"id": origin.ticket_hash, "utterance": origin.capture_id}
    if handoff is None:
        raise HTTPException(503, "当前未连接私有任务卡，仍可正常通话。")
    if saved := handoff.receipt(request_id, source, grant):
        return saved
    words = origin.machine_text
    task = None
    if data.confirmation is None:
        candidates = handoff.tasks(origin, grant)[-4:]
        # Only verified transcripts participate. This governs the Studio's follow-up lane.
        # Native duplex audio remains controlled by the realtime provider.
        turn = dict(channel="voice", account=grant[0], character=grant[1], thread=origin.ticket_hash,
                    actor=runtime.tasks.identity.principal, event=origin.capture_id, text=words,
                    pending=any(item["status"] in ("queued", "running", "waiting", "needs_input",
                                                   "awaiting_approval", "scheduled") for item in candidates))
        service = Interaction(runtime.store)
        if service.should_listen(**turn):
            service.decide(**turn, proposed="silence")
            return {"turn_id": None}
        packet = [{key: item[key] for key in ("id", "goal", "status")} for item in candidates]
        try:
            async with asyncio.timeout(35):
                plan = await classify(handoff, words, packet)
        except (ValueError, TimeoutError, httpx.HTTPError, HTTPException, InferenceQueueBusy) as error:
            log.info("Voice routing unavailable: %s", type(error).__name__)
            raise HTTPException(503, "暂时无法识别语音交办，可在通话转写中交办。") from error
        if _call_scope(runtime, origin) != (key, grant):
            raise HTTPException(409, "通话授权已变化，请重新开始通话")
        if plan.action == "conversation" or not plan.quote.strip() or plan.quote not in words:
            service.decide(**turn, proposed="silence")
            return {"turn_id": None}
        if plan.action != "delegate":
            task = next((item for item in candidates if item["id"] == str(plan.task_id)), None)
            if task is None:
                return {"turn_id": None}
        action = {"delegate": "agent_task", "revise": "steer_task", "cancel": "cancel_task"}[plan.action]
    else:
        words = data.confirmation.strip()
        if not words:
            raise HTTPException(422, "请填写要交办的原话。")
        action = "agent_task"
    if saved := handoff.receipt(request_id, source, grant):
        return saved
    await handoff.submit(request_id, words, source, grant, action, task)
    return handoff.receipt(request_id, source, grant)


def list_call_work_status(runtime, handoff, call: CallOrigin):
    """Return active task views created inside the verified call scope."""
    _, grant = _call_scope(runtime, call)
    if handoff is None:
        return {"tasks": []}
    fields = ("id", "goal", "revision", "status", "message", "updated")
    return {
        "tasks": [
            {key: view[key] for key in fields}
            for task in handoff.tasks(call, grant)
            if (view := runtime.tasks.view(task))
        ]
    }


async def synthesize_call_readback(runtime, handoff, task_id: UUID, data: Readback):
    """Synthesize a concise spoken summary for a completed call-scoped task."""
    def current():
        _, grant = _call_scope(runtime, data.call)
        if handoff is None:
            raise HTTPException(409, "当前未连接私有任务卡")
        task = next(
            (item for item in handoff.tasks(data.call, grant) if item["id"] == str(task_id)),
            None,
        )
        if task is None or task["revision"] != data.revision or task["status"] != "completed":
            raise HTTPException(409, "交办结果已更新")
        return runtime.tasks.view(task)

    view = current()
    if view["status"] != "completed" or not view["message"]:
        raise HTTPException(409, "当前没有可朗读的结果")
    # Read the first actionable paragraph while the full delivery stays in Chats.
    block = view["message"].partition("\n\n")[0]
    body = re.sub(r"\[([^\]]+)\]\(https?://[^)]+\)|https?://\S+", lambda match: match[1] or "", block)
    bullet = next((line[2:].strip() for line in body.splitlines() if line.startswith("- ")), "")
    plain = re.sub(r"(?m)^\s*(?:#{1,6}|[-*])\s+|[\\`*]", "", bullet or body).strip()
    parts = [part.strip() for part in sentences(plain)]
    text = next((part for part in parts if part.endswith(("。", "！", "？", ".", "!", "?"))), "")
    text = text or (parts[0] if parts else "交办已完成，结果已经发到对话里。")
    if len(text) > 120:
        text = text[:120].rstrip() + "。"
    try:
        audio = await runtime.voices.synthesize_live(text, runtime.character["voice_profile"])
    except (OSError, ValueError, TimeoutError, httpx.HTTPError, InferenceQueueBusy) as error:
        log.info("Call readback unavailable: %s", type(error).__name__)
        raise HTTPException(503, "结果暂时无法朗读") from error
    latest = current()
    if latest["status"] != view["status"] or latest["message"] != view["message"]:
        raise HTTPException(409, "交办结果已更新")
    return audio.path
