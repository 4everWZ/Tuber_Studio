"""Schema models, game catalog, and preset builders for live session rundowns."""

from __future__ import annotations

from typing import Any, Literal
from uuid import uuid4

from pydantic import Field, field_validator, model_validator

from ...core.models import StrictModel
from ..media import ObsLayoutId
from .overrides import SESSION_RUNDOWN_PRESET_DEFS

RundownSegmentKind = Literal[
    "chat",
    "draw_and_guess",
    "turtle_soup",
    "roast_radio",
    "song_party",
    "stardew_valley",
    "pvz",
]

GAME_CATALOG: list[dict[str, str]] = [
    {
        "kind": "draw_and_guess",
        "label": "你画我猜 2.0",
        "default_layout": "game",
        "description": "矢量画板 + 渐进提示 + 弹幕抢答",
    },
    {
        "kind": "turtle_soup",
        "label": "灵魂海龟汤",
        "default_layout": "game",
        "description": "悬疑/日常/科幻海龟汤推理互动",
    },
    {
        "kind": "roast_radio",
        "label": "锐评辩论",
        "default_layout": "chat",
        "description": "公开见闻吐槽电台与正反方弹幕辩论",
    },
    {
        "kind": "song_party",
        "label": "点歌听歌会",
        "default_layout": "karaoke",
        "description": "弹幕点歌与歌词陪伴歌唱环节",
    },
    {
        "kind": "stardew_valley",
        "label": "星露谷物语",
        "default_layout": "game",
        "description": "实机/模拟农场种田与礼物互动",
    },
    {
        "kind": "pvz",
        "label": "植物大战僵尸",
        "default_layout": "game",
        "description": "实机/模拟塔防闯关与弹幕支援",
    },
]

GAME_CATALOG_MAP: dict[str, dict[str, str]] = {item["kind"]: item for item in GAME_CATALOG}


class DrawAndGuessFineSettings(StrictModel):
    duration_sec: int = Field(default=75, ge=15, le=300)
    use_llm: bool = True
    mode: Literal["aqua_draws", "viewer_draws"] = "aqua_draws"
    hint_l2_ratio: float = Field(default=0.35, ge=0.1, le=0.8)
    hint_l3_ratio: float = Field(default=0.70, ge=0.2, le=0.95)
    default_theme: str = Field(default="", max_length=60)


class TurtleSoupFineSettings(StrictModel):
    use_llm: bool = True
    default_genre: str = Field(default="mystery", max_length=30)
    max_questions: int = Field(default=20, ge=5, le=100)
    auto_hint_every_n_questions: int = Field(default=5, ge=0, le=30)


