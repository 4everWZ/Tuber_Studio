"""Adapt ordinary audience speech. Activated effects and game results are separate obligations."""

from ...core.models import LiveSkipDecision
from ...persona.interaction import Interaction
from ...persona.memory.live_receipts import HANDOFF_PLATFORM
from .poll_director import POLL_CUE_PLATFORM


def _ordinary(event):
    meta = event.get("metadata") or {}
    return (
        event.get("type") == "chat"
        # A verified operator handoff is already deduplicated by its event and job.
        # Regenerating its unplayed text after a revocation is not a second audience turn.
        and event.get("platform") not in {HANDOFF_PLATFORM, POLL_CUE_PLATFORM, "game_delta", "live_interrupt"}
        and not event.get("gift_context")
        and not event.get("live_outcome")
        and not meta.get("plugin_outcomes")
        and not meta.get("_live_entry_welcome")
    )


def _scope(live, character, event):
    meta = event.get("metadata") or {}
    return dict(
        channel="live",
        character=character["id"],
        account=meta.get("_live_account") or event.get("account_id") or "",
        thread=(live.session_id, event.get("platform"), event.get("room_id")),
        actor=event.get("platform_user_id") or event["event_id"],
        text=event.get("text", ""),
        event=event["event_id"],
    )


def audience_context(live, character, event):
    if not _ordinary(event) or not getattr(live, "store", None) or not event.get("event_id"):
        return {}
    return Interaction(live.store).context(**_scope(live, character, event))


def audience_reply(live, character, event, reply):
    if not _ordinary(event) or getattr(reply, "plugin_intent", None):
        return reply
    skipped = getattr(reply, "skip", False)
    outcome = Interaction(live.store).decide(
        **_scope(live, character, event),
        proposed="silence" if skipped else "reply",
        reply=getattr(reply, "spoken_text", ""),
        defer=True,
        signals=getattr(reply, "interaction", None),
    )
    if not skipped and outcome.action == "silence":
        return LiveSkipDecision(reason=outcome.reason)
    return reply


def confirm_audience_reply(live, character, event):
    if _ordinary(event):
        service = Interaction(live.store)
        service.confirm(service.event_id(**_scope(live, character, event)))
