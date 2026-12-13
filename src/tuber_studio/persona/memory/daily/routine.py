"""Cross-channel coarse-period Daily Routine generation and persistence."""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ....core.identity import without_model_identity
from ....core.store import dump

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)
_TIME_MINUTE_RE = re.compile(r"\b\d{1,2}\s*[:：]\s*\d{2}\b")

COARSE_PERIOD_BANDS: tuple[tuple[int, int, str, str], ...] = (
    (5, 9, "早上", "morning"),
    (9, 12, "上午", "morning"),
    (12, 14, "中午", "afternoon"),
    (14, 17, "下午", "afternoon"),
    (17, 19, "傍晚", "evening"),
    (19, 23, "晚上", "evening"),
    (23, 24, "深夜", "night"),
    (0, 5, "深夜", "night"),
)

_FALLBACK_BEATS: dict[str, tuple[str, ...]] = {
    "morning": (
        "刚醒来伸个懒腰，泡杯热饮把今天的桌面和待看清单理顺。",
        "趁上午脑子清醒，先翻一遍收藏夹和最近感兴趣的新鲜话题。",
        "吃过简单的早点，开窗透透气再看看今天有什么新动静。",
        "慢悠悠整理好手头小物件，顺便给今天想聊的主题打个草稿。",
    ),
    "afternoon": (
        "午后有点犯懒但还是稳稳在线，边喝水边逛评论区和有意思的视频。",
        "下午阳光正好，把上午没看完的资料补齐，顺手记下几个吐槽点。",
        "午休完活动一下肩膀，挑几条轻松的小片子当下午茶配菜。",
        "把手边杂事收个尾，留出空闲和来串门的朋友搭话。",
    ),
    "evening": (
        "傍晚收工后换上更放松的节奏，看看晚上大家都在聊什么梗。",
        "晚饭后稍微歇口气，翻翻今天新收到的留言和私信。",
        "夜色刚落下来，听点轻快bgm顺便整理今天的灵感碎片。",
        "晚上精神正好，适合和熟人轻松斗嘴或者聊聊刚刷到的趣事。",
    ),
    "night": (
        "夜深了周围安静下来，缩在角落里做些不吵不闹的睡前收尾。",
        "趁深夜人少清净，把今天的琐事翻篇，准备找个舒服姿势歇着。",
        "凌晨前放空发会儿呆，只接几句轻声闲聊就打算休息啦。",
        "夜色已深，把桌面灯光调暗一点，安安静静守着最后一点夜聊时光。",
    ),
}

_ROUTINE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "title": "CharacterDailyRoutine",
    "additionalProperties": False,
    "required": ["morning", "afternoon", "evening", "night"],
    "properties": {
        "morning": {"type": "string", "minLength": 4, "maxLength": 140},
        "afternoon": {"type": "string", "minLength": 4, "maxLength": 140},
        "evening": {"type": "string", "minLength": 4, "maxLength": 140},
        "night": {"type": "string", "minLength": 4, "maxLength": 140},
    },
}


def _resolve_tz(tz_name: str | None) -> tuple[str, ZoneInfo]:
    candidate = str(tz_name or "").strip() or "Asia/Taipei"
    try:
        return candidate, ZoneInfo(candidate)
    except (ValueError, ZoneInfoNotFoundError):
        return "Asia/Taipei", ZoneInfo("Asia/Taipei")


def coarse_period_for_hour(hour: int) -> tuple[str, str]:
    """Return `(coarse_period_label, beat_key)` without minute-level granularity."""
    normalized = int(hour) % 24
    for start_h, end_h, label, beat_key in COARSE_PERIOD_BANDS:
        if start_h <= normalized < end_h:
            return label, beat_key
    return "深夜", "night"


def _sanitize_beat(text: Any, fallback: str) -> str:
    cleaned = " ".join(_THINK_RE.sub("", str(text or "")).split()).strip()
    cleaned = _TIME_MINUTE_RE.sub("", cleaned).strip(" ，,；;。")
    if not cleaned:
        return fallback
    if len(cleaned) > 140:
        cleaned = cleaned[:139].rstrip() + "…"
    return cleaned


def _deterministic_routine(
    character_id: str,
    day_key: str,
    *,
    character: dict[str, Any] | None = None,
    salt: int = 0,
) -> dict[str, Any]:
    char_name = str((character or {}).get("name") or (character or {}).get("display_name") or "").strip()
    core = (character or {}).get("core") if isinstance((character or {}).get("core"), dict) else {}
    traits = [str(t).strip() for t in (core.get("traits") or ()) if str(t).strip()]
    beats: dict[str, Any] = {"source": "fallback", "character_name": char_name}
    for idx, key in enumerate(("morning", "afternoon", "evening", "night")):
        pool = _FALLBACK_BEATS[key]
        digest = hashlib.sha256(f"{character_id}:{day_key}:{key}:{salt}".encode()).digest()
        choice = pool[(digest[0] + idx) % len(pool)]
        if key == "morning" and traits and digest[1] % 3 == 0:
            choice = f"{choice[:-1]}，保持{traits[0]}的小节奏。"
        beats[key] = choice
    return beats


