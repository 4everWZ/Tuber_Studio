"""Live session orchestrator package preserving LiveSession and public session constants."""

from .barrage import LiveSessionBarrageMixin, clean_barrage
from .cognitive_brain import CognitiveBrief, LiveCognitiveBrain, resolve_brain_scope
from .duplex_arbiter import (
    P0_INTERRUPT,
    P1_HIGH,
    P2_NORMAL,
    P3_PROACTIVE,
    DuplexArbiter,
)
from .handoff import LiveSessionHandoffMixin
from .runner import LiveSessionRunnerMixin
from .state import HANDOFF_PLATFORM, IDLE_AFTER, LiveSessionState
from .voice_bridge import (
    LiveOwnerVoiceBridge,
    VoiceBridgeOrigin,
    VoiceBridgeStartOptions,
    VoiceBridgeUtterance,
)


class LiveSession(
    LiveSessionState,
    LiveSessionRunnerMixin,
    LiveSessionBarrageMixin,
    LiveSessionHandoffMixin,
):
    pass


__all__ = [
    "CognitiveBrief",
    "DuplexArbiter",
    "HANDOFF_PLATFORM",
    "IDLE_AFTER",
    "LiveCognitiveBrain",
    "LiveOwnerVoiceBridge",
    "LiveSession",
    "P0_INTERRUPT",
    "P1_HIGH",
    "P2_NORMAL",
    "P3_PROACTIVE",
    "VoiceBridgeOrigin",
    "VoiceBridgeStartOptions",
    "VoiceBridgeUtterance",
    "clean_barrage",
    "resolve_brain_scope",
]
