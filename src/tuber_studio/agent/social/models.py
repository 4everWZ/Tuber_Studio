"""The public workbench projection contains neither transport sessions nor memory text."""

from typing import Annotated, Literal

from pydantic import Field, StrictBool, StringConstraints

from ...core.models import StrictModel
from ...core.social import Scope, SocialProfile

Key = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]


class SocialAccess(StrictModel):
    capabilities: list[str] = Field(default_factory=list)
    mode: Literal["manual", "draft", "auto"] = "manual"
    owner_commands: StrictBool = False


class SocialPolicy(StrictModel):
    channels: dict[str, SocialAccess] = Field(default_factory=dict)


class Update(StrictModel):
    revision: Key
    policy: SocialPolicy


class LoginRequest(StrictModel):
    fields: dict[str, str] = Field(default_factory=dict, max_length=24)


class SocialAccount(StrictModel):
    profile: SocialProfile
    state: Literal["connected", "offline", "pending", "revoked"]
    account_id: str
    name: str
    capabilities: list[str]
    qr_image: str
    reason: str
    enabled: bool
    last_sync: float
    callback_path: str
    owner_uid: str


class SocialConversation(StrictModel):
    id: str
    channel: str
    scope: Scope
    peer: str
    name: str
    last_text: str
    updated_at: float
    state: str
    muted: bool
    left: bool
    owner: bool
    person_id: str


class SocialOverview(StrictModel):
    channels: list[SocialAccount]
    conversations: list[SocialConversation]
    character: str
    policy: SocialPolicy
    revision: str


class ShareMessage(StrictModel):
    enabled: StrictBool
    revision: Key


class SocialMessage(StrictModel):
    shareable: bool
    shared: bool
    share_targets: list[str]
    sharing_revision: str
    id: str
    direction: Literal["in", "out"]
    sender: str
    name: str
    text: str
    at: float
    mentioned: bool
    forwarded: bool
    quote: str
    state: str
    reason: str
    receipt: str
    reply_to: str


class SocialThread(StrictModel):
    conversation: SocialConversation
    messages: list[SocialMessage]
    relationship: str


class OpenThread(StrictModel):
    peer: Key
    scope: Scope


class Mute(StrictModel):
    muted: StrictBool


class Link(StrictModel):
    other_id: Key


class Challenge(StrictModel):
    code: str
    expires_at: float


class Draft(StrictModel):
    message_id: Key


class Outreach(StrictModel):
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
    request_id: Key


class Send(StrictModel):
    request_id: Key
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
    reply_to: str = ""
    draft_id: str = ""
    quote: StrictBool = False
    mention: str = ""


class Decision(StrictModel):
    action: Literal["reply", "silence"]
    text: str = Field(default="", max_length=4000)
    reason: str = Field(default="", max_length=300)
