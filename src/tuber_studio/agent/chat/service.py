"""Private operator conversation facade assembling L0-L3 chat modules."""

from contextlib import asynccontextmanager

from ...core.identity import without_model_identity
from ..heartbeat.owner_contact import (
    CommitmentCreate,
    get_cross_channel_owner_summary,
    register_owner_commitment,
)
from ..owner_model import generate_owner_command
from . import dispatcher as capability_dispatcher
from . import router as turn_router
from .context import ChatContext
from .models import (
    ChatIntent,
    ChatTurn,
    ControlConfirmation,
    DelegationBrief,
    DeliveryPacket,
    EventSelection,
    IdentityRead,
    LivePreferenceSelection,
    OpenedArtifact,
    PendingChat,
    TemporaryMessage,
    TurnRoute,
    VideoRange,
    VideoSelection,
    VoiceRoute,
    text_generation_slot,
)
from .transport import ChatTransport
from .voice_messages import (
    deliver_chat_voice_message,
    read_chat_voice_audio,
    resolve_arrangement_required_media,
)

__all__ = [
    "ChatContext",
    "ChatIntent",
    "ChatTransport",
    "ChatTurn",
    "ControlConfirmation",
    "DelegationBrief",
    "DeliveryPacket",
    "EventSelection",
    "IdentityRead",
    "LivePreferenceSelection",
    "OpenedArtifact",
    "OperatorChat",
    "PendingChat",
    "TemporaryMessage",
    "TurnRoute",
    "VideoRange",
    "VideoSelection",
    "VoiceRoute",
]


