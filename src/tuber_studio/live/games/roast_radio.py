"""Public-only Roast Radio & Viewer Debate show service for Tuber Studio live."""

from __future__ import annotations

import random
import re
import unicodedata
from collections.abc import Callable
from typing import Any, Literal

from ...core.live_plugins import LiveSourceProof
from ...core.models import content_hash

_FALLBACK_TOPICS: list[dict[str, str]] = [
    {
        "topic": "离谱的科技测评标题为什么吸引人",
        "detail": "假设标题写着改变世界，结果拆开里面是十块钱塑料壳，评论区也许还会玩梗。",
    },
    {
        "topic": "半夜煮泡面加蛋算不算顶级夜宵",
        "detail": "明明知道睡前碳水会困，但电饭煲跳闸那一下香味飘出来根本顶不住。",
    },
    {
        "topic": "买了一堆外设结果只是用来逛B站",
        "detail": "客制化键盘买回来天天敲的字还没有弹幕多，纯属给桌面增加电子手办。",
    },
    {
        "topic": "写代码前先整理半小时歌单和桌面",
        "detail": "仪式感拉满，真正干活五分钟，找BGM找了四十分钟。",
    },
]

_FALLBACK_ROAST_TEMPLATES: tuple[str, ...] = (
    "说到「{topic}」，你们是不是也干过这种离谱事？表面上冷静得一批，其实手已经诚实地双击点赞了，别装了。",
    "关于「{topic}」这事，本小姐必须锐评一句：槽点多到我小本本都记不下了，但偏偏又让人想再看两眼，真是拿你们没办法。",
    "聊到「{topic}」，我先沉默三秒——到底是谁给的自信这么搞的啦？不过讲真，还挺下饭的。",
)

_ROAST_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "spoken_text": {"type": "string"},
    },
    "required": ["spoken_text"],
    "additionalProperties": False,
}


def _normalize_vote_text(text: str) -> str:
    cleaned = unicodedata.normalize("NFKC", text or "").strip().casefold()
    cleaned = re.sub(r"[\s！!？?。.,，、~～:：]+", "", cleaned)
    return cleaned


TopicScope = tuple[str, str, int, int]
TopicProjection = Callable[[], tuple[TopicScope | None, list[dict[str, Any]]]]