class DailyRoutineService:
    """Generates and serves coarse-period daily routines cached once per `(character_id, day_key)`."""

    def __init__(self, store: Any) -> None:
        self.store = store
        self._install_storage()

    def _install_storage(self) -> None:
        db = getattr(self.store, "db", None)
        if db is None:
            return
        with db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS character_daily_routines(
                    character_id TEXT NOT NULL,
                    day_key TEXT NOT NULL,
                    timezone TEXT NOT NULL,
                    routine_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY(character_id, day_key)
                );
                """
            )

    def _resolve_character(self, character_id: str, character: dict[str, Any] | None = None) -> dict[str, Any]:
        if isinstance(character, dict) and character.get("id") == character_id:
            return character
        if self.store is not None and callable(getattr(self.store, "character", None)):
            try:
                return self.store.character(character_id)
            except Exception:
                pass
        return {"id": character_id, "name": character_id}

    def get_routine(
        self,
        character_id: str,
        *,
        day_key: str | None = None,
        tz_name: str = "Asia/Taipei",
        now: float | None = None,
    ) -> dict[str, Any] | None:
        resolved_tz, zone = _resolve_tz(tz_name)
        current_ts = time.time() if now is None else float(now)
        resolved_day = day_key or datetime.fromtimestamp(current_ts, zone).date().isoformat()
        row = self.store.one(
            "SELECT character_id, day_key, timezone, routine_json, created_at "
            "FROM character_daily_routines WHERE character_id=? AND day_key=?",
            (str(character_id), resolved_day),
        )
        if not row:
            return None
        try:
            routine = json.loads(row["routine_json"])
        except (TypeError, ValueError):
            routine = {}
        if not isinstance(routine, dict):
            routine = {}
        return {
            "character_id": str(row["character_id"]),
            "day_key": str(row["day_key"]),
            "timezone": str(row["timezone"] or resolved_tz),
            "routine": routine,
            "created_at": float(row["created_at"]),
        }

    def recent_routines(
        self,
        character_id: str,
        *,
        before_day_key: str | None = None,
        limit: int = 3,
    ) -> list[dict[str, Any]]:
        if before_day_key:
            rows = self.store.all(
                "SELECT day_key, timezone, routine_json, created_at "
                "FROM character_daily_routines WHERE character_id=? AND day_key<? "
                "ORDER BY day_key DESC LIMIT ?",
                (str(character_id), str(before_day_key), max(1, int(limit))),
            )
        else:
            rows = self.store.all(
                "SELECT day_key, timezone, routine_json, created_at "
                "FROM character_daily_routines WHERE character_id=? "
                "ORDER BY day_key DESC LIMIT ?",
                (str(character_id), max(1, int(limit))),
            )
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                parsed = json.loads(row["routine_json"])
            except (TypeError, ValueError):
                parsed = {}
            if isinstance(parsed, dict):
                out.append({"day_key": row["day_key"], "routine": parsed})
        return out

    def _save_routine(
        self,
        character_id: str,
        day_key: str,
        tz_name: str,
        routine: dict[str, Any],
        *,
        created_at: float,
        replace: bool = False,
    ) -> dict[str, Any]:
        verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
        with self.store.db:
            self.store.db.execute(
                f"{verb} INTO character_daily_routines(character_id, day_key, timezone, routine_json, created_at) "
                "VALUES(?,?,?,?,?)",
                (str(character_id), day_key, tz_name, dump(routine), float(created_at)),
            )
        saved = self.get_routine(character_id, day_key=day_key, tz_name=tz_name, now=created_at)
        assert saved is not None
        return saved

    def get_or_create_sync(
        self,
        character_id: str,
        *,
        tz_name: str = "Asia/Taipei",
        character: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        resolved_tz, zone = _resolve_tz(tz_name)
        current_ts = time.time() if now is None else float(now)
        day_key = datetime.fromtimestamp(current_ts, zone).date().isoformat()
        existing = self.get_routine(character_id, day_key=day_key, tz_name=resolved_tz, now=current_ts)
        if existing is not None:
            return existing
        char = self._resolve_character(character_id, character)
        routine = _deterministic_routine(character_id, day_key, character=char)
        return self._save_routine(character_id, day_key, resolved_tz, routine, created_at=current_ts, replace=False)

    async def ensure_today(
        self,
        character_id: str,
        *,
        tz_name: str = "Asia/Taipei",
        character: dict[str, Any] | None = None,
        llm: Any = None,
        force: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Generate once per `(character_id, day_key)` (or regenerate when `force=True`)."""
        resolved_tz, zone = _resolve_tz(tz_name)
        current_ts = time.time() if now is None else float(now)
        day_key = datetime.fromtimestamp(current_ts, zone).date().isoformat()
        existing = self.get_routine(character_id, day_key=day_key, tz_name=resolved_tz, now=current_ts)
        if existing is not None and not force:
            return existing

        char = self._resolve_character(character_id, character)
        recent = self.recent_routines(character_id, before_day_key=day_key, limit=3)
        if existing is not None and force:
            recent = [{"day_key": existing["day_key"], "routine": existing["routine"]}, *recent][:3]

        salt = int(current_ts * 1000) % 997 if (force and existing is not None) else 0
        fallback = _deterministic_routine(character_id, day_key, character=char, salt=salt)
        routine: dict[str, Any] | None = None

        if llm is not None and callable(getattr(llm, "generate_json", None)):
            core = char.get("core") if isinstance(char.get("core"), dict) else {}
            style = char.get("style") if isinstance(char.get("style"), dict) else {}
            prompt_payload = {
                "character_name": str(char.get("name") or char.get("display_name") or character_id),
                "identity": str(core.get("identity") or "")[:300],
                "past_backstory_do_not_copy_as_today": str(core.get("background") or "")[:300],
                "speaking_style": str(style.get("instructions") or "")[:200],
                "today_date": day_key,
                "timezone": resolved_tz,
                "previous_3_days_routines_avoid_repeating": recent,
            }
            messages = [
                {
                    "role": "system",
                    "content": (
                        "为指定角色规划「今天」的 4 个时段日常琐事安排（morning 上午 / afternoon 下午 / evening 傍晚晚上 / night 深夜）。\n"
                        "严格要求：\n"
                        "1. 必须写成平实具体的琐事与生活节拍（如泡茶、整理桌面、刷片、吹风、小憩等），每段 1 句、12~45 字，绝对不要出现精确到分钟的时间点（例如不要写 09:30 或 14:15）。\n"
                        "2. 严格区分「过去背景设定（past_backstory_do_not_copy_as_today）」与「今天的新安排」，不能把旧设定原封不动当成今天刚发生的事。\n"
                        "3. 避开前 3 天已出现过的相同活动和重复句式（参见 previous_3_days_routines_avoid_repeating）。\n"
                        "4. 按 JSON schema 输出 morning、afternoon、evening、night 四个字段。"
                    ),
                },
                {"role": "user", "content": dump(prompt_payload)},
            ]
            try:
                with without_model_identity():
                    generated = await llm.generate_json(messages, _ROUTINE_SCHEMA, max_tokens=400)
                if isinstance(generated, dict) and all(k in generated for k in ("morning", "afternoon", "evening", "night")):
                    routine = {
                        "morning": _sanitize_beat(generated["morning"], fallback["morning"]),
                        "afternoon": _sanitize_beat(generated["afternoon"], fallback["afternoon"]),
                        "evening": _sanitize_beat(generated["evening"], fallback["evening"]),
                        "night": _sanitize_beat(generated["night"], fallback["night"]),
                        "source": "llm",
                        "character_name": str(char.get("name") or ""),
                    }
            except Exception:
                routine = None

        if routine is None:
            routine = fallback

        return self._save_routine(
            character_id,
            day_key,
            resolved_tz,
            routine,
            created_at=current_ts,
            replace=force,
        )

    def current_period_info(
        self,
        character_id: str,
        *,
        tz_name: str = "Asia/Taipei",
        character: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        resolved_tz, zone = _resolve_tz(tz_name)
        current_ts = time.time() if now is None else float(now)
        dt = datetime.fromtimestamp(current_ts, zone)
        period_label, beat_key = coarse_period_for_hour(dt.hour)
        record = self.get_or_create_sync(
            character_id,
            tz_name=resolved_tz,
            character=character,
            now=current_ts,
        )
        routine = record["routine"]
        beat_text = str(routine.get(beat_key) or "").strip()
        summary = f"当前时段：{period_label}｜今日作息参考：{beat_text}" if beat_text else f"当前时段：{period_label}"
        return {
            "character_id": record["character_id"],
            "day_key": record["day_key"],
            "timezone": resolved_tz,
            "period": period_label,
            "beat_key": beat_key,
            "beat_text": beat_text,
            "summary": summary,
            "routine": routine,
            "created_at": record["created_at"],
        }

    def current_period_summary(
        self,
        character_id: str,
        *,
        tz_name: str = "Asia/Taipei",
        character: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> str:
        """Return ONLY coarse period label and today's routine snippet (NO minutes, preserving Prefix Cache)."""
        return self.current_period_info(
            character_id,
            tz_name=tz_name,
            character=character,
            now=now,
        )["summary"]


__all__ = ["COARSE_PERIOD_BANDS", "DailyRoutineService", "coarse_period_for_hour"]
