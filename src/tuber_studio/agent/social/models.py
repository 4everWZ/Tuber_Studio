"""The public workbench projection contains neither transport sessions nor memory text."""

from typing import Annotated, Literal

from pydantic import Field, StrictBool, StringConstraints, model_validator

from ...core.inbound import InboundKind
from ...core.interaction import Action
from ...core.models import InteractionSignals, StrictModel
from ...core.social import SOCIAL_VOICE_SPEED, Scope, SocialProfile
from ...persona.assets.meme_selection import CurationChoice

Key = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]


class SocialAccess(StrictModel):
    capabilities: list[str] = Field(default_factory=list)
    mode: Literal["manual", "draft", "auto"] = "manual"
    owner_commands: StrictBool = False
    approval_confirmations: StrictBool = False
    proactive_media: StrictBool = False
    incoming_calls: StrictBool = False


class SocialPolicy(StrictModel):
    channels: dict[str, SocialAccess] = Field(default_factory=dict)
    preferred_contact_channel: str = Field(default="", max_length=64)
    studio_incoming_calls: StrictBool = False


class SocialOverrideValues(StrictModel):
    preferred_contact_channel: str | None = Field(default=None, max_length=64)
    studio_incoming_calls: StrictBool | None = None
    mode: Literal["manual", "draft"] | None = None
    owner_commands: StrictBool | None = None
    approval_confirmations: StrictBool | None = None
    proactive_media: StrictBool | None = None
    incoming_calls: StrictBool | None = None


class SocialTemporaryOverrideRequest(StrictModel):
    channel: str = Field(default="", max_length=64)
    overrides: SocialOverrideValues
    duration_minutes: int = Field(default=60, ge=1, le=1440)
    reason: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] = ""


class SocialPermissionOverride(StrictModel):
    id: str
    channel: str
    overrides: dict[str, object]
    reason: str = ""
    created_at: float
    expires_at: float


class ExternalApprovalDispatchRequest(StrictModel):
    channel: str = Field(default="", max_length=64)
    ttl_seconds: int = Field(default=600, ge=30, le=1800)


class ExternalApprovalDispatch(StrictModel):
    grant_id: str
    grant_kind: Literal["t1", "t2"] = "t1"
    request_id: str
    channel: str
    thread_id: str
    owner_uid: str
    delivery_method: Literal["inline_buttons", "reply_code"]
    delivery_state: Literal["verified", "accepted", "uncertain", "rejected"]
    preview_version: str
    expires_at: float
    state: Literal["pending", "consumed", "cancelled", "expired", "revoked"] = "pending"
    created_at: float = 0.0
    resolved_at: float | None = None
    resolution_reason: str = ""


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
    timeline_revision: str = ""
    last_source_kind: InboundKind | None = None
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
    effective_policy: SocialPolicy = Field(default_factory=SocialPolicy)
    overrides: list[SocialPermissionOverride] = Field(default_factory=list)
    revision: str


class ShareMessage(StrictModel):
    enabled: StrictBool
    revision: Key


class SocialMessage(StrictModel):
    has_submission: bool = False
    has_draft: bool = False
    topic_source: str = ""
    source_kind: InboundKind = InboundKind.UNKNOWN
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
    voice: bool = False
    duration_ms: int = 0
    mentioned: bool
    forwarded: bool
    quote: str
    state: str
    reason: str
    receipt: str
    reply_to: str
    meme_id: str = ""
    meme_url: str = ""


class SocialMeme(StrictModel):
    meme_id: str
    url: str
    mime: str
    label: str
    labels: dict


class SocialMediaOptions(StrictModel):
    can_send_voice: bool = False
    voice_speed: float = SOCIAL_VOICE_SPEED
    standalone: bool = False
    bundled: bool = False
    mimes: list[str] = Field(default_factory=list)
    candidates: list[SocialMeme] = Field(default_factory=list)


class SocialThread(StrictModel):
    before: str = ""
    after: str = ""
    topic: str = ""
    originals: list[SocialMessage] = Field(default_factory=list)
    conversation: SocialConversation
    messages: list[SocialMessage]
    relationship: str
    media: SocialMediaOptions = Field(default_factory=SocialMediaOptions)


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


MemeId = Annotated[str, StringConstraints(strip_whitespace=True, max_length=256)]


class Send(StrictModel):
    request_id: Key
    text: Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)] = ""
    meme_id: MemeId = ""
    reply_to: str = ""
    draft_id: str = ""
    voice: StrictBool = False
    quote: StrictBool = False
    mention: str = ""

    @model_validator(mode="after")
    def check_content(self):
        if self.voice and (not self.text or self.meme_id or self.mention or self.quote):
            raise ValueError("请填写语音口播稿，不能附带图片、提及或引用")
        if not self.text and not self.meme_id:
            raise ValueError("请选择表情或填写正文")
        if self.meme_id and (self.mention or self.quote):
            raise ValueError("此处图片不能附带引用或提及")
        return self


class Decision(StrictModel):
    action: Action
    curation: CurationChoice = "auto"
    signals: InteractionSignals = Field(default_factory=InteractionSignals)
    meme_id: MemeId = ""
    text: str = Field(default="", max_length=4000)
    reason: str = Field(default="", max_length=300)
