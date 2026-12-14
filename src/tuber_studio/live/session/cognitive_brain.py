"""Slow Cognitive Brain maintaining a 131K ContextManager window and validated CognitiveBrief."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import time
from contextlib import nullcontext
from typing import Any
from uuid import uuid4

from pydantic import Field, field_validator

from ...core.errors import ContextWindowExceeded
from ...core.identity import without_model_identity
from ...core.models import StrictModel
from ...core.store import dump
from ...core.turns import operation_ticket
from ...persona.context.compaction import approx_token_count, limits, needs_compaction
from ...persona.context.manager import SECOND_PASS_OCCUPANCY_PERCENT, ContextManager
from ...persona.memory.daily.models import contains_memory_credential
from ...persona.memory.sources import memory_transaction

LOGGER = logging.getLogger(__name__)

_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_HIGH_PRIORITY_TRIGGERS = frozenset({"force", "owner_message", "high_value_gift", "game_delta"})


def _clean_line(value: Any, *, max_len: int = 240) -> str:
    text = _CTRL_RE.sub("", str(value or "")).strip()
    text = " ".join(text.split())
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def _clean_list(values: Any, *, max_items: int | None, item_max_len: int = 160) -> list[str]:
    if not isinstance(values, (list, tuple)):
        return []
    cleaned: list[str] = []
    for raw in values:
        item = _clean_line(raw, max_len=item_max_len)
        if item and not contains_memory_credential(item) and item not in cleaned:
            cleaned.append(item)
            if max_items is not None and len(cleaned) >= max_items:
                break
    return cleaned


class CognitiveBriefProposal(StrictModel):
    """Structured Slow-Brain update payload validated before bumping CognitiveBrief revision."""

    active_goal: str = Field(default="", max_length=240)
    plan_steps: list[str] = Field(default_factory=list, max_length=6)
    running_narrative: str = Field(default="", max_length=800)
    callback_jokes: list[str] = Field(default_factory=list, max_length=8)
    emotional_stance: str = Field(default="natural", max_length=120)
    speaking_hints: list[str] = Field(default_factory=list, max_length=8)
    game_directives: list[str] = Field(default_factory=list, max_length=8)

    @field_validator("active_goal", mode="before")
    @classmethod
    def _clean_goal(cls, value: Any) -> str:
        return _clean_line(value, max_len=240)

    @field_validator("running_narrative", mode="before")
    @classmethod
    def _clean_narrative(cls, value: Any) -> str:
        return _clean_line(value, max_len=800)

    @field_validator("emotional_stance", mode="before")
    @classmethod
    def _clean_stance(cls, value: Any) -> str:
        return _clean_line(value, max_len=120) or "natural"

    @field_validator("plan_steps", mode="before")
    @classmethod
    def _clean_plan_steps(cls, value: Any) -> list[str]:
        return _clean_list(value, max_items=None, item_max_len=160)

    @field_validator("callback_jokes", "speaking_hints", "game_directives", mode="before")
    @classmethod
    def _clean_lists(cls, value: Any) -> list[str]:
        return _clean_list(value, max_items=8, item_max_len=160)


class CognitiveBrief(CognitiveBriefProposal):
    """Validated Slow-Brain output consumed by Fast Speech and overlay/status endpoints."""

    revision: int = Field(default=0, ge=0)
    updated_at: float = Field(default=0.0, ge=0.0)

    def is_empty(self) -> bool:
        return not (
            self.active_goal
            or self.plan_steps
            or self.running_narrative
            or self.callback_jokes
            or self.speaking_hints
            or self.game_directives
            or self.revision > 0
        )

    def to_prompt_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"revision": self.revision}
        if self.active_goal:
            payload["active_goal"] = self.active_goal
        if self.plan_steps:
            payload["plan_steps"] = list(self.plan_steps)
        if self.running_narrative:
            payload["running_narrative"] = self.running_narrative
        if self.callback_jokes:
            payload["callback_jokes"] = list(self.callback_jokes)
        if self.emotional_stance:
            payload["emotional_stance"] = self.emotional_stance
        if self.speaking_hints:
            payload["speaking_hints"] = list(self.speaking_hints)
        if self.game_directives:
            payload["game_directives"] = list(self.game_directives)
        return payload


def resolve_brain_scope(session_id: str | None = None, *, game_scope: str | None = None) -> str:
    """Build a live window key for the public-only context generation."""
    target = str(game_scope or session_id or "default").strip() or "default"
    if target.startswith("live_brain:public:v2:"):
        return target
    return "live_brain:public:v2:" + target.removeprefix("live_brain:")


class LiveCognitiveBrain:
    """Manages a persistent 131K Slow-Brain ContextManager window and async CognitiveBrief updates."""

    def __init__(
        self,
        settings,
        store,
        provider_or_getter,
        *,
        context_manager: ContextManager | None = None,
        timeout_seconds: float = 15.0,
        min_refresh_interval_seconds: float = 4.0,
        auto_refresh_turn_threshold: int = 3,
        generation_slot=None,
    ) -> None:
        self.settings = settings
        self.store = store
        self._provider_or_getter = provider_or_getter
        self._generation_slot = generation_slot
        self.timeout_seconds = max(0.05, float(timeout_seconds))
        self.min_refresh_interval_seconds = max(0.0, float(min_refresh_interval_seconds))
        self.auto_refresh_turn_threshold = max(1, int(auto_refresh_turn_threshold))

        provider = self._resolve_provider()
        self.context_manager = context_manager or ContextManager(settings, store, provider)
        self.scope: str = resolve_brain_scope()
        self.session_id: str = ""
        self.character: dict[str, Any] | None = None
        self.brief: CognitiveBrief = CognitiveBrief()

        self._refresh_lock = asyncio.Lock()
        self._refresh_task: asyncio.Task | None = None
        self._pending_events: int = 0
        self._pending_reasons: set[str] = set()
        self.binding = 0
        self._last_refresh_at: float = 0.0
        self._refresh_count: int = 0
        self._refresh_failures: int = 0
        self._last_refresh_error: str | None = None
        self._ensure_storage()

    def _resolve_provider(self):
        if callable(self._provider_or_getter):
            return self._provider_or_getter()
        return self._provider_or_getter

    def _sync_context_provider(self):
        provider = self._resolve_provider()
        if provider is not None:
            self.context_manager.provider = provider
        return provider

    def _ensure_storage(self) -> None:
        with self.store.db:
            self.store.db.execute(
                """
                CREATE TABLE IF NOT EXISTS live_cognitive_briefs(
                    scope TEXT NOT NULL,
                    character_id TEXT NOT NULL,
                    character_version INTEGER NOT NULL,
                    session_id TEXT NOT NULL DEFAULT '',
                    brief_json TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL DEFAULT 0.0,
                    PRIMARY KEY(scope, character_id, character_version)
                )
                """
            )
            self.store.db.execute(
                "CREATE TABLE IF NOT EXISTS live_cognitive_observation_keys("
                "window_key TEXT NOT NULL, event_id TEXT NOT NULL, PRIMARY KEY(window_key, event_id))"
            )

    def invalidate(self) -> None:
        self.binding += 1

    @property
    def has_pending_observations(self) -> bool:
        return self._pending_events > 0

    def bind_scope(
        self,
        scope_or_session: str | None,
        character: dict[str, Any],
        *,
        game_scope: str | None = None,
        session_id: str | None = None,
    ) -> CognitiveBrief:
        """Bind the public context and resume its window and brief."""
        self.binding += 1
        self.scope = resolve_brain_scope(scope_or_session, game_scope=game_scope)
        self.session_id = str(session_id or scope_or_session or "")
        self.character = character
        self._pending_events = 0
        self._pending_reasons.clear()
        self._last_refresh_error = None
        row = self.context_manager.existing(self.scope, character)
        if row and row.get("history"):
            history = json.loads(row["history"])
            last_brief = next(
                (index for index in range(len(history) - 1, -1, -1)
                 if str(history[index].get("source_event_id", "")).startswith("brief:")),
                -1,
            )
            self._pending_events = sum(item.get("role") == "user" for item in history[last_brief + 1:])
        row = self.store.one(
            "SELECT brief_json FROM live_cognitive_briefs "
            "WHERE scope=? AND character_id=? AND character_version=?",
            (self.scope, character["id"], int(character.get("version") or 1)),
        )
        if row and row.get("brief_json"):
            try:
                self.brief = CognitiveBrief.model_validate_json(row["brief_json"])
                return self.brief
            except Exception:
                pass
        self.brief = CognitiveBrief()
        return self.brief

    def _persist_brief(self, character: dict[str, Any], brief: CognitiveBrief) -> None:
        self.store.db.execute(
            "INSERT INTO live_cognitive_briefs("
            "scope, character_id, character_version, session_id, brief_json, revision, updated_at"
            ") VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(scope, character_id, character_version) DO UPDATE SET "
            "session_id=excluded.session_id, brief_json=excluded.brief_json, "
            "revision=excluded.revision, updated_at=excluded.updated_at",
            (
                self.scope,
                character["id"],
                int(character.get("version") or 1),
                self.session_id,
                brief.model_dump_json(),
                brief.revision,
                brief.updated_at,
            ),
        )

    def _require_character(self, character: dict[str, Any] | None) -> dict[str, Any]:
        char = character or self.character
        if not isinstance(char, dict) or not char.get("id"):
            char = self.store.character()
        if self.character is None:
            self.character = char
        return char

    def record_event(
        self,
        kind: str,
        content: str,
        *,
        character: dict[str, Any] | None = None,
        event_id: str = "",
        speaker: str = "",
        metadata: dict[str, Any] | None = None,
        reason: str = "spoken_receipt",
    ) -> bool:
        """Append a verified observation into the 131K SQLite window without polluting public memory."""
        char = self._require_character(character)
        cleaned = _clean_line(content, max_len=1200)
        if (
            not cleaned
            or contains_memory_credential(cleaned)
            or self.context_manager.key(self.scope, char) != self.context_manager.key(self.scope, self.character)
        ):
            return False
        row = self.context_manager.window(self.scope, char)
        eid = event_id or f"brain:{kind}:{uuid4().hex[:12]}"

        now = time.time()
        entry_payload: dict[str, Any] = {
            "kind": kind,
            "speaker": _clean_line(speaker, max_len=60),
            "text": cleaned,
        }
        if metadata:
            safe_meta = {
                str(k): v
                for k, v in metadata.items()
                if not isinstance(v, str) or not contains_memory_credential(v)
            }
            if safe_meta:
                entry_payload["metadata"] = safe_meta
        with memory_transaction(self.store.db):
            claimed = self.store.db.execute(
                "INSERT OR IGNORE INTO live_cognitive_observation_keys(window_key,event_id) VALUES(?,?)",
                (row["key"], eid),
            )
            if not claimed.rowcount:
                return False
            current = self.context_manager.existing(self.scope, char)
            history = json.loads(current["history"])
            history.append(
                {
                    "role": "user",
                    "kind": "viewer",
                    "content": f"[{kind}] {dump(entry_payload)}",
                    "source_event_id": eid,
                    "source_complete": True,
                    "event_kind": kind,
                    "created_at": now,
                }
            )
            oldest = current["oldest_source_at"]
            oldest = min(oldest, now) if oldest is not None else now
            self.store.db.execute(
                "UPDATE context_windows SET history=?,updated_at=?,oldest_source_at=? WHERE key=?",
                (json.dumps(history, ensure_ascii=False), now, oldest, row["key"]),
            )
        self._pending_events += 1
        self._pending_reasons.add(reason)
        return True

    def record_spoken_receipt(
        self,
        *,
        event_id: str,
        speaker: str,
        user_text: str,
        spoken_text: str,
        character: dict[str, Any] | None = None,
        event_type: str = "chat",
        is_owner: bool = False,
        high_value: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        """Record a confirmed overlay-ended turn into the Slow Brain window."""
        clean_spoken = _clean_line(spoken_text, max_len=400)
        clean_user = _clean_line(user_text, max_len=400)
        if not clean_spoken and not clean_user:
            return False
        summary_text = f"观众({speaker or '观众'})：{clean_user} -> 我回应：{clean_spoken}"
        reason = "owner_message" if is_owner else ("high_value_gift" if high_value else "spoken_receipt")
        return self.record_event(
            f"live_{event_type}",
            summary_text,
            character=character,
            event_id=event_id,
            speaker=speaker,
            metadata=metadata,
            reason=reason,
        )

    def record_game_delta(
        self,
        delta: dict[str, Any] | str,
        *,
        character: dict[str, Any] | None = None,
        event_id: str = "",
    ) -> bool:
        """Record a notable game state delta into Slow Brain."""
        text = delta if isinstance(delta, str) else dump(delta)
        return self.record_event(
            "game_delta",
            text,
            character=character,
            event_id=event_id or f"game_delta:{uuid4().hex[:12]}",
            speaker="游戏状态",
            reason="game_delta",
        )

    async def _count_tokens(self, provider, messages: list[dict[str, Any]]) -> int:
        fn = getattr(provider, "count_tokens", None)
        if callable(fn):
            count = await fn(messages)
            if type(count) is not int or count <= 0:
                raise ValueError("Slow Brain 推理网关未返回有效输入计量")
            return count
        return sum(approx_token_count(str(m.get("content") or "")) + 8 for m in messages)

    @staticmethod
    def _output_tokens(provider) -> int:
        return min(2048, int((getattr(provider, "config", None) or {}).get("max_tokens", 2048)))

    def _build_frames(
        self, character: dict[str, Any], trigger_reason: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
        char_name = str(character.get("display_name") or character.get("name") or "主播")
        prefix = [
            {
                "role": "system",
                "content": (
                    f"你是{char_name}直播间的后台慢脑（Slow Cognitive Brain），负责持续维护直播长程意图、叙事线与策略简报。\n"
                    "根据已发生的公开实况、已确认播报回执、游戏状态变化与导播状态更新 CognitiveBrief JSON：\n"
                    "- active_goal: 当前阶段的核心目标；\n"
                    "- plan_steps: 接下来 1-6 条清晰可执行计划；\n"
                    "- running_narrative: 连续剧情/直播脉络概括；\n"
                    "- callback_jokes: 本场已经自然形成、适合后续呼应的梗或话题（只记录真实出现过的）；\n"
                    "- emotional_stance: 当前情绪基调；\n"
                    "- speaking_hints: 给快脑的自然接话节奏或注意要点（严禁出现模板禁用词表或否定指令）；\n"
                    "- game_directives: 给游戏执行器或互动配合的简洁动作指引。\n"
                    "仅使用已确认的观众、礼物和现场数值。"
                ),
            }
        ]
        initial = [
            {
                "role": "user",
                "kind": "context",
                "content": "当前已生效的 CognitiveBrief：" + dump(self.brief.model_dump()),
            }
        ]
        pending = {
            "role": "user",
            "kind": "viewer",
            "content": (
                f"触发原因：{trigger_reason}；请结合窗口内的连续事件与当前简报，"
                "输出更新后的完整 CognitiveBrief JSON。"
            ),
            "source_event_id": f"refresh:{uuid4().hex[:10]}",
            "source_complete": True,
            "created_at": time.time(),
        }
        suffix = [
            {
                "role": "system",
                "content": "只返回符合 CognitiveBrief JSON Schema 的单个 JSON 对象，不要输出额外解释。",
            }
        ]
        return prefix, initial, pending, suffix

    async def _prepare_messages(
        self, character: dict[str, Any], trigger_reason: str, is_current
    ) -> tuple[list[dict[str, Any]], dict[str, Any]] | None:
        provider = self._sync_context_provider()
        row = self.context_manager.window(self.scope, character)
        history = json.loads(row["history"])
        prefix, initial, pending, suffix = self._build_frames(character, trigger_reason)
        messages = self.context_manager.render(prefix, initial, history, pending, suffix)
        count = await self._count_tokens(provider, messages)
        if not is_current():
            return None
        config = self.context_manager.effective_llm_config()
        output_tokens = self._output_tokens(provider)
        total = count + output_tokens
        if config.get("context_tokens"):
            if needs_compaction(total, config, row["carried_prefix_tokens"]) and history:
                await self.context_manager._compact(
                    row, prefix, initial, pending, suffix, output_tokens=output_tokens,
                    commit_guard=is_current, preserve_appended=True,
                )
                if not is_current():
                    return None
                row = self.context_manager.window(self.scope, character)
                history = json.loads(row["history"])
                messages = self.context_manager.render(prefix, initial, history, pending, suffix)
                count = await self._count_tokens(provider, messages)
                if not is_current():
                    return None
            if count + output_tokens > limits(config)[1]:
                raise ContextWindowExceeded("Slow Brain 131K 窗口超限，保留原简报")
        with self.store.db:
            self.store.db.execute(
                "UPDATE context_windows SET input_tokens=?,updated_at=? WHERE key=?",
                (count, time.time(), row["key"]),
            )
        return messages, row

    async def _invoke_llm(
        self,
        provider: Any,
        messages: list[dict[str, Any]],
        character: dict[str, Any],
    ) -> CognitiveBriefProposal:
        schema = CognitiveBriefProposal.model_json_schema()
        max_tokens = self._output_tokens(provider)
        provider_dict = getattr(provider, "__dict__", {})
        gen_json = provider_dict.get("generate_json") or getattr(provider, "generate_json", None)
        gen_live_json = provider_dict.get("generate_live_json") or getattr(provider, "generate_live_json", None)
        gen_text = provider_dict.get("generate_text") or getattr(provider, "generate_text", None)
        gen_reply = provider_dict.get("generate") or getattr(provider, "generate", None)

        raw: Any = None
        if callable(gen_json):
            raw = await gen_json(messages, schema, max_tokens=max_tokens)
        elif callable(gen_live_json):
            raw = await gen_live_json(messages, schema, max_tokens=max_tokens)
        elif callable(gen_text):
            kwargs: dict[str, Any] = {"max_tokens": max_tokens}
            if "enable_thinking" in inspect.signature(gen_text).parameters:
                kwargs["enable_thinking"] = False
            raw = await gen_text(messages, **kwargs)
        elif callable(gen_reply):
            res = await gen_reply(messages, character, f"brain:{self.scope}", "")
            raw = getattr(res, "spoken_text", res)
        else:
            raise ValueError("Slow Brain provider 缺少推理接口")

        if isinstance(raw, str):
            raw = json.loads(raw)
        if isinstance(raw, dict):
            # Accept either proposal-only or full CognitiveBrief keys gracefully.
            cleaned = {k: v for k, v in raw.items() if k in CognitiveBriefProposal.model_fields}
            if isinstance(cleaned.get("plan_steps"), list):
                cleaned["plan_steps"] = cleaned["plan_steps"][:6]
            return CognitiveBriefProposal.model_validate(cleaned)
        if isinstance(raw, CognitiveBriefProposal):
            return CognitiveBriefProposal.model_validate(raw.model_dump())
        raise ValueError("Slow Brain 返回无效简报结构")

    def _should_refresh(self, *, force: bool, reason: str) -> bool:
        if force:
            return True
        if not self._pending_events and reason == "auto":
            return False
        now = time.monotonic()
        if reason in _HIGH_PRIORITY_TRIGGERS or bool(self._pending_reasons & _HIGH_PRIORITY_TRIGGERS):
            return True
        if self._pending_events >= self.auto_refresh_turn_threshold:
            return (now - self._last_refresh_at) >= self.min_refresh_interval_seconds
        return False

    async def maybe_refresh(
        self,
        *,
        force: bool = False,
        reason: str = "auto",
        character: dict[str, Any] | None = None,
    ) -> CognitiveBrief:
        """Asynchronously update CognitiveBrief via 131K window without blocking fast speech."""
        if not self._should_refresh(force=force, reason=reason):
            return self.brief
        char = self._require_character(character)
        provider = self._resolve_provider()
        if provider is None:
            return self.brief
        binding = self.binding

        def is_current():
            return self.binding == binding and self._resolve_provider() is provider

        async with self._refresh_lock:
            if not is_current() or not self._should_refresh(force=force, reason=reason):
                return self.brief
            try:
                pending_at_start = self._pending_events
                effective_reason = reason if reason != "auto" else (
                    ",".join(sorted(self._pending_reasons)) or "manual"
                )
                slot = self._generation_slot() if self._generation_slot and not operation_ticket.get() else nullcontext()
                async with slot:
                    if not is_current():
                        return self.brief
                    async with asyncio.timeout(self.timeout_seconds):
                        prepared = await self._prepare_messages(char, effective_reason, is_current)
                        if prepared is None:
                            return self.brief
                        messages, row = prepared
                        with without_model_identity():
                            proposal = await self._invoke_llm(provider, messages, char)
                if not is_current():
                    return self.brief
                combined_text = json.dumps(proposal.model_dump(), ensure_ascii=False)
                if contains_memory_credential(combined_text):
                    raise ValueError("Slow Brain 输出包含敏感凭据，已拒绝采用")
                next_brief = CognitiveBrief(
                    revision=self.brief.revision + 1,
                    updated_at=time.time(),
                    **proposal.model_dump(),
                )
                seen = json.loads(row["history"])
                with memory_transaction(self.store.db):
                    current = self.context_manager.existing(self.scope, char)
                    history = json.loads(current["history"]) if current else []
                    if history[:len(seen)] != seen:
                        return self.brief
                    history.insert(
                        len(seen),
                        {
                            "role": "assistant",
                            "kind": "reply",
                            "content": next_brief.model_dump_json(),
                            "source_event_id": f"brief:r{next_brief.revision}",
                            "source_complete": True,
                            "created_at": next_brief.updated_at,
                        },
                    )
                    self._persist_brief(char, next_brief)
                    self.store.db.execute(
                        "UPDATE context_windows SET history=?,updated_at=? WHERE key=?",
                        (json.dumps(history, ensure_ascii=False), next_brief.updated_at, row["key"]),
                    )
                self.brief = next_brief
                self._pending_events = max(0, self._pending_events - pending_at_start)
                if not self._pending_events:
                    self._pending_reasons.clear()
                self._last_refresh_at = time.monotonic()
                self._refresh_count += 1
                self._last_refresh_error = None
                return self.brief
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not is_current():
                    return self.brief
                self._refresh_failures += 1
                self._last_refresh_error = f"{type(exc).__name__}: {exc}"[:240]
                LOGGER.debug("Slow CognitiveBrain refresh failed cleanly: %s", self._last_refresh_error)
                return self.brief

    def schedule_refresh(
        self,
        *,
        force: bool = False,
        reason: str = "auto",
        character: dict[str, Any] | None = None,
    ) -> asyncio.Task | None:
        """Schedule a non-blocking background refresh if one is not already active."""
        if self._refresh_task is not None and not self._refresh_task.done():
            return self._refresh_task
        if not self._should_refresh(force=force, reason=reason):
            return None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        task = loop.create_task(self.maybe_refresh(force=force, reason=reason, character=character))
        self._refresh_task = task

        def _clear(done_task: asyncio.Task) -> None:
            if self._refresh_task is done_task:
                self._refresh_task = None

        task.add_done_callback(_clear)
        return task

    async def cancel_pending(self) -> None:
        task = self._refresh_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._refresh_task = None

    def status(self) -> dict[str, Any]:
        """Return CognitiveBrief plus 131K window occupancy %, compaction count, and diagnostics."""
        self._sync_context_provider()
        char = self.character or self.store.character()
        win = self.context_manager.status(self.scope, char)
        return {
            "scope": self.scope,
            "session_id": self.session_id,
            "character_id": char["id"],
            "brief": self.brief.model_dump(),
            "revision": self.brief.revision,
            "updated_at": self.brief.updated_at,
            "occupancy_percent": win.get("occupancy_percent") or 0.0,
            "compact_count": win.get("compact_count") or 0,
            "active_tokens": win.get("active_tokens") or 0,
            "configured_tokens": win.get("configured_tokens") or 0,
            "secondary_threshold_percent": win.get(
                "secondary_threshold_percent", SECOND_PASS_OCCUPANCY_PERCENT
            ),
            "window": win,
            "pending_events": self._pending_events,
            "pending_reasons": sorted(self._pending_reasons),
            "refresh_in_flight": bool(self._refresh_task and not self._refresh_task.done()),
            "refresh_count": self._refresh_count,
            "refresh_failures": self._refresh_failures,
            "last_refresh_error": self._last_refresh_error,
        }


__all__ = ["CognitiveBrief", "CognitiveBriefProposal", "LiveCognitiveBrain", "resolve_brain_scope"]
