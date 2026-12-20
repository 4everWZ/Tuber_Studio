"""Independent context windows, source evidence and adaptive compaction budgets."""

import asyncio
import hashlib
import json
import re
import time
from pathlib import Path

from ...core.errors import ContextWindowExceeded, IncompleteCompaction
from ...core.identity import without_model_identity
from ...core.models import content_hash
from ...core.store import Store
from ...core.text import reply_output_budget
from ...core.turns import check_model_request, model_request_guard
from ...infra.inference.providers import public_error
from ..memory.core_memory import GroundedMemory, extract_facts
from .budget import HISTORY_PERCENT, FrameBudget, SummaryOperation, measured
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
from .sources import original_ids, select_turns, source_ranges, summarized_inputs
from .tools import build_default_tool_registry
from .transcript import fit_transcript, response_transcript

DOMAIN_GUIDANCE = (Path(__file__).resolve().parents[2] / "prompts/domain-compact.md").read_text(encoding="utf-8").strip()
SECOND_PASS_OCCUPANCY_PERCENT = HISTORY_PERCENT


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
            ("revision", "TEXT"),
            ("projection_budget", "TEXT"),
            ("maintenance", "TEXT"),
        ):
            if name not in columns:
                store.execute(f"ALTER TABLE context_windows ADD COLUMN {name} {definition}")
        # A fresh opaque revision survives equal timestamps and delete/recreate.
        # Include updates from source invalidation, retention and live ingestion.
        store.execute("UPDATE context_windows SET revision=hex(randomblob(16)) WHERE revision IS NULL")
        store.execute("CREATE INDEX IF NOT EXISTS context_dirty ON context_windows(character_id,character_version,"
                      "updated_at) WHERE maintenance='dirty'")
        store.execute("""CREATE TRIGGER IF NOT EXISTS context_revision_insert AFTER INSERT ON context_windows
            BEGIN UPDATE context_windows SET revision=hex(randomblob(16)) WHERE key=NEW.key; END""")
        store.execute("""CREATE TRIGGER IF NOT EXISTS context_revision_update AFTER UPDATE ON context_windows
            WHEN NEW.revision IS OLD.revision
            BEGIN UPDATE context_windows SET revision=hex(randomblob(16)) WHERE key=NEW.key; END""")

    def _commit(self, row, assignments, values, *, archive=None):
        check_model_request()
        with self.store.db as db:
            cursor = db.execute(
                f"UPDATE context_windows SET {assignments},updated_at=? WHERE key=? AND revision=?",
                (*values, time.time(), row["key"], row["revision"]),
            )
            if cursor.rowcount != 1:
                raise IncompleteCompaction("上下文修订已变化，未使用旧候选，请重新准备")
            if archive:
                self._archive_history(row, archive, db=db)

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

    def mark_transcript_dirty(self, db, scope, character):
        """Advance the watermark atomically with a durable source, without copying its text."""
        now = time.time()
        db.execute(
            "INSERT INTO context_windows(key,mode,character_id,character_version,updated_at,oldest_source_at,maintenance) "
            "VALUES(?,?,?,?,?,?,'dirty') ON CONFLICT(key) DO UPDATE SET maintenance='dirty',updated_at=excluded.updated_at",
            (self.key(scope, character), scope, character["id"], character["version"], now, now),
        )

    def dirty_transcript(self, scope, character):
        return self.store.one(
            "SELECT key,revision,maintenance,updated_at,transcript_summary,compact_count FROM context_windows "
            "WHERE key=? AND maintenance='dirty'", (self.key(scope, character),),
        )

    def finish_transcript_check(self, row, *, error=None, unavailable=False):
        self._commit(row, "maintenance=?,last_error=?,transcript_summary=CASE WHEN ? THEN NULL ELSE transcript_summary END",
                     ("unavailable" if unavailable else "failed" if error else "checked",
                      public_error(error) if error else None, unavailable))

    def release_task_transcript(self, identity, task_scope, revision):
        """Release only the temporary projected task window. Task receipts stay in their domain store."""
        scope = "task-transcript:" + content_hash([task_scope, identity, revision])
        self.store.execute("DELETE FROM context_windows WHERE mode=?", (scope,))

    def next_dirty_window(self, character, account_id):
        return self.store.one(
            "SELECT * FROM context_windows WHERE maintenance='dirty' AND character_id=? AND character_version=? "
            "AND mode LIKE 'comments:%' AND CASE WHEN json_valid(substr(mode,10)) "
            "THEN json_extract(substr(mode,10),'$[0]') END=? ORDER BY updated_at,key LIMIT 1",
            (character["id"], character["version"], account_id),
        )

    async def prepare_transcript(
        self, scope, character, head, turns, tail=(), *,
        provider=None, output_tokens, count_tokens=None, context_tokens=None, validate=None, persist=True,
        maintenance_row=None,
    ):
        """Fit a verified transcript and cache the projection beside its original sources."""
        provider = provider or self.provider
        if context_tokens is None:
            if ensure_capacity := getattr(provider, "ensure_capacity", None):
                await ensure_capacity()
            context_tokens = getattr(provider, "capacity_window", None)
        if type(context_tokens) is not int or context_tokens <= 0:
            raise ContextWindowExceeded("当前推理窗口尚未实报，未改写原始上下文")
        measure = count_tokens or provider.count_tokens
        config = getattr(provider, "config", None) or self.settings.data["omni"]
        measured(output_tokens)
        operation = SummaryOperation(provider, context_tokens, config)
        summary_budget = max(1, min(config.get("compaction_max_tokens", 2048), context_tokens // 12))

        async def count(messages):
            check_model_request()
            tokens = await measure(messages)
            check_model_request()
            return tokens

        async def count_summary(messages):
            with without_model_identity():
                return await operation.count(messages)

        async def summarize(messages):
            with without_model_identity():
                return await operation.request(messages, summary_budget)

        turns, omissions = select_turns(turns)
        if maintenance_row is not None and (
            not persist or maintenance_row["key"] != self.key(scope, character) or maintenance_row["maintenance"] != "dirty"
        ):
            raise IncompleteCompaction("整理范围已变化")
        row = (maintenance_row or self.window(scope, character)) if persist else None
        saved = json.loads(row["transcript_summary"]) if row and row["transcript_summary"] else None
        with model_request_guard(validate):
            diagnostic = {"window": context_tokens, "reserve": output_tokens}
            try:
                async with asyncio.timeout(operation.timeout * 2):
                    result, summary, tokens = await fit_transcript(
                        head, turns, tail, count=count, summarize=summarize,
                        count_summary=count_summary, summary_input_limit=context_tokens - summary_budget,
                        context_tokens=context_tokens, output_tokens=output_tokens, saved=saved, diagnostic=diagnostic,
                    )
            except (ContextWindowExceeded, IncompleteCompaction, TimeoutError) as error:
                if row and maintenance_row is None:
                    self.store.execute(
                        "UPDATE context_windows SET last_error=? WHERE key=? AND revision=?",
                        (public_error(error), row["key"], row["revision"]),
                    )
                raise
            check_model_request()
            if row:
                passes = summary["passes"] if summary and summary is not saved else 0
                ranges = source_ranges(turns, summary["covered"] if summary else 0)
                diagnostic.update(summary_reservations=operation.reservations,
                                  summarized=summary["covered"] if summary else 0,
                                  retained=len(turns) - (summary["covered"] if summary else 0),
                                  omitted=sum(item["end"] - item["start"] for item in omissions))
                if summary:
                    summary = dict(summary, ranges=ranges, omitted_ranges=omissions)
                self._commit(row, "transcript_summary=?,input_tokens=?,compact_count=compact_count+?,"
                             "last_passes=CASE WHEN ? > 0 THEN ? ELSE last_passes END,projection_budget=?,last_error=NULL,"
                             "maintenance=?",
                             (json.dumps(summary, ensure_ascii=False) if summary else None, tokens, passes, passes, passes,
                              json.dumps(diagnostic), "checked" if maintenance_row and not passes else None))
        return result

    async def prepare_dialogue(self, character, client, items, options):
        """Meter a read-only router frame, keeping its system and current request intact."""
        dialogue = items[1:-1]

        async def count(messages):
            return await client.count_input_tokens(messages, **options)

        return await self.prepare_transcript(
            None, character, items[:1], [dialogue[i:i + 2] for i in range(0, len(dialogue), 2)], items[-1:],
            count_tokens=count, context_tokens=await client.context_window(),
            output_tokens=options["max_output_tokens"], persist=False,
        )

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

    def _archive_history(self, row, reason, *, db=None):
        (db or self.store).execute("INSERT OR IGNORE INTO context_history_audit("
                           "window_key,history_sha256,history,reason,created_at) VALUES(?,?,?,?,?)",
                           (row["key"], hashlib.sha256(row["history"].encode()).hexdigest(),
                            row["history"], reason, time.time()))

    def source_candidate(self, scope, character, events):
        """Stage original viewer data separately from persistent conversation state."""
        baseline = self.existing(scope, character)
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
            candidate._source_revision = baseline["revision"] if baseline else None
            candidate._source_character = self.store.character()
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
        check_model_request()
        if ((previous["revision"] if previous else None) != candidate._source_revision
                or self.store.character() != candidate._source_character):
            raise IncompleteCompaction("上下文在重建期间已变化，未覆盖")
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
                f"INSERT INTO context_windows({','.join(columns)}) SELECT {','.join('?' for _ in columns)} "
                "WHERE ? IS NULL OR EXISTS(SELECT 1 FROM context_windows WHERE key=? AND revision=?) "
                f"ON CONFLICT(key) DO UPDATE SET {assignments} WHERE context_windows.revision=?",
                (*[row[column] for column in columns], candidate._source_revision, row["key"],
                 candidate._source_revision, candidate._source_revision),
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
        include_rule_anchor=True, finalize=None, count_tokens=None,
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
        if getattr(self.provider, "uses_model_card", False):
            await self.provider.ensure_capacity()
        config = self.effective_llm_config()
        output = reply_output_budget(config, mode) if output_tokens is None else output_tokens
        async def count(messages):
            wire = finalize([item.copy() for item in messages]) if finalize else messages
            return await (count_tokens or self.provider.count_tokens)(wire)

        messages = await self.prepare_frame(row, prefix, initial, pending, suffix, output_tokens=output,
                                             count_tokens=count)
        return finalize(messages) if finalize else messages

    def _verified_history(self, row):
        character = {"id": row["character_id"], "version": row["character_version"]}
        return self.history_for_model(row["mode"], character, json.loads(row["history"]))

    async def prepare_frame(self, row, prefix, initial, pending, suffix, *, output_tokens,
                            commit_guard=None, count_tokens=None, preserve_appended=False):
        count_tokens = count_tokens or self.provider.count_tokens
        history = self._verified_history(row)

        def render(items):
            return self.render(prefix, initial, items, pending, suffix)

        messages = render(history)
        config = self.effective_llm_config()
        window = measured(limits(config)[1])
        try:
            count = measured(await count_tokens(messages))
            compact = needs_compaction(count + output_tokens, config, row["carried_prefix_tokens"])
            if not compact:
                # The summary concludes the installed prefix. Later raw messages grow normally.
                end = next((i + 1 for i in reversed(range(len(history))) if is_summary_message(history[i])), 0)
                if end:
                    base = measured(await count_tokens(render([])))
                    budget = FrameBudget(window, base, output_tokens)
                    without = measured(await count_tokens(render(history[end:]))) if end < len(history) else base
                    compact = not budget.accepts(count, without_cached=without)
        except ContextWindowExceeded:
            count, compact = window + 1, True
        if commit_guard and not commit_guard():
            return None
        if compact and history:
            return await self._compact(
                row, prefix, initial, pending, suffix, output_tokens=output_tokens,
                commit_guard=commit_guard, count_tokens=count_tokens, preserve_appended=preserve_appended,
            )
        if count + output_tokens > window:
            raise ContextWindowExceeded("核心设定或当前输入已超窗，没有可压缩历史；请调整输入")
        if history != self._verified_history(row):
            raise IncompleteCompaction("历史来源已变化，请重新准备")
        self._commit(row, "input_tokens=?", (count,))
        return messages

    async def _compact(
        self, row, prefix, initial, pending=None, suffix=None, *,
        output_tokens=None, commit_guard=None, preserve_appended=False, count_tokens=None,
    ):
        passes = 0
        budgets = []
        count_tokens = count_tokens or self.provider.count_tokens
        try:
            character = {"id": row["character_id"], "version": row["character_version"]}
            original = self._verified_history(row)
            replacement = summarized_inputs(original)
            originals = original_ids(original)
            generation = 1 + max((item["generation"] for item in original if is_summary_message(item)
                                  and type(item.get("generation")) is int), default=0)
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
            window = measured(limits(config)[1])
            output = config.get("max_tokens", 160) if output_tokens is None else output_tokens
            operation = SummaryOperation(self.provider, window, config)

            def verify():
                if commit_guard and not commit_guard():
                    raise IncompleteCompaction("整理任务已失效")
                if original != self._verified_history(row):
                    raise IncompleteCompaction("历史来源已变化，未安装摘要")

            with model_request_guard(verify):
                async with asyncio.timeout(operation.timeout * 2):
                    check_model_request()
                    base = measured(await count_tokens(self.render(prefix, initial, [], pending, suffix)))
                    frame = FrameBudget(window, base, output)
                    for passes in (1, 2):
                        replacement = summarized_inputs(replacement)
                        budget = min(summary_budget(replacement, config), max(1, frame.allowance))
                        budgets.append(budget)
                        with without_model_identity():
                            replacement = await compact_history(
                                replacement, [{"role": "system", "content": "用中文整理前文对话，供下一轮继续交流。"}],
                                [], self.provider, operation=operation, output_tokens=budget,
                                max_retries=operation.retries,
                                summary_prompt=SUMMARIZATION_PROMPT + "\n\n" + DOMAIN_GUIDANCE,
                                retained_user_tokens=retained_user_budget(config) if passes == 1 else 0,
                            )
                        replacement[-1].update(originals=originals, authority="derived", generation=generation)
                        messages = self.render(prefix, initial, replacement, pending, suffix)
                        try:
                            count = measured(await count_tokens(messages))
                        except ContextWindowExceeded:
                            count = window + 1
                        if frame.accepts(count):
                            break
                    else:
                        raise ContextWindowExceeded("压缩历史超过剩余容量的 40%，未安装候选摘要")
                    carried_count = count if pending is None else measured(await count_tokens(
                        self.render(prefix, initial, replacement, suffix=suffix)
                    ))
                    history_tokens = count - base
                    if preserve_appended:
                        current = self.store.one("SELECT * FROM context_windows WHERE key=?", (row["key"],))
                        latest = self._verified_history(current) if current else []
                        if latest[:len(original)] != original:
                            raise IncompleteCompaction("历史版本已变化，未安装摘要")
                        if appended := latest[len(original):]:
                            without = measured(await count_tokens(self.render(prefix, initial, appended, pending, suffix)))
                            replacement.extend(appended)
                            messages = self.render(prefix, initial, replacement, pending, suffix)
                            count = measured(await count_tokens(messages))
                            if not frame.accepts(count, without_cached=without):
                                raise ContextWindowExceeded("新增输入后超出预算，未安装候选摘要")
                            history_tokens = count - without
                            row = current
                    check_model_request()
            if row["mode"].startswith(DELIVERY_SCOPES):
                for item in replacement:
                    if is_summary_message(item):
                        item["delivery_provenance"] = {"version": 1, "scope": row["mode"],
                                                       "sources": list(delivery_sources.values())}
            diagnostic = {"window": window, "base": base, "reserve": output, "history_tokens": history_tokens,
                          "history_limit": frame.allowance, "summary_reservations": operation.reservations,
                          "summarized": len(originals), "retained": len(replacement) - 1,
                          "omitted": len(original) - len(summarized_inputs(original))}
            self._commit(
                row, "history=?,input_tokens=?,carried_prefix_tokens=?,compact_count=compact_count+?,"
                "last_passes=?,last_warning=NULL,last_budgets=?,last_error=NULL,projection_budget=?,maintenance=NULL",
                (json.dumps(replacement, ensure_ascii=False), count, carried_count, passes,
                 passes, json.dumps(budgets), json.dumps(diagnostic)),
                archive=("Replaced by a summary of receipt-verified history"
                         if row["mode"].startswith(DELIVERY_SCOPES) else None),
            )
            return messages
        except BaseException as error:
            if commit_guard is not None and not commit_guard():
                raise
            self.store.execute(
                "UPDATE context_windows SET last_error=?,last_passes=?,last_budgets=?,last_warning=NULL,updated_at=?,"
                "maintenance=CASE WHEN maintenance='dirty' THEN 'failed' ELSE maintenance END "
                "WHERE key=? AND revision=?",
                (public_error(error), passes, json.dumps(budgets), time.time(), row["key"], row["revision"]),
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
            "UPDATE context_windows SET history=?,updated_at=?,oldest_source_at=?,maintenance=? WHERE key=?",
            (json.dumps(history, ensure_ascii=False), now, oldest,
             "dirty" if mode == "comment_draft" else None, row["key"]),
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
            "secondary_threshold_percent": HISTORY_PERCENT,
            "projection_budget": json.loads(row["projection_budget"] or "null") if row else None,
            "maintenance": row["maintenance"] if row else None,
            "summary_budgets_last": json.loads(row["last_budgets"] or "[]") if row else [],
            "occupancy_percent": round((row["input_tokens"] if row else 0) * 100 / configured, 2) if configured else None,
            "profile_error": getattr(self.provider, "profile_error", None),
            "scope": row["mode"] if row else scope,
            "oldest_source_at": row["oldest_source_at"] if row else None,
            "is_sleeping": getattr(self.provider, "is_sleeping", None),
        }
