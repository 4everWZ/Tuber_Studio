"""Sanitized same-material real input builder for model verification of public dynamics.

Builds exact production OpenAI / Responses API inputs via `build_native_dynamic_input`
and `to_responses_input` with zero network calls, zero platform writes, and zero
runtime DB or credential access.
"""

from __future__ import annotations

import argparse
import json
from copy import deepcopy
from pathlib import Path
from typing import Any

from tuber_studio.core.config import ROOT
from tuber_studio.core.identity import identity_snapshot
from tuber_studio.operations.channels.dynamics.turns import (
    _CITATION_ONLY_TOOL,
    DYNAMIC_DRAFT_TOOL,
    build_native_dynamic_input,
    dynamic_decision_messages,
)
from tuber_studio.operations.kernel.l2_bridge import to_responses_input

DEFAULT_CURRENT_TIME = "2026-12-21T16:30:00+08:00"
DEFAULT_TZ_NAME = "Asia/Taipei"

SANITIZED_PUBLIC_SOURCES: tuple[dict[str, Any], ...] = (
    {
        "id": "video:BV00TEST1234",
        "type": "watched_video",
        "fictional": False,
        "read_state": "complete",
        "text": (
            "深夜厨房复刻厚切鱼片 · 已读片段\n"
            "CID 10001 · 42s · 画面 · 案板上把鱼片切厚一倍，下锅后微微卷边弹起\n"
            "CID 10001 · 95s · 字幕 · 火候压低十秒，口感反而更像手打虾滑"
        ),
        "video": {
            "bvid": "BV00TEST1234",
            "title": "深夜厨房复刻厚切鱼片",
            "owner": "海底煮饭实验员",
            "owner_uid": "20001",
        },
        "source_url": "https://www.bilibili.com/video/BV00TEST1234",
        "observed_at": 1797840000.0,
        "participants": [{"uid": "20001", "name": "海底煮饭实验员"}],
    },
    {
        "id": "comment:BV00TEST1234:42:42",
        "type": "public_comment",
        "fictional": False,
        "read_state": "comment_only",
        "text": "切厚一点居然真能吃出虾滑的弹性，我拿豆腐片试了一下直接碎在锅里。",
        "source_url": "https://www.bilibili.com/video/BV00TEST1234#reply42",
        "observed_at": 1797840600.0,
        "participants": [{"uid": "20002", "name": "实验员阿青"}],
        "reference": {
            "resource": "BV00TEST1234",
            "thread_id": "42",
            "comment_id": "42",
            "author_name": "实验员阿青",
            "author_uid": "20002",
            "created_at": 1797840600.0,
        },
    },
)

SANITIZED_ACTIVITY_SUMMARY = (
    "[近期真实活动状态（下午）]\n"
    "- 最近发布动态：4小时前\n"
    "- 最近直播：昨天，已播 6 轮\n"
    "- 最近游戏进度：[海洋工坊] 修好了防波堤小灯塔（今天）"
)

SANITIZED_RHYTHM_CONTEXT: dict[str, Any] = {
    "delivered_24h": 2,
    "last_delivery": 1797827400.0,
    "delivered_hour": 0,
    "source_kinds": {"watched_video": 2},
    "opening_reuse": {"sample": 2, "repeated": 1},
    "recent_style_counts": {
        "sample": 6,
        "question_ending": 1,
        "analogy": 2,
        "callback": 1,
        "mention": 0,
    },
}

SANITIZED_RECENT_POSTS: tuple[dict[str, Any], ...] = (
    {"published_at": 1797827400.0, "source_ids": ["video:BV00PREV0001"]},
    {"published_at": 1797798600.0, "source_ids": ["comment:BV00PREV0002:11:11"]},
)


def load_character_card(path: Path | None = None, *, character_id: str | None = None) -> dict[str, Any]:
    """Load a character card read-only (defaulting to config/characters.json)."""
    target = path or (ROOT / "config" / "characters.json")
    raw = json.loads(target.read_text(encoding="utf-8"))
    cards = raw if isinstance(raw, list) else [raw]
    if character_id:
        for card in cards:
            if isinstance(card, dict) and card.get("id") == character_id:
                return deepcopy(card)
        raise ValueError(f"Character id not found: {character_id!r}")
    if not cards or not isinstance(cards[0], dict):
        raise ValueError(f"No valid character card in {target}")
    return deepcopy(cards[0])


