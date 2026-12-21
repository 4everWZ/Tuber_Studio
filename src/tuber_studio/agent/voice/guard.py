"""Notify an active call when its reusable private memory snapshot changes."""
import asyncio
from uuid import UUID

from pydantic import Field

from ...core.models import StrictModel, content_hash
from ...persona.memory.daily import MemoryChanged
from ..memory_organizer.use import MemoryUse, check_use, read_stamp
from ..tasks.history import history_preference
from .private_call import call_world


class TopicSource(StrictModel):
    turn_id: UUID
    history_revision: int
    topic_stamp: str | None = None
    shared_stamp: str | None = None


class CallUse(MemoryUse):
    playback_id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{32}$")
    topic_source: TopicSource | None = None
    world_stamp: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    call_id: str | None = Field(default=None, pattern=r"^call_[a-f0-9]{16}$")


def check_call_use(runtime, use, handoff=None):
    if use.ids or not (use.world_stamp or use.topic_source and use.topic_source.shared_stamp):
        check_use(runtime, use)
    elif read_stamp(runtime, []) != use.stamp:
        raise MemoryChanged("通话授权已变化")
    if use.world_stamp:
        _, _, _, current = call_world(runtime, runtime.character, runtime.tasks.scope()[0])
        if current != use.world_stamp:
            raise MemoryChanged("通话引用的关系、记忆或经历已变化，请重新连接")
    if use.call_id:
        manager = getattr(runtime, "private_call", None)
        if manager is not None:
            try:
                manager.verify_active_call(use.call_id)
            except Exception as exc:
                raise MemoryChanged("通话状态或授权已变化，请重新连接") from exc
    if source := use.topic_source:
        if handoff is None or history_preference(runtime)["history_revision"] != source.history_revision:
            raise MemoryChanged("私聊话题已失效")
        if source.topic_stamp or not source.shared_stamp:
            topic = handoff.inherited_topic(source.turn_id)
            if not topic or source.topic_stamp and content_hash(topic) != source.topic_stamp:
                raise MemoryChanged("私聊话题已失效")
        if source.shared_stamp and content_hash(handoff.task_facts(source.turn_id)) != source.shared_stamp:
            raise MemoryChanged("通话引用的工作台事实已变化")


class CallGuard:
    def __init__(self, runtime, use, handoff=None):
        self.runtime = runtime
        self.use = use
        self.scope = runtime.tasks.scope()
        self.wake = asyncio.Event()
        self.active = True
        self.playback = None
        self.handoff = handoff

    def state(self):
        if not self.active or self.runtime.tasks.scope() != self.scope:
            return "closed"
        try:
            check_call_use(self.runtime, self.use, self.handoff)
        except MemoryChanged:
            return "changed"
        return "valid"


MAX_ACTIVE_CALL_GUARDS = 32