class OperatorChat:
    """Thin facade composing chat context (L2), capability dispatcher (L3) and transport (L1)."""

    def __init__(self, runtime, store, browsing, dynamics):
        self.context = ChatContext(runtime, store, browsing, dynamics)
        self.dispatcher = capability_dispatcher.CapabilityDispatcher(
            self.context,
            generation_slot=self._generation_slot,
            model_caller=self._model,
        )
        self.transport = ChatTransport(
            self.context,
            self.dispatcher,
            generation_slot=self._generation_slot,
            model_caller=self._model,
        )

    @property
    def runtime(self):
        return self.context.runtime

    @property
    def store(self):
        return self.context.store

    @property
    def browsing(self):
        return self.context.browsing

    @property
    def dynamics(self):
        return self.context.dynamics

    @property
    def private_owner(self):
        return self.context.private_owner

    @property
    def task_history(self):
        return self.context.task_history

    @property
    def lock(self):
        return self.context.lock

    @property
    def pending(self):
        return self.context.pending

    async def _model(self, *args, **kwargs):
        return await generate_owner_command(self.runtime, *args, **kwargs)

    @asynccontextmanager
    async def _generation_slot(self):
        async with text_generation_slot(self.runtime):
            # The call already has the private participants or a scoped tool packet.
            with without_model_identity():
                yield

    def _planning_client(self, provider):
        del provider
        return turn_router.routing_client(self.runtime)

    def _scope(self, character):
        return self.context.scope(character)

    def _account(self):
        return self.context.account()

    def _binding(self, char):
        return self.context.binding(char)

    def _check_scope(self, char, account, *, account_may_resolve=False):
        return self.context.check_scope(char, account, account_may_resolve=account_may_resolve)

    def _turn(self, request_id):
        return self.context.turn(request_id)

    def _conversation(self, char):
        return self.context.conversation(char)

    def _references(self, char):
        return self.context.references(char)

    def conversation_objects(self, char, account, turn_id=None):
        return self.context.conversation_objects(char, account, turn_id)

    def current_turn(self, request_id, *, read_only=False):
        return self.context.current_turn(request_id, read_only=read_only)

    def visible_turn(self, row):
        return self.context.visible_turn(row)

    def history(self, limit, before):
        return self.transport.history(limit, before)

    def sessions(self, limit: int = 20):
        return self.transport.sessions(limit)

    async def send(self, data, emit=None, *, call_origin=None, call_task=None):
        return await self.transport.send(
            data,
            emit,
            call_origin=call_origin,
            call_task=call_task,
            action_runner=self._action,
        )

    def stop_generation(self, request_id):
        return self.transport.stop_generation(request_id)

    async def stream(self, data):
        async for chunk in self.transport.stream(data):
            yield chunk

    async def clear(self):
        return await self.transport.clear()

    async def _action(self, intent, char, request_id, data, events, tasks, focus, task_context, *, call_origin=None,
                      persist_turn=None):
        return await self.dispatcher.execute(
            intent,
            char,
            request_id,
            data,
            events,
            tasks,
            focus,
            task_context,
            call_origin=call_origin,
            persist_turn=persist_turn,
        )

    async def confirm_control(self, request_id, action, confirmation):
        return await self.dispatcher.confirm_control(request_id, action, confirmation)

    async def refresh_confirmation(self, request_id):
        return await self.dispatcher.refresh_confirmation(request_id)

    async def confirm_control_batch(self, request_id, selected_op_ids, *, scope_override=None):
        return await self.dispatcher.confirm_control_batch(
            request_id, selected_op_ids, scope_override=scope_override,
        )

    async def undo_control_batch(self, batch_id):
        return await self.dispatcher.undo_control_batch(batch_id)

    def control_catalog(self):
        return self.dispatcher.control_catalog()

    def control_overrides(self, domain=None):
        return self.dispatcher.control_overrides(domain=domain)

    async def clear_control_overrides(self, domain):
        return await self.dispatcher.clear_control_overrides(domain)

    async def update_video(self, request_id, *, resume):
        return await self.dispatcher.update_video(request_id, resume=resume)

    def inspection_image(self, request_id):
        return self.dispatcher.inspection_image(request_id)

    def voice_audio(self, request_id: str):
        return read_chat_voice_audio(self.context, request_id)

    async def deliver_voice_message(self, **kwargs):
        kwargs.setdefault("notify_delivery", self.transport.notify_heartbeat_pulse)
        return await deliver_chat_voice_message(self.runtime, **kwargs)

    def video_activity(self, period):
        return self.context.video_activity(period)

    def register_commitment(
        self,
        *,
        title: str,
        summary: str = "",
        due_at: float | None = None,
        expires_at: float | None = None,
        followup_interval_seconds: float | None = None,
        max_reminders: int | None = None,
        stop_condition: str = "owner_confirmed",
        required_media: list[str] | None = None,
        origin_utterance_id: str = "",
        goal_id: str | None = None,
        task_id: str | None = None,
        dedup_key: str | None = None,
        now: float | None = None,
    ):
        """Register a durable cross-channel commitment originating from the current Chat session."""
        char = self.runtime.character
        requested = required_media[0] if required_media else None
        bound_media, _ = resolve_arrangement_required_media(
            f"{title} {summary}",
            requested_media=requested if requested in {"text", "voice", "call"} else None,
            runtime=self.runtime,
            now=now,
        )
        return register_owner_commitment(
            self.runtime,
            CommitmentCreate(
                account_id=self.context.account(),
                character_id=str(char.get("id") or ""),
                owner_id=str(self.context.private_owner or ""),
                title=title,
                summary=summary or title,
                origin_channel="chat",
                origin_session_id=str(self.context.conversation(char) or ""),
                origin_utterance_id=origin_utterance_id,
                goal_id=goal_id,
                task_id=task_id,
                dedup_key=dedup_key,
                due_at=due_at,
                expires_at=expires_at,
                followup_interval_seconds=followup_interval_seconds,
                max_reminders=max_reminders,
                stop_condition=stop_condition,
                required_media=bound_media,
            ),
            now=now,
        )

    def owner_contact_summary(self, *, limit: int = 8):
        """Return cross-channel approved commitment and task progress summary for the active owner."""
        char = self.runtime.character
        return get_cross_channel_owner_summary(
            self.runtime,
            account_id=self.context.account(),
            character_id=str(char.get("id") or ""),
            owner_id=str(self.context.private_owner or ""),
            limit=limit,
        )
