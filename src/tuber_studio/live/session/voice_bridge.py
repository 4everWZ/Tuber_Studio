"""Live owner voice co-play and director bridge reusing Omni realtime duplex & ASR origin."""

from __future__ import annotations

import time
from typing import Any

from pydantic import Field

from ...core.identity import owner_address_label
from ...core.models import StrictModel, content_hash
from ...core.store import dump
from ...infra.inference.realtime_voice import (
    VoiceOriginError,
    browser_socket_origin,
    build_ticket_context,
    mint_ticket,
    private_service,
    verify_voice_origin,
)
from ...persona.control_specs import effective_scene_mode
from ...persona.runtime import PersonaPromptCompiler, normalize_scene_mode


class VoiceBridgeStartOptions(StrictModel):
    """Optional configuration payload when attaching the owner voice bridge."""

    temporary: bool = False
    topic: str = Field(default="", max_length=500)


class VoiceBridgeOrigin(StrictModel):
    """Signed Omni ASR origin envelope verifying owner live-room voice transcripts."""

    ticket_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    scope_signature: str = Field(pattern=r"^[a-f0-9]{64}$")
    machine_text: str = Field(min_length=1, max_length=2000)
    capture_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    samples: int = Field(strict=True, gt=0, le=240000)
    receipt: str = Field(pattern=r"^[a-f0-9]{64}$")
    transcript_receipt: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class VoiceBridgeUtterance(StrictModel):
    """Incoming owner voice transcript payload for live co-play/director bridge."""

    origin: VoiceBridgeOrigin
    speaker_name: str = Field(default="号主", min_length=1, max_length=60)