class RundownSegment(StrictModel):
    id: str = Field(default_factory=lambda: f"seg-{uuid4().hex[:8]}", min_length=1, max_length=60)
    title: str = Field(min_length=1, max_length=80)
    kind: RundownSegmentKind
    duration_minutes: int = Field(default=15, ge=1, le=360)
    obs_layout: ObsLayoutId = "chat"
    auto_start_show: bool = True
    graceful_finish: bool = True
    settings: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def default_layout_for_kind(cls, data: Any) -> Any:
        if isinstance(data, dict) and "obs_layout" not in data and data.get("kind") == "song_party":
            return {**data, "obs_layout": "karaoke"}
        return data

    @field_validator("title")
    @classmethod
    def clean_title(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("环节名称不能为空")
        return cleaned


class ChatEntryConfig(StrictModel):
    opening_mode: Literal["chat_opening", "direct_rundown", "manual"] = "chat_opening"
    opening_chat_minutes: int = Field(default=15, ge=1, le=360)
    poll_duration_seconds: int = Field(default=90, ge=10, le=600)
    min_votes: int = Field(default=1, ge=0, le=100)
    include_continue_chat: bool = True
    avoid_repeat: bool = True
    allow_chat_vote_trigger: bool = True
    vote_trigger_threshold: int = Field(default=2, ge=1, le=50)
    allow_chat_extend: bool = True
    extend_chat_minutes: int = Field(default=15, ge=1, le=360)
    default_game_duration_minutes: int = Field(default=20, ge=1, le=360)
    chat_adaptive_enabled: bool = True
    chat_hot_threshold_per_2m: int = Field(default=12, ge=1, le=200)


class RundownPlan(StrictModel):
    name: str = Field(default="多游戏轮播→闲聊", min_length=1, max_length=80)
    enabled_games: list[str] = Field(
        default_factory=lambda: ["draw_and_guess", "turtle_soup", "roast_radio", "song_party"],
        max_length=10,
    )
    hold_on_last: bool = True
    auto_switch_layout: bool = True
    chat_entry: ChatEntryConfig = Field(default_factory=ChatEntryConfig)
    segments: list[RundownSegment] = Field(min_length=1, max_length=24)

    @field_validator("enabled_games")
    @classmethod
    def validate_enabled_games(cls, values: list[str]) -> list[str]:
        out: list[str] = []
        for item in values:
            if item not in GAME_CATALOG_MAP:
                raise ValueError(f"未知游戏池选项: {item}")
            if item not in out:
                out.append(item)
        return out


def build_presets() -> list[dict[str, Any]]:
    return [
        {
            "id": "multi_game_chat",
            "name": "多游戏轮播→闲聊",
            "description": "15分钟热聊开局 → 投票选游戏（你画我猜/海龟汤/锐评/点歌）→ 回到闲聊收尾",
            "plan": RundownPlan(
                name="多游戏轮播→闲聊",
                enabled_games=["draw_and_guess", "turtle_soup", "roast_radio", "song_party"],
                hold_on_last=True,
                auto_switch_layout=True,
                chat_entry=ChatEntryConfig(opening_mode="chat_opening", opening_chat_minutes=15),
                segments=[
                    RundownSegment(id="seg-opening-chat", title="开播热聊", kind="chat", duration_minutes=15, obs_layout="chat", auto_start_show=False, graceful_finish=False),
                    RundownSegment(id="seg-draw-guess", title="你画我猜 2.0", kind="draw_and_guess", duration_minutes=20, obs_layout="game", auto_start_show=True, graceful_finish=True, settings={"mode": "aqua_draws", "use_llm": True}),
                    RundownSegment(id="seg-turtle-soup", title="灵魂海龟汤", kind="turtle_soup", duration_minutes=20, obs_layout="game", auto_start_show=True, graceful_finish=True, settings={"genre": "mystery", "use_llm": True}),
                    RundownSegment(id="seg-closing-chat", title="下播前闲聊", kind="chat", duration_minutes=15, obs_layout="chat", auto_start_show=False, graceful_finish=False),
                ],
            ).model_dump(),
        },
        {
            "id": "device_and_shows",
            "name": "游戏实机+互动→闲聊",
            "description": "15分钟热聊开局 → 星露谷/植物大战僵尸实机与小游戏穿插 → 闲聊收尾",
            "plan": RundownPlan(
                name="游戏实机+互动→闲聊",
                enabled_games=["stardew_valley", "pvz", "draw_and_guess", "turtle_soup"],
                hold_on_last=True,
                auto_switch_layout=True,
                chat_entry=ChatEntryConfig(opening_mode="chat_opening", opening_chat_minutes=15),
                segments=[
                    RundownSegment(id="seg-opening-chat", title="开播闲聊", kind="chat", duration_minutes=15, obs_layout="chat", auto_start_show=False, graceful_finish=False),
                    RundownSegment(id="seg-stardew", title="星露谷种田", kind="stardew_valley", duration_minutes=30, obs_layout="game", auto_start_show=True, graceful_finish=False),
                    RundownSegment(id="seg-pvz", title="植物大战僵尸", kind="pvz", duration_minutes=25, obs_layout="game", auto_start_show=True, graceful_finish=False),
                    RundownSegment(id="seg-closing-chat", title="晚安闲聊", kind="chat", duration_minutes=15, obs_layout="chat", auto_start_show=False, graceful_finish=False),
                ],
            ).model_dump(),
        },
        {
            "id": "late_night_llm",
            "name": "纯LLM轻综艺夜场",
            "description": "15分钟夜间闲聊 → 锐评辩论 / 海龟汤 / 点歌听歌会循环",
            "plan": RundownPlan(
                name="纯LLM轻综艺夜场",
                enabled_games=["roast_radio", "turtle_soup", "song_party", "draw_and_guess"],
                hold_on_last=True,
                auto_switch_layout=True,
                chat_entry=ChatEntryConfig(opening_mode="chat_opening", opening_chat_minutes=15),
                segments=[
                    RundownSegment(id="seg-opening-chat", title="深夜闲聊开场", kind="chat", duration_minutes=15, obs_layout="chat", auto_start_show=False, graceful_finish=False),
                    RundownSegment(id="seg-roast-radio", title="深夜锐评电台", kind="roast_radio", duration_minutes=20, obs_layout="chat", auto_start_show=True, graceful_finish=False),
                    RundownSegment(id="seg-turtle-soup", title="海龟汤推理夜", kind="turtle_soup", duration_minutes=20, obs_layout="game", auto_start_show=True, graceful_finish=True),
                    RundownSegment(id="seg-song-party", title="夜间点歌听歌会", kind="song_party", duration_minutes=20, obs_layout="karaoke", auto_start_show=False, graceful_finish=False),
                ],
            ).model_dump(),
        },
    ]


def build_session_presets() -> list[dict[str, Any]]:
    return [
        {
            "id": item["id"],
            "name": item["name"],
            "description": item["description"],
            "plan": RundownPlan.model_validate(item["plan"]).model_dump(),
        }
        for item in SESSION_RUNDOWN_PRESET_DEFS
    ]


def default_rundown_plan() -> RundownPlan:
    return RundownPlan.model_validate(build_presets()[0]["plan"])