class RoastRadioService:
    """Strictly public-only video/memory roast & viewer debate radio."""

    def __init__(self, public_topics: TopicProjection | None = None):
        self._public_topics = public_topics
        self._bound_topic: tuple[TopicScope, dict[str, Any]] | None = None
        self.state: Literal["idle", "roast", "debate"] = "idle"
        self.mode: Literal["roast", "debate"] = "roast"
        self.topic: str = ""
        self.side_a: str = "正方"
        self.side_b: str = "反方"
        self.votes: dict[str, Literal["a", "b"]] = {}
        self.votes_a: int = 0
        self.votes_b: int = 0
        self.last_roast: str = ""
        self.source_bvid: str | None = None
        self.recent_topics: list[str] = []

    def bind_public_topics(self, provider: TopicProjection) -> None:
        self._public_topics = provider

    def _topics(self):
        return self._public_topics() if self._public_topics is not None else (None, [])

    def _pick_public_topic(self):
        scope, candidates = self._topics()
        if scope is None or not candidates:
            return None
        ranked = sorted(candidates, key=lambda item: item["updated_at"], reverse=True)
        fresh = [item for item in ranked if item["topic"] not in self.recent_topics[-5:]] or ranked
        return scope, dict(fresh[0])

    def _source_current(self, bound):
        scope, candidates = self._topics()
        return bound[0] == scope and any(bound[1] == item for item in candidates)

    @staticmethod
    def _digest(bound) -> str:
        return content_hash([bound[0], bound[1]])

    def _proof(self, bound) -> dict[str, str]:
        return LiveSourceProof(plugin_id="roast_radio", digest=self._digest(bound)).model_dump()

    def validate_source_proof(self, digest: str) -> bool:
        scope, candidates = self._topics()
        return scope is not None and any(digest == self._digest((scope, item)) for item in candidates)

    def _clear_if_revoked(self):
        if self._bound_topic is not None and not self._source_current(self._bound_topic):
            self.state = "idle"
            self.topic = ""
            self.source_bvid = None
            self.last_roast = ""
            self._bound_topic = None

    def is_active(self) -> bool:
        self._clear_if_revoked()
        return self.state in {"roast", "debate"}

    def pick_public_watch_topic(self) -> dict[str, Any] | None:
        """Use the injected scope- and permission-checked public projection."""
        selected = self._pick_public_topic()
        if selected is None:
            return None
        return {k: v for k, v in selected[1].items() if k != "updated_at"} | {
            "source_proof": self._proof(selected),
        }

    def start_debate(
        self,
        *,
        topic: str,
        side_a: str = "正方",
        side_b: str = "反方",
        trigger_user: str = "主播",
    ) -> dict[str, Any]:
        """Start a viewer debate topic with two votable sides."""
        cleaned_topic = (topic or "").strip() or "今天夜宵吃面条还是烤串"
        self._bound_topic = None
        self.state = "debate"
        self.mode = "debate"
        self.topic = cleaned_topic
        self.side_a = (side_a or "").strip() or "正方"
        self.side_b = (side_b or "").strip() or "反方"
        self.votes = {}
        self.votes_a = 0
        self.votes_b = 0
        self.last_roast = ""
        self.source_bvid = None
        self.recent_topics = (self.recent_topics + [cleaned_topic])[-10:]
        return {
            "status": "started",
            "mode": "debate",
            "topic": self.topic,
            "side_a": self.side_a,
            "side_b": self.side_b,
            "trigger_user": trigger_user,
            "spoken_text": (
                f"{trigger_user}把辩论台支起来了！今天题面是「{self.topic}」——"
                f"支持「{self.side_a}」扣1，站「{self.side_b}」扣2，别光看热闹赶紧站队。"
            ),
        }

    def record_vote(
        self,
        *,
        user_id: str | None,
        display_name: str,
        text: str,
    ) -> dict[str, Any] | None:
        """Record a deduplicated viewer vote (`1`/`2`/`正方`/`反方`/side label)."""
        if self.state != "debate":
            return None
        norm = _normalize_vote_text(text)
        if not norm:
            return None

        voter_key = str(user_id).strip() if user_id else f"name:{display_name}"
        if voter_key in self.votes:
            return None

        norm_a = _normalize_vote_text(self.side_a)
        norm_b = _normalize_vote_text(self.side_b)
        a_tokens = {"1", "选1", "投1", "支持1", "站1", "1号", "正方", "支持正方", "站正方", norm_a, f"支持{norm_a}", f"站{norm_a}"}
        b_tokens = {"2", "选2", "投2", "支持2", "站2", "2号", "反方", "支持反方", "站反方", norm_b, f"支持{norm_b}", f"站{norm_b}"}

        if norm in a_tokens and norm not in b_tokens:
            side: Literal["a", "b"] = "a"
            self.votes[voter_key] = "a"
            self.votes_a += 1
            side_label = self.side_a
        elif norm in b_tokens and norm not in a_tokens:
            side = "b"
            self.votes[voter_key] = "b"
            self.votes_b += 1
            side_label = self.side_b
        else:
            return None

        return {
            "side": side,
            "side_label": side_label,
            "votes_a": self.votes_a,
            "votes_b": self.votes_b,
            "user_id": user_id,
            "display_name": display_name,
        }

    async def generate_roast_segment(
        self,
        llm: Any,
        *,
        topic: str | None = None,
    ) -> dict[str, Any]:
        """Produce a sharp civil host roast/commentary segment from public topics."""
        self._clear_if_revoked()
        explicit_topic = (topic or "").strip()
        bound = None
        if explicit_topic:
            chosen_topic = explicit_topic
            source_bvid = None
            detail = ""
            mode: Literal["roast", "debate"] = "roast"
        elif self.state == "debate" and self.topic:
            chosen_topic = self.topic
            source_bvid = None
            detail = f"当前投票 {self.side_a}:{self.votes_a} vs {self.side_b}:{self.votes_b}"
            mode = "debate"
        else:
            bound = self._pick_public_topic()
            if bound:
                picked = bound[1]
                chosen_topic = picked["topic"]
                source_bvid = picked.get("source_bvid")
                detail = picked.get("summary") or ""
            else:
                fresh = [t for t in _FALLBACK_TOPICS if t["topic"] not in self.recent_topics[-4:]] or _FALLBACK_TOPICS
                fb = random.choice(fresh)
                chosen_topic = fb["topic"]
                source_bvid = None
                detail = fb["detail"]
            mode = "roast"

        spoken_text = ""
        if llm is not None and hasattr(llm, "generate_json"):
            messages = [
                {
                    "role": "system",
                    "content": (
                        "你是正在主持电台的虚拟主播（机智有梗、有礼貌、爱护观众）。"
                        "请针对给定公开话题写一段2-3句的锐评/吐槽电台口播（spoken_text），"
                        "机智有梗、不脏话、不人身攻击、不捏造隐私。"
                        "根据提供的来源说明叙述；一般话题不要声称实际观看过。"
                    ),
                },
                {
                    "role": "user",
                    "content": f"模式：{mode}\n公开话题：{chosen_topic}\n补充背景：{detail or '无'}"
                               + ("\n来源：已完成公开观看" if source_bvid else "\n来源：一般话题或公开素材"),
                },
            ]
            try:
                raw = await llm.generate_json(messages, _ROAST_SCHEMA, max_tokens=220)
                if isinstance(raw, dict):
                    spoken_text = str(raw.get("spoken_text") or "").strip()
            except Exception:
                spoken_text = ""

        # A model call can overlap a scope switch, revocation or source deletion.
        if bound is not None and not self._source_current(bound):
            bound = None
            chosen_topic = "随便聊聊轻松话题"
            source_bvid = None
            spoken_text = "不着急，换个轻松话题吧。你们有什么想聊的吗？"

        self.recent_topics = (self.recent_topics + [chosen_topic])[-10:]
        if not spoken_text:
            spoken_text = random.choice(_FALLBACK_ROAST_TEMPLATES).format(topic=chosen_topic)

        if mode == "roast":
            self._bound_topic = bound
            self.state = "roast"
            self.mode = "roast"
            self.topic = chosen_topic
            self.source_bvid = source_bvid
        self.last_roast = spoken_text

        return {
            "spoken_text": spoken_text,
            "topic": chosen_topic,
            "source_bvid": source_bvid,
            "mode": mode,
            **({"source_proof": self._proof(bound)} if bound else {}),
        }

    def stop(self) -> dict[str, Any]:
        """Stop the active roast or debate show."""
        self._clear_if_revoked()
        prev_mode = self.mode if self.is_active() else "idle"
        prev_topic = self.topic
        votes_a, votes_b = self.votes_a, self.votes_b
        self.state = "idle"
        return {
            "status": "stopped",
            "mode": prev_mode,
            "topic": prev_topic,
            "votes_a": votes_a,
            "votes_b": votes_b,
            "spoken_text": (
                f"本期「{prev_topic}」吐槽电台先收麦啦，感谢各位大聪明捧场。"
                if prev_topic
                else "吐槽电台先收麦啦。"
            ),
        }

    def get_overlay_state(self) -> dict[str, Any]:
        """Return OBS/UI overlay state for Roast Radio & Debate."""
        return {
            "active": self.is_active(),
            "mode": self.mode,
            "topic": self.topic,
            "side_a": self.side_a,
            "side_b": self.side_b,
            "votes_a": self.votes_a,
            "votes_b": self.votes_b,
            "last_roast": self.last_roast,
            "source_bvid": self.source_bvid,
        }