def build_comparison_packets(
    character: dict[str, Any] | None = None,
    *,
    public_sources: list[dict[str, Any]] | None = None,
    activity_summary: str = SANITIZED_ACTIVITY_SUMMARY,
    rhythm_context: dict[str, Any] | None = None,
    recent_posts: list[dict[str, Any]] | None = None,
    current_time: str = DEFAULT_CURRENT_TIME,
    tz_name: str = DEFAULT_TZ_NAME,
    account_uid: str = "synthetic-account",
) -> dict[str, dict[str, Any]]:
    """Build real sanitized same-material comparison packets for offline model verification."""
    card = deepcopy(character) if character is not None else load_character_card()
    card.setdefault("version", 1)
    sources = (
        deepcopy(public_sources) if public_sources is not None else deepcopy(list(SANITIZED_PUBLIC_SOURCES))
    )
    rhythm = deepcopy(rhythm_context) if rhythm_context is not None else deepcopy(SANITIZED_RHYTHM_CONTEXT)
    recent = deepcopy(recent_posts) if recent_posts is not None else deepcopy(list(SANITIZED_RECENT_POSTS))
    snapshot = identity_snapshot(
        {"platform": "bilibili", "account_uid": account_uid, "account_display_name": "测试公开号"},
        card,
    )

    _, _, grounded_messages = build_native_dynamic_input(
        card,
        public_sources=sources,
        current_time=current_time,
        evaluation_account=account_uid,
        snapshot=snapshot,
        recent_posts=recent,
        rhythm_context=rhythm,
        activity_summary=activity_summary,
        tz_name=tz_name,
        manual=False,
    )
    _, _, standalone_messages = build_native_dynamic_input(
        card,
        public_sources=[],
        current_time=current_time,
        evaluation_account=account_uid,
        snapshot=snapshot,
        recent_posts=recent,
        rhythm_context=rhythm,
        activity_summary=activity_summary,
        tz_name=tz_name,
        manual=False,
    )
    _, _, targeted_messages = build_native_dynamic_input(
        card,
        public_sources=sources,
        current_time=current_time,
        evaluation_account=account_uid,
        snapshot=snapshot,
        recent_posts=recent,
        rhythm_context=rhythm,
        activity_summary=activity_summary,
        tz_name=tz_name,
        manual=False,
        speaker={"name": "熟悉听众", "relationship": {"tier": "FAMILIAR"}},
        tier="FAMILIAR",
    )
    legacy_messages = dynamic_decision_messages(
        card,
        recent,
        sources,
        current_time=current_time,
    )

    return {
        "video_and_comment": {
            "audience_mode": "public_broadcast",
            "openai_messages": grounded_messages,
            "responses_input": to_responses_input(grounded_messages),
            "terminal_tool": _CITATION_ONLY_TOOL,
        },
        "standalone_thought": {
            "audience_mode": "public_broadcast",
            "openai_messages": standalone_messages,
            "responses_input": to_responses_input(standalone_messages),
            "terminal_tool": _CITATION_ONLY_TOOL,
        },
        "targeted_audience": {
            "audience_mode": "targeted_familiar",
            "openai_messages": targeted_messages,
            "responses_input": to_responses_input(targeted_messages),
            "terminal_tool": DYNAMIC_DRAFT_TOOL,
        },
        "legacy_structured": {
            "audience_mode": "legacy_json_reference",
            "openai_messages": legacy_messages,
            "responses_input": to_responses_input(legacy_messages),
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build sanitized same-material real dynamic prompt inputs.")
    parser.add_argument("--character-file", type=Path, default=None, help="Path to character JSON card/list.")
    parser.add_argument("--character-id", default=None, help="Character ID to select from card list.")
    parser.add_argument(
        "--scenario",
        choices=("all", "video_and_comment", "standalone_thought", "targeted_audience", "legacy_structured"),
        default="all",
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        choices=("openai", "responses", "both"),
        default="both",
    )
    args = parser.parse_args(argv)
    card = load_character_card(args.character_file, character_id=args.character_id)
    packets = build_comparison_packets(card)
    selected = packets if args.scenario == "all" else {args.scenario: packets[args.scenario]}
    if args.output_format != "both":
        drop_key = "responses_input" if args.output_format == "openai" else "openai_messages"
        selected = {
            name: {k: v for k, v in payload.items() if k != drop_key} for name, payload in selected.items()
        }
    print(json.dumps(selected, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
