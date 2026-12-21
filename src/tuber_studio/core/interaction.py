"""Cross-channel interaction contracts. Policy and state belong to Persona."""

from typing import Literal

from .models import StrictModel

Action = Literal["reply", "like", "dislike", "meme", "reply_meme", "silence"]


class Outcome(StrictModel):
    id: str
    action: Action
    reason: str
    duplicate: bool = False
    pending: bool = False
    reopened: bool = False


class InteractionRecord(StrictModel):
    channel: str
    action: Action
    reason: str
    pending: bool
    reopened: bool
    at: float
