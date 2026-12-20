"""Optional channel extension for vetted platform activities. No arbitrary URL, HTML or tool input."""

from collections.abc import Callable
from typing import Literal, Protocol, runtime_checkable

from pydantic import Field, StrictBool

from .channel_plugins import ChannelPlugin
from .models import StrictModel


class CampaignOffer(StrictModel):
    key: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")
    revision: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")
    account_id: str = Field(min_length=1)
    # Only audited, non-personal titles may cross the channel boundary.
    title: str = Field(min_length=1, max_length=100, pattern=r"^[^/:?#@\\\r\n]+$")
    expires_at: float | None = Field(gt=0, allow_inf_nan=False)
    access: Literal["unverified", "free", "paid", "disclosure", "new_grant"] = "unverified"
    authorized: StrictBool = False
    transport: Literal["api", "browser", "unavailable"] = "unavailable"
    public_reflection: StrictBool = False


class CampaignReceipt(StrictModel):
    status: Literal["confirmed", "uncertain", "rejected"]
    receipt_id: str = Field(default="", pattern=r"^[a-zA-Z0-9_-]{0,120}$")


@runtime_checkable
class CampaignChannel(ChannelPlugin, Protocol):
    """Channel owns evidence, fresh grant verification and the one permitted interaction."""

    async def campaign_offers(self, account_id: str) -> list[CampaignOffer]: ...
    async def participate(self, offer: CampaignOffer, *, before_send: Callable[[], None]) -> CampaignReceipt: ...
    async def reconcile_campaign(self, offer: CampaignOffer) -> CampaignReceipt: ...
