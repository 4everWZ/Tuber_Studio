"""Independent context windows, source evidence and adaptive compaction budgets."""

import hashlib
import json
import re
import time
from pathlib import Path

from ...core.errors import ContextWindowExceeded
from ...core.identity import without_model_identity
from ...core.models import content_hash
from ...core.store import Store
from ...core.text import reply_output_budget
from ...core.turns import model_request_guard
from ...infra.inference.providers import public_error
from ..memory.core_memory import GroundedMemory, extract_facts
from .compaction import (
    SUMMARIZATION_PROMPT,
    compact_history,
    insert_initial_context_before_last_real_user_or_summary,
    is_summary_message,
    limits,
    needs_compaction,
    wire_messages,
)
from .delivery import DELIVERY_SCOPES, delivered_history, memory_source_allowed, operation_delivery
from .message_builder import build_messages
from .tools import build_default_tool_registry
from .transcript import fit_transcript, response_transcript

DOMAIN_GUIDANCE = (Path(__file__).resolve().parents[2] / "prompts/domain-compact.md").read_text(encoding="utf-8").strip()
SECOND_PASS_OCCUPANCY_PERCENT = 40


def summary_budget(history, config):
    """Estimate useful summary capacity; fewer tokens alone are not a quality score."""
    base = int(config.get("compaction_max_tokens", 2048))
    cap = max(base, int(config.get("compaction_budget_cap", 6144)))
    units = constraints = characters = 0
    for item in history:
        text = item["content"]
        if item.get("kind") == "viewer" and "：{" in text:
            try:
                text = json.loads(text[text.index("{") :]).get("text", text)
            except (ValueError, AttributeError):
                pass
        characters += len(text)
        constraints += len(re.findall(r"必须|不要|不能|只能|记住|约定|偏好|下次|下期|需要", text))
        facts = len(extract_facts(text))
        units += facts or (max(1, len(text) // 320) if len(text) >= 40 else 0)
    if units <= 2 and constraints <= 1 and characters < 1200:
        return min(base, 1024 if config.get("enable_thinking", False) else 512)
    return min(cap, base + 128 * max(0, units - 12) + 128 * max(0, constraints - 6))


def retained_user_budget(config):
    # The upstream selector/truncator is unchanged. A deliberately smaller
    # window gets a proportional local retention budget; 128K+ retains 20K.
    return min(20_000, max(1, config["context_tokens"] * 20_000 // 131072))


class BudgetedSummary:
    def __init__(self, provider, budget):
        self.provider, self.budget = provider, budget

    async def summarize(self, messages):
        return await self.provider.summarize(messages, max_tokens=self.budget)


class ContextManager:
    def effective_llm_config(self):
        config = getattr(self.provider, "config", None) or self.settings.data["omni"]
        if getattr(self.provider, "uses_model_card", False):
            window = self.provider.server_tokens
            return config | {"context_tokens": window, "native_context_tokens": window}
        return config

    def __init__(
        self,
        settings,
        store,
        provider,
        daily_memory=None,
        game_livestream=None,
        draw_and_guess=None,
        tool_registry=None,
        actor_formatter=None,
    ):
        self.settings, self.store, self.provider = settings, store, provider
        self.memory = GroundedMemory(store, source_filter=lambda row: memory_source_allowed(store, row))
        self.daily_memory = daily_memory
        self.game_livestream = game_livestream
        self.draw_and_guess = draw_and_guess
        self.actor_formatter = actor_formatter
        self.tool_registry = tool_registry or build_default_tool_registry(
            daily_memory=daily_memory,
            game_livestream=game_livestream,
            draw_and_guess=draw_and_guess,
        )
        self.last_key = None
        store.execute("CREATE TABLE IF NOT EXISTS context_history_audit("
                      "id INTEGER PRIMARY KEY,window_key TEXT NOT NULL,history_sha256 TEXT NOT NULL,"
                      "history TEXT NOT NULL,reason TEXT NOT NULL,created_at REAL NOT NULL,"
                      "UNIQUE(window_key,history_sha256))")
        store.execute("""CREATE TABLE IF NOT EXISTS context_windows(
            key TEXT PRIMARY KEY,mode TEXT,character_id TEXT,character_version INTEGER,
            history TEXT NOT NULL DEFAULT '[]',input_tokens INTEGER DEFAULT 0,
            carried_prefix_tokens INTEGER DEFAULT 0,compact_count INTEGER DEFAULT 0,
            last_error TEXT,last_warning TEXT,last_passes INTEGER DEFAULT 0,last_budgets TEXT DEFAULT '[]',
            updated_at REAL NOT NULL,oldest_source_at REAL)""")
        store.execute("CREATE TRIGGER IF NOT EXISTS clear_context_history_audit AFTER DELETE ON context_windows "
                      "BEGIN DELETE FROM context_history_audit WHERE window_key=OLD.key; END")
        columns = {row[1] for row in store.db.execute("PRAGMA table_info(context_windows)")}
        for name, definition in (
            ("last_warning", "TEXT"),
            ("last_passes", "INTEGER DEFAULT 0"),
            ("last_budgets", "TEXT DEFAULT '[]'"),
            ("oldest_source_at", "REAL"),
            ("transcript_summary", "TEXT"),
        ):
            if name not in columns:
                store.execute(f"ALTER TABLE context_windows ADD COLUMN {name} {definition}")

    def key(self, scope, character):
        return json.dumps([scope, character["id"], character["version"]], separators=(",", ":"))

    def window(self, scope, character):
        key = self.key(scope, character)
        now = time.time()
        self.store.execute(
            "INSERT OR IGNORE INTO context_windows(key,mode,character_id,character_version,updated_at,oldest_source_at) "
            "VALUES(?,?,?,?,?,?)",
            (key, scope, character["id"], character["version"], now, now),
        )
        self.last_key = key
        return self.store.one("SELECT * FROM context_windows WHERE key=?", (key,))

    def existing(self, scope, character):
        return self.store.one("SELECT * FROM context_windows WHERE key=?", (self.key(scope, character),))

    async def prepare_transcript(
        self, scope, character, head, turns, tail=(), *,
        provider=None, output_tokens, count_tokens=None, context_tokens=None, validate=None,
    ):
        """Fit a verified transcript and cache the projection beside its original sources."""
        provider = provider or self.provider
        if context_tokens is None:
            ensure_capacity = getattr(provider, "ensure_capacity", None)
            if ensure_capacity is not None:
                await ensure_capacity()
            context_tokens = getattr(provider, "capacity_window", None)
        if type(context_tokens) is not int or context_tokens <= 0:
            raise ContextWindowExceeded("当前推理窗口尚未实报，未改写原始上下文")
        measure = count_tokens or provider.count_tokens
        config = getattr(provider, "config", None) or self.settings.data["omni"]
        summary_budget = max(1, min(config.get("compaction_max_tokens", 2048), context_tokens // 12))

        async def count(messages):
            if validate is not None:
                validate()
            return await measure(messages)

        async def count_summary(messages):
            if validate is not None:
                validate()
            return await provider.count_tokens(messages)

        async def summarize(messages):
            if validate is not None:
                validate()
            with without_model_identity():
                return await provider.summarize(messages, max_tokens=summary_budget)

        row = self.window(scope, character)
        saved = json.loads(row["transcript_summary"]) if row["transcript_summary"] else None
        if saved:
            covered = saved["covered"]
            if covered > len(turns) or saved["stamp"] != content_hash(turns[:covered]):
                saved = None
        with model_request_guard(validate):
            result, replacement, tokens = await fit_transcript(
                head, turns, tail, count=count, summarize=summarize,
                count_summary=count_summary, summary_input_limit=context_tokens - summary_budget,
                context_tokens=context_tokens, output_tokens=output_tokens, saved=saved,
            )
        if validate is not None:
            validate()
        summary = replacement or saved
        passes = replacement["passes"] if replacement else 0
        self.store.execute(
            "UPDATE context_windows SET transcript_summary=?,input_tokens=?,compact_count=compact_count+?,"
            "last_passes=CASE WHEN ? > 0 THEN ? ELSE last_passes END,updated_at=? WHERE key=? AND updated_at=?",
            (json.dumps(summary, ensure_ascii=False) if summary else None, tokens, passes, passes, passes,
             time.time(), row["key"], row["updated_at"]),
        )
        return result

    async def prepare_responses(self, scope, character, client, items, options, *, validate=None):
        head, turns, tail = response_transcript(items)
        amount = options.get("max_output_tokens") or client.config.max_output_tokens

        async def count(messages):
            return await client.count_input_tokens(messages, **options)

        return await self.prepare_transcript(
            scope, character, head, turns, tail, output_tokens=amount, count_tokens=count,
            context_tokens=await client.context_window(), validate=validate,
        )

    def history_for_model(self, scope, character, history=None):
        if history is None:
            row = self.existing(scope, character)
            history = json.loads(row["history"]) if row else []
        return delivered_history(self.store, scope, character, history)

    def _archive_history(self, row, reason):
        self.store.execute("INSERT OR IGNORE INTO context_history_audit("
                           "window_key,history_sha256,history,reason,created_at) VALUES(?,?,?,?,?)",
                           (row["key"], hashlib.sha256(row["history"].encode()).hexdigest(),
                            row["history"], reason, time.time()))

    def source_candidate(self, scope, character, events):
        """Stage original viewer data separately from persistent conversation state."""
        candidate = ContextManager(
            self.settings,
            Store(":memory:", [character]),
            self.provider,
            daily_memory=self.daily_memory,
            game_livestream=self.game_livestream,
            draw_and_guess=self.draw_and_guess,
            tool_registry=self.tool_registry,
            actor_formatter=self.actor_formatter,
        )
        try:
            row = candidate.window(scope, character)
            history = []
            for event in events:
                _, _, pending, _ = self.parts(character, event, {}, "comment_draft", actor_formatter=self.actor_formatter)
                pending["created_at"] = row["oldest_source_at"]
                pending["reconstructed"] = True
                history.append(pending)
                candidate.memory.record(
                    scope, character, event["event_id"], "user", event["text"], kind="viewer_message"
                )
            candidate.store.execute(
                "UPDATE context_windows SET history=? WHERE key=?",
                (json.dumps(history, ensure_ascii=False), row["key"]),
            )
            return candidate
        except BaseException:
            candidate.store.close()
            raise

    def install_candidate(self, scope, character, candidate):
        """Install one complete staged window, never overwrite an existing history."""
        previous = self.existing(scope, character)
        if previous and json.loads(previous["history"]):
            raise ValueError("当前楼已有非空上下文，请先清除后再重建")
        row = candidate.existing(scope, character)
        if row is None or not json.loads(row["history"]):
            raise ValueError("没有可安装的原文上下文")
        columns = tuple(row)
        # Column identifiers come from our fixed SQLite schema, not caller input.
        assignments = ",".join(f"{column}=excluded.{column}" for column in columns if column != "key")
        sources = candidate.store.all(
            "SELECT * FROM grounded_memory WHERE scope=? AND character_id=? AND character_version=?",
            (scope, character["id"], character["version"]),
        )
        with self.store.db:
            cursor = self.store.db.execute(
                f"INSERT INTO context_windows({','.join(columns)}) VALUES({','.join('?' for _ in columns)}) "
                f"ON CONFLICT(key) DO UPDATE SET {assignments} WHERE context_windows.history=?",
                tuple(row[column] for column in columns) + (previous["history"] if previous else None,),
            )
            if not cursor.rowcount:
                raise ValueError("上下文在重建期间已变化，未覆盖")
            for source in sources:
                identity = tuple(
                    source[key] for key in ("scope", "character_id", "character_version", "event_id", "role")
                )
                original = self.store.one(
                    "SELECT text FROM grounded_memory WHERE scope=? AND character_id=? AND character_version=? AND event_id=? AND role=?",
                    identity,
                )
                if original and original["text"] != source["text"]:
                    raise ValueError("已有来源原文不能被重建覆盖")
                fields = tuple(key for key in source if key != "id")
                self.store.db.execute(
                    f"INSERT OR IGNORE INTO grounded_memory({','.join(fields)}) VALUES({','.join('?' for _ in fields)})",
                    tuple(source[key] for key in fields),
                )
        self.last_key = row["key"]

    @staticmethod
    def parts(
        character,
        event,
        relationship,
        mode,
        *,
        history=(),
        operating_account=None,
        actor_formatter=None,
        activity_state="",
        local_clock="",
        unreadable_media=False,
        include_rule_anchor=True,
    ):
        scaffold = build_messages(
            character,
            event,
            relationship,
            mode,
            history=history,
            operating_account=operating_account,
            actor_formatter=actor_formatter,
            activity_state=activity_state,
            local_clock=local_clock,
            unreadable_media=unreadable_media,
            include_rule_anchor=include_rule_anchor,
        )
        prefix = scaffold[:2]
        initial_context = [dict(scaffold[2], kind="context")]
        pending = dict(
            scaffold[3],
            kind="viewer",
            source_event_id=event["event_id"],
            source_complete=True,
            created_at=time.time(),
        )
        suffix = scaffold[4:]
        return prefix, initial_context, pending, suffix

    @staticmethod
    def render(prefix, initial_context, history, pending=None, suffix=None):
        logical = history + ([pending] if pending else [])
        return wire_messages(
            prefix
            + insert_initial_context_before_last_real_user_or_summary(logical, initial_context)
            + (suffix or [])
        )

    async def prepare(
        self, scope, character, event, relationship=None, mode="live", *, evidence=None, output_tokens=None,
        extra=(), daily_memory_enabled=True, on_memory=None, operating_account=None,
        activity_state="", local_clock="", unreadable_media=False,
        include_rule_anchor=True,
    ):
        row = self.window(scope, character)
        history = self.history_for_model(scope, character, json.loads(row["history"]))
        prefix, initial, pending, suffix = self.parts(
            character,
            event or {"text": "", "event_id": "context:rebuild"},
            relationship or {},
            mode,
            history=history,
            operating_account=operating_account,
            actor_formatter=self.actor_formatter,
            activity_state=activity_state,
            local_clock=local_clock,
            unreadable_media=unreadable_media,
            include_rule_anchor=include_rule_anchor,
        )
        if event is None:
            pending = None
        evidence = (
            evidence
            if evidence is not None
            else (self.memory.retrieve(scope, character, event["text"]) if event else {})
        )
        if evidence.get("evidence"):
            initial.append(
                {
                    "role": "user",
                    "kind": "context",
                    "content": "与当前话题相关的原文记忆（fictional 标记角色故事）："
                    + json.dumps(evidence, ensure_ascii=False),
                }
            )
        def record_recalled_block(block):
            if on_memory:
                on_memory()

        if self.tool_registry:
            augmentations = self.tool_registry.collect_context_augmentations(
                character, event, mode, extra_context={
                    "scope": scope, "daily_memory_enabled": daily_memory_enabled, "on_memory": record_recalled_block,
                }
            )
            initial.extend(augmentations)
        initial.extend(extra)
        messages = self.render(prefix, initial, history, pending, suffix)
        overflow = False
        try:
            count = await self.provider.count_tokens(messages)
        except ContextWindowExceeded:
            # A remote usage probe may reject overlong input before it can
            # report a count. Enter the same full compactor, which owns the
            # upstream overflow-recovery loop, rather than truncating here.
            overflow, count = True, 0
        config = self.effective_llm_config()
        output = reply_output_budget(config, mode) if output_tokens is None else output_tokens
        total = count + output
        if overflow or needs_compaction(total, config, row["carried_prefix_tokens"]):
            if not history and (config.get("context_source") != "model_card" or overflow or total > limits(config)[1]):
                raise ContextWindowExceeded("核心设定或当前输入已超窗，没有可压缩历史；请调整输入")
            if history:
                await self._compact(row, prefix, initial, pending, suffix, output_tokens=output)
                row = self.window(scope, character)
                history = json.loads(row["history"])
                messages = self.render(prefix, initial, history, pending, suffix)
                count = await self.provider.count_tokens(messages)
        if count + output > limits(config)[1]:
            raise ContextWindowExceeded("压缩后仍超出有效窗口；保留原始记录，不截断核心或当前输入")
        self.store.execute(
            "UPDATE context_windows SET input_tokens=?,updated_at=? WHERE key=?",
            (count, time.time(), row["key"]),
        )
        return messages

    async def _compact(
        self, row, prefix, initial, pending=None, suffix=None, *,
        output_tokens=None, commit_guard=None, preserve_appended=False,
    ):
        passes = 0
        budgets = []
        try:
            character = {"id": row["character_id"], "version": row["character_version"]}
            replacement = self.history_for_model(row["mode"], character, json.loads(row["history"]))
            if not replacement:
                raise ValueError("当前范围没有可核验历史，保留原摘要审计，请从原文重新准备上下文")
            delivery_sources = {}
            if row["mode"].startswith(DELIVERY_SCOPES):
                for item in replacement:
                    if item.get("role") == "assistant":
                        source = operation_delivery(self.store, row["mode"], character, item.get("source_event_id"), item["content"])
                        if source:
                            delivery_sources[source["event_id"]] = source
                    for source in (item.get("delivery_provenance") or {}).get("sources", []):
                        delivery_sources[source["event_id"]] = source
            if getattr(self.provider, "uses_model_card", False):
                await self.provider.ensure_capacity()
            config = self.effective_llm_config()
            for _ in range(2):
                passes += 1
                budget = summary_budget(replacement, config)
                budgets.append(budget)
                with without_model_identity():
                    replacement = await compact_history(
                        replacement, [{"role": "system", "content": "用中文整理前文对话，供下一轮继续交流。"}],
                        [], BudgetedSummary(self.provider, budget),
                        max_retries=config.get("compaction_max_retries", 3),
                        summary_prompt=SUMMARIZATION_PROMPT + "\n\n" + DOMAIN_GUIDANCE,
                        retained_user_tokens=retained_user_budget(config),
                    )
                # Use the entire actual input frame, including pending event and
                # output instructions. The denominator is the full model window.
                count = await self.provider.count_tokens(
                    self.render(prefix, initial, replacement, pending, suffix)
                )
                if count * 100 < config["context_tokens"] * SECOND_PASS_OCCUPANCY_PERCENT:
                    break
            if (
                count + (config.get("max_tokens", 160) if output_tokens is None else output_tokens)
                > limits(config)[1]
            ):
                raise ContextWindowExceeded("压缩结果仍超窗，未替换原历史")
            warning = (
                "两轮压缩后占用仍达到40%，原始记录保留；请检查角色设定和保留内容。"
                if count * 100 >= config["context_tokens"] * SECOND_PASS_OCCUPANCY_PERCENT
                else None
            )
            carried_count = (
                count
                if pending is None
                else await self.provider.count_tokens(
                    self.render(prefix, initial, replacement, suffix=suffix)
                )
            )
            if commit_guard is not None and not commit_guard():
                return
            if preserve_appended:
                original = json.loads(row["history"])
                current = self.store.one("SELECT history FROM context_windows WHERE key=?", (row["key"],))
                latest = json.loads(current["history"]) if current else []
                if latest[:len(original)] != original:
                    return
                replacement.extend(latest[len(original):])
            # Both rounds are one atomic install. A second-round failure never
            # leaves a half-completed history replacement in persistent state.
            if row["mode"].startswith(DELIVERY_SCOPES):
                for item in replacement:
                    if is_summary_message(item):
                        item["delivery_provenance"] = {"version": 1, "scope": row["mode"],
                                                       "sources": list(delivery_sources.values())}
                self._archive_history(row, "Replaced by a summary of receipt-verified history")
            self.store.execute(
                "UPDATE context_windows SET history=?,input_tokens=?,carried_prefix_tokens=?,"
                "compact_count=compact_count+?,last_passes=?,last_warning=?,last_budgets=?,last_error=NULL,updated_at=? WHERE key=?",
                (
                    json.dumps(replacement, ensure_ascii=False),
                    count,
                    carried_count,
                    passes,
                    passes,
                    warning,
                    json.dumps(budgets),
                    time.time(),
                    row["key"],
                ),
            )
        except BaseException as error:
            if commit_guard is not None and not commit_guard():
                raise
            self.store.execute(
                "UPDATE context_windows SET last_error=?,last_passes=?,last_budgets=?,last_warning=NULL,updated_at=? WHERE key=?",
                (public_error(error), passes, json.dumps(budgets), time.time(), row["key"]),
            )
            raise

    async def compact(self, scope, character, mode="live"):
        row = self.window(scope, character)
        if not json.loads(row["history"]):
            raise ValueError("当前范围没有可压缩历史；先完成互动或生成评论草稿")
        prefix, initial, _, suffix = self.parts(
            character, {"text": "", "event_id": "compact"}, {}, mode
        )
        await self._compact(
            row,
            prefix,
            initial,
            suffix=suffix,
            output_tokens=reply_output_budget(self.settings.data["omni"], mode),
        )
        return self.status()

    def record_source(self, scope, character, event, mode="live"):
        """Keep an original message without claiming an unsent draft was spoken."""
        self.record(scope, character, event, None, mode)

    def remove_unsent_reply(self, scope, character, event_id):
        """Remove an unpublished reply from active recall; its draft remains auditable."""
        row = self.existing(scope, character)
        if row:
            history = json.loads(row["history"])
            kept = [item for item in self.history_for_model(scope, character, history) if not (
                item.get("role") == "assistant" and item.get("source_event_id") == event_id
            )]
            if kept != history:
                self._archive_history(row, "Unsent assistant history excluded after rejection")
                self.store.execute("UPDATE context_windows SET history=?,updated_at=? WHERE key=?",
                                   (json.dumps(kept, ensure_ascii=False), time.time(), row["key"]))
        # Grounded originals remain auditable. The receipt filter excludes the
        # rejected source before ranking/recall, including after restart.

    def record(self, scope, character, event, reply_text, mode="live", *, memory_kind=None):
        row = self.window(scope, character)
        history = json.loads(row["history"])
        _, _, pending, _ = self.parts(character, event, {}, mode, actor_formatter=self.actor_formatter)
        # Only a delivered reply closes the turn. Original sources may already
        # be retained while their drafts are awaiting review.
        if any(
            item.get("source_event_id") == event["event_id"]
            and (item.get("role") == "assistant" or reply_text is None
                 and item.get("kind") == "viewer" and not item.get("reconstructed"))
            for item in history
        ):
            return
        # A restored source comment has not received a generated answer yet.
        # Replace that quote when this comment is actually processed, instead
        # of treating it as an already delivered interaction.
        history = [
            item
            for item in history
            if not (item.get("source_event_id") == event["event_id"] and item.get("kind") == "viewer")
        ]
        now = time.time()
        # Age follows ingestion into this window, not an external comment date.
        # Unknown legacy histories stay NULL until retention invalidates them.
        oldest = row["oldest_source_at"]
        if oldest is not None:
            oldest = min(oldest, now)
        elif not history:
            oldest = now
        pending["created_at"] = now
        history.append(pending)
        if reply_text is not None:
            history.append({
                    "role": "assistant",
                    "content": reply_text,
                    "kind": "reply",
                    "source_event_id": event["event_id"],
                    "source_complete": True,
                    "memory_kind": memory_kind or "role_story",
                    "delivery_state": "delivered",
                    "account_id": event.get("account_id"),
                    "created_at": now,
                })
        self.store.execute(
            "UPDATE context_windows SET history=?,updated_at=?,oldest_source_at=? WHERE key=?",
            (json.dumps(history, ensure_ascii=False), now, oldest, row["key"]),
        )
        if event["text"].strip():
            self.memory.record(scope, character, event["event_id"], "user", event["text"])
        if reply_text is not None and reply_text.strip():
            self.memory.record(
                scope, character, event["event_id"], "assistant", reply_text, kind=memory_kind or "role_story"
            )

    def status(self, scope=None, character=None):
        selected_key = (
            self.key(scope, character) if scope is not None and character is not None else self.last_key
        )
        row = (
            self.store.one("SELECT * FROM context_windows WHERE key=?", (selected_key,))
            if selected_key
            else None
        )
        config = self.effective_llm_config()
        configured = config.get("context_tokens")
        native = config.get("native_context_tokens")
        server = getattr(self.provider, "server_tokens", None)
        return {
            "configured_tokens": configured,
            "server_tokens": server,
            "native_tokens": native,
            "verified": bool(
                type(server) is int
                and type(configured) is int
                and type(native) is int
                and server >= configured >= 4096
                and native >= configured
                and not getattr(self.provider, "profile_error", None)
                and getattr(self.provider, "uses_model_card", False)
            ),
            "capacity_source": getattr(
                self.provider, "capacity_source", "server_verified" if server else "unverified"
            ),
            "token_accounting": getattr(self.provider, "token_accounting", "server_tokenizer"),
            "retained_user_token_budget": retained_user_budget(config) if configured else None,
            "active_tokens": row["input_tokens"] if row else 0,
            "compact_count": row["compact_count"] if row else 0,
            "last_compaction_error": row["last_error"] if row else None,
            "last_compaction_warning": row["last_warning"] if row else None,
            "compaction_passes_last": row["last_passes"] if row else 0,
            "secondary_threshold_percent": SECOND_PASS_OCCUPANCY_PERCENT,
            "summary_budgets_last": json.loads(row["last_budgets"] or "[]") if row else [],
            "occupancy_percent": round((row["input_tokens"] if row else 0) * 100 / configured, 2) if configured else None,
            "profile_error": getattr(self.provider, "profile_error", None),
            "scope": row["mode"] if row else scope,
            "oldest_source_at": row["oldest_source_at"] if row else None,
            "is_sleeping": getattr(self.provider, "is_sleeping", None),
        }
