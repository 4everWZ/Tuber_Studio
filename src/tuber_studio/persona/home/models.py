"""Metre-scale room manifest and private/public boundary types."""

from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field, StrictBool, model_validator

from ...core.models import StrictModel
from ..memory.fictional_life import calendar_opportunities

Purpose = Literal["live", "dynamic", "video"]
Turn = Literal[0, 90, 180, 270]


class HomeSocket(StrictModel):
    id: str
    label: str
    position: tuple[float, float, float]


SOCKETS = {
    entry.id: entry
    for entry in (
        HomeSocket(id="window", label="窗台", position=(-0.62, 1.05, -2.12)),
        HomeSocket(id="bedside", label="床头柜", position=(1.22, 0.67, -1.75)),
        HomeSocket(id="desk", label="书桌", position=(-1.22, 0.78, -1.32)),
        HomeSocket(id="shelf", label="矮书架", position=(-2.61, 0.92, 0.42)),
        HomeSocket(id="tea", label="茶几", position=(0.14, 0.43, 0.78)),
    )
}


class HomeAsset(StrictModel):
    id: str
    label: str
    size: tuple[float, float, float]
    sockets: list[str]
    light: bool = False
    source: str = "工坊内置 · 程序建模"
    version: str = "1"
    coordinates: str = "米 · Y 向上，Z 向前 · 底面中心"
    compatibility: str = "attic-v1"


ASSETS = {
    item.id: item
    for item in (
        HomeAsset(id="lamp", label="琥珀台灯", size=(0.34, 0.51, 0.34), sockets=list(SOCKETS), light=True),
        HomeAsset(id="plant", label="圆叶盆栽", size=(0.32, 0.43, 0.32), sockets=list(SOCKETS)),
        HomeAsset(id="radio", label="胡桃木收音机", size=(0.44, 0.25, 0.22), sockets=["shelf", "desk", "tea"]),
        HomeAsset(id="mug", label="蓝釉杯", size=(0.18, 0.15, 0.14), sockets=list(SOCKETS)),
    )
}


class HomeAtmosphere(StrictModel):
    period: Literal["day", "sunset", "night"]
    weather: Literal["clear", "rain", "snow"]
    holiday: str


def atmosphere(now, timezone):
    date = datetime.fromtimestamp(now, ZoneInfo(timezone))
    festivals = calendar_opportunities(date, timezone)
    period = "day" if 7 <= date.hour < 17 else "sunset" if date.hour in (6, 17, 18) else "night"
    # Decorative weather only. Never use a personal location or claim a real forecast.
    weather = "clear"
    if date.toordinal() % 4 == 0:
        weather = "snow" if date.month in (12, 1, 2) else "rain"
    return HomeAtmosphere(period=period, weather=weather, holiday=festivals[0]["title"] if festivals else "")


class HomePermission(StrictModel):
    purpose: Purpose
    donor: StrictBool = False
    story: StrictBool = False


class HomeObject(StrictModel):
    id: str
    asset: str
    slot: str
    turn: Turn
    lit: bool
    donor: str = ""
    story: str = ""


class HomeItem(HomeObject):
    protected: bool = True
    grants: list[HomePermission] = Field(default_factory=list)
    locked_until: float | None = None  # 0 = until explicitly released
    suggestion: str | None = None  # empty string = put away


class HomeRoom(StrictModel):
    character_id: str
    revision: int
    items: list[HomeItem]


class HomeScene(StrictModel):
    purpose: Purpose
    version: str
    setting: HomeAtmosphere
    items: list[HomeObject]
    sockets: list[HomeSocket]
    assets: list[HomeAsset]
    available: bool


class HomeView(HomeRoom):
    setting: HomeAtmosphere
    assets: list[HomeAsset]
    sockets: list[HomeSocket]
    character_name: str
    scope_token: str
    undo_revision: int | None
    recent: list[str]
    enabled: bool


class HomeAction(StrictModel):
    operation_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,96}$")
    expected_revision: int = Field(ge=0, strict=True)
    character_id: str = Field(min_length=1, max_length=100)
    scope_token: str = Field(min_length=1, max_length=128)
    kind: Literal["gift", "suggest", "place", "light", "lock", "unlock", "grant", "undo", "consider"]
    target: str = Field(default="", max_length=100)
    slot: str = Field(default="", max_length=32)
    turn: Turn = 0
    duration_minutes: int | None = Field(default=None, strict=True, ge=1, le=10080)
    story: str = Field(default="", max_length=240)
    grants: list[HomePermission] = Field(default_factory=list, max_length=3)

    @model_validator(mode="after")
    def check_shape(self):
        if self.kind != "gift" and self.story:
            raise ValueError("赠礼才能附带故事")
        if self.kind != "grant" and self.grants or len({g.purpose for g in self.grants}) != len(self.grants):
            raise ValueError("请逐用途核对授权")
        if self.kind != "lock" and self.duration_minutes is not None:
            raise ValueError("仅固定位置可指定期限")
        if self.kind in ("gift", "suggest", "place", "lock"):
            if self.slot and self.slot not in SOCKETS:
                raise ValueError("未知位置")
        elif self.slot or self.turn:
            raise ValueError("本操作不接受摆放参数")
        if self.kind in ("gift", "suggest") and self.turn:
            raise ValueError("建议只指定位置")
        return self


class HomeDecision(StrictModel):
    slot: str = Field(max_length=32)
    turn: Turn = 0
    remember: StrictBool = False


class HomeReceipt(StrictModel):
    operation_id: str
    revision: int
    item_id: str
    summary: str


class HomeTarget(StrictModel):
    id: str
    title: str
    revision: str


class HomeExport(StrictModel):
    purpose: Literal["dynamic", "video"]
    version: str = Field(pattern=r"^[0-9a-f]{64}$")
    lens: Literal["wide", "desk", "detail"]
    target: HomeTarget | None = None


class HomeExportResult(StrictModel):
    version: str
    filename: str
    png_base64: str | None = None
