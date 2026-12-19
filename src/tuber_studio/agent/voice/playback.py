"""Local player evidence for an active private call. The gateway signs inputs, not outputs."""

import time
from secrets import token_urlsafe

from fastapi import HTTPException
from pydantic import Field

from ...core.models import StrictModel, content_hash
from ...infra.inference.omni_speech import sentences
from ..tasks.history import history_preference
from .guard import MAX_ACTIVE_CALL_GUARDS, CallUse
from .origin import CallOrigin, verify_call


class PlaybackReceipt(StrictModel):
    guard: str = Field(min_length=1, max_length=128)
    call: CallOrigin
    epoch: int = Field(strict=True, ge=0)
    response_id: str = Field(min_length=1, max_length=256)
    item_id: str = Field(min_length=1, max_length=256)
    content_index: int = Field(strict=True, ge=0)
    segment: int = Field(strict=True, ge=0)
    end_ms: int = Field(strict=True, gt=0)
    played_ms: int = Field(strict=True, gt=0)
    transcript: str = Field(min_length=1, max_length=8192)


class PlaybackSessions:
    """Bind the exact ticket and instruction snapshot to a single live guard."""

    def __init__(self):
        self.pending = {}

    def issue(self, runtime, ticket):
        use = ticket.get("call_use")
        context = ticket.get("voice_context")
        if not use or not context:
            return
        identity = token_urlsafe(24)
        use["playback_id"] = identity
        while len(self.pending) >= MAX_ACTIVE_CALL_GUARDS:
            self.pending.pop(next(iter(self.pending)))
        self.pending[identity] = (
            CallUse.model_validate(use), context["ticket_hash"], history_preference(runtime)["history_revision"],
        )

    def bind(self, guard):
        identity = guard.use.playback_id
        if not identity:
            return  # Existing memory-watch clients cannot submit playback evidence.
        entry = self.pending.pop(identity, None)
        if not entry or guard.use != entry[0]:
            raise HTTPException(409, "通话票据已失效，请重新连接")
        guard.playback = PrivatePlayback(entry[1], entry[2])


class PrivatePlayback:
    def __init__(self, ticket_hash, revision):
        self.ticket_hash = ticket_hash
        self.history_revision = revision
        self.epoch = -1
        self.items = {}

    def confirm(self, guard, receipt):
        runtime = guard.runtime
        key = runtime.settings.provider_key("omni")
        if not key or receipt.call.ticket_hash != self.ticket_hash or guard.state() != "valid":
            raise HTTPException(409, "通话授权已变化，请重新连接")
        verify_call(receipt.call, key, guard.scope)
        if receipt.played_ms < receipt.end_ms:
            raise HTTPException(409, "语音尚未播完")
        lines = [line.strip() for line in sentences(receipt.transcript)]
        if not lines:
            raise HTTPException(422, "未收到可核对的语音转写")
        item = content_hash([receipt.epoch, receipt.response_id, receipt.item_id, receipt.content_index])
        confirmed = self.items.get(item, [])
        evidence = (receipt.end_ms, lines)
        if receipt.segment < len(confirmed):
            if confirmed[receipt.segment] != evidence:
                raise HTTPException(409, "同一段播放的转写或时码不一致")
            return {"sentences": lines, "duplicate": True}
        if (receipt.epoch < self.epoch or receipt.segment != len(confirmed)
                or confirmed and receipt.end_ms <= confirmed[-1][0]):
            raise HTTPException(409, "播放回执顺序或时码已失效")
        # Only this live session can recover the wording. Retain a content-free
        # receipt only when the owner's history preference still permits it.
        history = history_preference(runtime)
        if history["history_enabled"] and history["history_revision"] == self.history_revision:
            runtime.store.execute(
                "INSERT OR IGNORE INTO private_voice_playback VALUES (?,?,?,?,?,?,?)",
                (content_hash(guard.scope), self.ticket_hash, item, receipt.segment, receipt.end_ms,
                 len(lines), time.time()),
            )
        self.epoch = receipt.epoch
        self.items.setdefault(item, []).append(evidence)
        return {"sentences": lines, "duplicate": False}


def confirm_playback(guards, receipt):
    guard = guards.get(receipt.guard)
    if not guard or not guard.playback:
        raise HTTPException(409, "未找到活跃的通话")
    return guard.playback.confirm(guard, receipt)