class LiveOwnerVoiceBridge:
    """Attaches an optional owner realtime voice duplex channel to an active live session."""

    DUPLEX_PATH = "/v1/realtime?duplex=1"
    ORIGIN_PROTOCOL = "omni.asr.v1"

    def __init__(self, session) -> None:
        self.session = session
        self.active: bool = False
        self.session_id: str | None = None
        self.ticket_hash: str | None = None
        self.call_scope: str | None = None
        self.started_at: float | None = None
        self.stopped_at: float | None = None
        self.utterance_count: int = 0
        self.last_utterance_at: float | None = None
        self._topic: str = ""
        self._temporary = False
        self._seen_captures: list[str] = []

    def _scope_token(self) -> tuple[str, str, int]:
        char = self.session.runtime.character
        return (
            str(self.session.session_id or ""),
            str(char["id"]),
            int(char.get("version") or 1),
        )

    def build_context_payload(self) -> dict[str, Any]:
        """Build dynamic non-secret WorldState + CognitiveBrief payload for realtime voice."""
        world_state = self.session.project_world_state(scene=getattr(self.session, "live_scene", None))
        brain = getattr(self.session, "cognitive_brain", None)
        brief_payload = brain.brief.to_prompt_payload() if brain is not None else {}
        char = self.session.runtime.character
        payload: dict[str, Any] = {
            "session_id": self.session.session_id,
            "character": self.session.store.display_name(char["id"]),
            "world_state": world_state,
            "cognitive_brief": brief_payload,
        }
        if self._topic:
            payload["topic"] = self._topic
        return payload

    async def start(
        self,
        *,
        request_origin: str = "",
        root_path: str = "",
        options: VoiceBridgeStartOptions | None = None,
    ) -> dict[str, Any]:
        """Mint an Omni duplex realtime ticket and attach owner voice bridge to the live room."""
        if self.session.state == "stopped" or not self.session.session_id:
            raise ValueError("请先启动直播会话后再开启连麦指挥桥")
        service = private_service(self.session.settings)
        if service is None:
            raise LookupError("尚未配置可用的 Omni 实时语音连接")
        origin, token = service
        scope = self._scope_token()
        ticket = await mint_ticket(origin, token, path="/v1/realtime")
        if self._scope_token() != scope or private_service(self.session.settings) != service:
            raise RuntimeError("直播场次、角色或 Omni 连接已变化，请重新开启语音桥")

        opts = options or VoiceBridgeStartOptions()
        voice_context = build_ticket_context(token, ticket, scope)
        socket_origin = browser_socket_origin(origin)
        socket_prefix = root_path.rstrip("/") if request_origin and socket_origin == request_origin else ""
        self._topic = "" if opts.temporary else opts.topic.strip()
        self._temporary = opts.temporary
        context_payload = self.build_context_payload()
        character = self.session.runtime.character
        persona_rt = getattr(self.session.runtime, "persona_runtime", None)
        compiler = getattr(persona_rt, "compiler", None) or PersonaPromptCompiler()
        affect_buf = getattr(persona_rt, "affect", None)
        store = getattr(self.session, "store", None)
        scene_key = normalize_scene_mode(effective_scene_mode(store), default="chat") if store is not None else "chat"
        affect_proj = (
            affect_buf.project_directive(f"live:{self.session_id or self.session.session_id}")
            if affect_buf is not None
            else None
        )
        owner_addr = (
            owner_address_label(character)
            if (character.get("owner_address") or character.get("bilibili_owner"))
            else None
        )
        instructions = "\n".join(
            [
                compiler.compile_voice_instructions(
                    character,
                    scene_key=scene_key,
                    tier="CLOSE",
                    channel="private_call",
                    affect_projection=affect_proj,
                    owner_address=owner_addr,
                ),
                "当前场景：号主的私有实时导播与同游通话。保持自然简洁口语配合。",
                "实时直播态势：" + dump(context_payload),
            ]
        )

        self.active = True
        self.session_id = self.session.session_id
        self.ticket_hash = voice_context["ticket_hash"]
        self.call_scope = content_hash(scope)
        self.started_at = time.time()
        self.stopped_at = None
        self._seen_captures.clear()

        return {
            "active": True,
            "socket": socket_origin + socket_prefix + self.DUPLEX_PATH,
            "ticket": ticket,
            "voice_context": voice_context,
            "call_scope": self.call_scope,
            "context_payload": context_payload,
            "instructions": instructions,
            "status": self.status(),
        }

    def detach(self):
        self.active = False
        self.stopped_at = time.time()
        self.ticket_hash = None
        self.call_scope = None
        self._topic = ""
        self._temporary = False
        self._seen_captures.clear()

    async def stop(self) -> dict[str, Any]:
        """Detach the live owner voice bridge and clear active ticket state."""
        self.detach()
        return self.status()

    async def ingest_utterance(
        self,
        origin_payload: VoiceBridgeOrigin | dict[str, Any],
        *,
        speaker_name: str = "号主",
    ) -> dict[str, Any]:
        """Verify `omni.asr.v1` transcript origin, preempt Fast Speech (P0), and update Slow Brain."""
        origin = (
            origin_payload
            if isinstance(origin_payload, VoiceBridgeOrigin)
            else VoiceBridgeOrigin.model_validate(origin_payload)
        )
        if not self.active or self.session.state == "stopped" or not self.session.session_id:
            raise ValueError("号主语音指挥桥未开启或直播未运行")
        key = self.session.settings.provider_key("omni")
        if not key:
            raise LookupError("尚未配置可用的 Omni 实时语音连接")
        if self.ticket_hash and origin.ticket_hash != self.ticket_hash:
            raise VoiceOriginError("语音票据与当前直播语音桥会话不匹配")

        verify_voice_origin(
            ticket_hash=origin.ticket_hash,
            scope_signature=origin.scope_signature,
            capture_id=origin.capture_id,
            samples=origin.samples,
            machine_text=origin.machine_text,
            receipt=origin.receipt,
            transcript_receipt=origin.transcript_receipt,
            key=key,
            scope=self._scope_token(),
            for_routing=True,
        )

        if origin.capture_id in self._seen_captures:
            return {
                "accepted": False,
                "duplicate": True,
                "capture_id": origin.capture_id,
                "utterance_count": self.utterance_count,
            }
        self._seen_captures.append(origin.capture_id)
        if len(self._seen_captures) > 256:
            self._seen_captures = self._seen_captures[-128:]

        self.session.last_owner_seen_at = time.monotonic()
        self.utterance_count += 1
        self.last_utterance_at = time.time()

        if not self._temporary:
            self.session.arbiter.push_cognitive_event({"kind": "owner_voice_activity"})
        interrupt_res = {"preempted": False, "job_id": None}
        if self.session.options().duplex_barge_in_enabled and self.session.state in {"live", "paused"}:
            interrupt_res = await self.session.arbiter.trigger_p0_interrupt(reason="号主实时语音指挥")

        return {
            "accepted": True,
            "duplicate": False,
            "capture_id": origin.capture_id,
            "utterance_count": self.utterance_count,
            **interrupt_res,
        }

    def status(self) -> dict[str, Any]:
        """Return current voice bridge attachment state and dynamic context metadata."""
        return {
            "active": self.active,
            "configured": private_service(self.session.settings) is not None,
            "session_id": self.session_id,
            "started_at": self.started_at,
            "stopped_at": self.stopped_at,
            "utterance_count": self.utterance_count,
            "last_utterance_at": self.last_utterance_at,
            "has_ticket": bool(self.ticket_hash),
            "call_scope": self.call_scope,
            "duplex_path": self.DUPLEX_PATH,
            "origin_protocol": self.ORIGIN_PROTOCOL,
            "context_payload": self.build_context_payload() if self.session.session_id else {},
        }


__all__ = [
    "LiveOwnerVoiceBridge",
    "VoiceBridgeOrigin",
    "VoiceBridgeStartOptions",
    "VoiceBridgeUtterance",
]
