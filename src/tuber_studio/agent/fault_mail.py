"""Private, push-only incident mailbox. Receiving a letter grants no system permission."""

import asyncio
import inspect
import logging
import time

from pydantic import Field

from ..core.models import StrictModel
from .heartbeat.bus import HeartbeatEvent
from .owner_model import generate_owner_command

_LOG = logging.getLogger(__name__)


class Notice(StrictModel):
    target: str = Field(max_length=64)
    brief: str = Field(max_length=240)


class MailReceipt(StrictModel):
    received_at: float
    read_at: float | None
    decision: str
    target: str | None
    notified_at: float | None


class FaultLetter(StrictModel):
    id: int
    channel: str
    source_id: str
    stage: str
    state: str
    http_status: int | None
    reason: str
    occurrences: int
    revision: int
    acknowledged_revision: int
    created_at: float
    updated_at: float
    wake_at: float | None
    closed_at: float | None
    mail: MailReceipt | None


class FaultMailbox:
    def __init__(self, runtime, source):
        self.runtime = runtime
        self.source = source
        self.store = runtime.store
        self.store.db.executescript("""
            CREATE TABLE IF NOT EXISTS agent_fault_mail(
                id INTEGER PRIMARY KEY, revision INTEGER NOT NULL, received_at REAL NOT NULL,
                read_at REAL, decision TEXT NOT NULL DEFAULT 'received',
                target TEXT, notified_at REAL);
            CREATE INDEX IF NOT EXISTS unread_fault_mail ON agent_fault_mail(id)
                WHERE read_at IS NULL AND target IS NULL;
        """)
        self.tasks = {}
        self.retries = {}
        self.lock = asyncio.Lock()

    def start(self):
        self.source.notify = self.receive
        # Recover the gap between accepting a letter and running its decision.
        # A claimed send may already be external. Never enqueue it a second time.
        self.store.execute("UPDATE agent_fault_mail SET decision='uncertain' WHERE decision='sending'")
        for row in self.source.pending():
            self.receive(row["id"])
        for row in self.store.all("SELECT id FROM agent_fault_mail WHERE read_at IS NULL AND target IS NULL"):
            self._schedule(row["id"])

    async def close(self):
        self.source.notify = None
        for handle in self.retries.values():
            handle.cancel()
        self.retries.clear()
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def receive(self, identity):
        """Persist receipt synchronously; the decision may happen later or not at all."""
        if handle := self.retries.pop(identity, None):
            handle.cancel()
        try:
            letter = self.source.letter(identity)
            if not letter or letter["revision"] <= letter["acknowledged_revision"]:
                return
            self.store.execute(
                "INSERT INTO agent_fault_mail(id,revision,received_at) VALUES(?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,received_at=excluded.received_at,"
                "read_at=CASE WHEN target IS NULL THEN NULL ELSE read_at END,"
                "decision=CASE WHEN target IS NULL THEN 'received' ELSE decision END "
                "WHERE excluded.revision>revision", (identity, letter["revision"], time.time()),
            )
            self.source.acknowledge(identity, letter["revision"])
        except Exception:
            _LOG.exception("Failed to accept private fault letter %s", identity)
            self.retries[identity] = asyncio.get_running_loop().call_later(60, self.receive, identity)
            return
        self._schedule(identity)

    def _schedule(self, identity):
        if identity not in self.tasks:
            self.tasks[identity] = asyncio.create_task(self._dispatch(identity))

    def view(self, identity):
        letter = self.source.letter(identity)
        if not letter or (letter["account_id"], letter["character_id"]) != tuple(self.runtime.tasks.identity()[:2]):
            return None
        return self._with_receipts([letter])[0]

    def recent(self, *, before=None, limit=20):
        account, character = self.runtime.tasks.identity()[:2]
        if not account or not character:
            return []
        return self._with_receipts(self.source.recent(account, character, before=before, limit=limit))

    def _with_receipts(self, letters):
        if not letters:
            return []
        rows = self.store.all(
            "SELECT id,received_at,read_at,decision,target,notified_at FROM agent_fault_mail WHERE id IN ("
            + ",".join("?" for _ in letters) + ")", tuple(item["id"] for item in letters),
        )
        receipts = {row.pop("id"): row for row in rows}
        fields = FaultLetter.model_fields.keys() - {"mail"}
        return [{k: letter[k] for k in fields} | {"mail": receipts.get(letter["id"])} for letter in letters]

    def _targets(self, scope):
        runtime = self.runtime
        heartbeat = runtime.heartbeat
        control = runtime.operations.policy()
        policy = heartbeat.policy()
        if (not policy.enabled or control["emergency"] or not control["enabled"]
                or runtime.tasks.identity() != scope or not scope[0]
                or self.store.get("browsing_review_session", {}).get("state") in {"starting", "running"}
                or heartbeat._non_urgent_gate_reason(policy, account_id=scope[0], character_id=scope[1], now=time.time())):
            return {}
        targets = {}
        if policy.surface_to_chat and callable(heartbeat.on_pulse):
            targets["chat"] = True
        if social := getattr(runtime, "social", None):
            targets.update({"direct/" + key: stamp for key, stamp in social.notice_targets(runtime.character).items()})
        return targets

    async def _dispatch(self, identity):
        try:
            async with self.lock:
                while letter := self.source.letter(identity):
                    revision = letter["revision"]
                    try:
                        await self._consider(letter)
                    except asyncio.CancelledError:
                        self.store.execute(
                            "UPDATE agent_fault_mail SET read_at=NULL,decision='received' WHERE id=? AND revision=? "
                            "AND target IS NULL", (identity, revision),
                        )
                        raise
                    except Exception as error:
                        # A transport exception after claiming must not cause another-channel fallback.
                        _LOG.warning("Fault notice %s unavailable (%s)", identity, type(error).__name__)
                        self.store.execute(
                            "UPDATE agent_fault_mail SET decision=CASE WHEN target IS NULL THEN 'unavailable' "
                            "ELSE 'uncertain' END WHERE id=? AND revision=?", (identity, revision),
                        )
                    if self.source.letter(identity)["revision"] == revision:
                        break
        finally:
            self.tasks.pop(identity, None)

    async def _consider(self, letter):
        ident = letter["id"]
        revision = letter["revision"]
        if not self.store.execute(
            "UPDATE agent_fault_mail SET read_at=?,decision='silent' "
            "WHERE id=? AND revision=? AND target IS NULL AND read_at IS NULL", (time.time(), ident, revision),
        ).rowcount:
            return
        if letter["closed_at"] or (letter["state"] == "waiting" and letter["occurrences"] < 3):
            return
        scope = self.runtime.tasks.identity()
        if tuple(scope[:2]) != (letter["account_id"], letter["character_id"]):
            return
        targets = self._targets(scope)
        if not targets:
            return
        data = {k: letter[k] for k in ("reason", "stage", "state", "occurrences", "wake_at")}
        data["duration_seconds"] = int(letter["updated_at"] - letter["created_at"])
        result = await generate_owner_command(
            self.runtime,
            "你收到一封系统故障信。根据影响和是否需要号主介入，决定是否私下提醒。"
            "无需打扰时 target 和 brief 留空。需要时选一个给出的入口，用简短自然的话说明受影响的功能和已知进展。",
            {"name": self.runtime.character.get("name"), "letter": data, "targets": list(targets)},
            Notice, background=True,
        )
        target = result.target
        if (not result.brief.strip() or target not in targets or self._targets(scope).get(target) != targets[target]
                or self.source.letter(ident)["revision"] != revision):
            return
        if not self.store.execute(
            "UPDATE agent_fault_mail SET decision='sending',target=? WHERE id=? AND revision=? AND target IS NULL",
            (target, ident, revision),
        ).rowcount:
            return
        request_id = f"fault-letter-{ident}"
        if target == "chat":
            heartbeat = self.runtime.heartbeat
            event = HeartbeatEvent(kind="dm_health", source="delivery", dedup_key=request_id,
                                   severity="attention", title="私信处理提醒")
            pulse = heartbeat._persist_pulse(
                account_id=scope[0], char=self.runtime.character, events=[event],
                brief=result.brief, research_sources=[],
            )
            result_hook = heartbeat.on_pulse(pulse)
            if inspect.isawaitable(result_hook):
                await result_hook
            state = "recorded"
        else:
            state = await self.runtime.social.notify_owner(
                target.removeprefix("direct/"), targets[target], result.brief, request_id,
            )
        self.store.execute(
            "UPDATE agent_fault_mail SET decision=?,notified_at=? WHERE id=?",
            (state, time.time() if state in {"verified", "accepted", "recorded"} else None, ident),
        )
