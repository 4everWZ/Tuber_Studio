"""Opt-in private topic and signed work-card handoff, owned by the conversation entry point."""

import json
import time

from fastapi import HTTPException

from ...core.models import content_hash
from ...core.store import dump
from ...persona.memory.daily import contains_memory_credential
from ...persona.memory.sources import original_turn
from ..memory_organizer import is_chat_turn
from ..tasks.history import build_shared_task_summary, history_preference
from .models import ChatIntent, ChatTurn


class VoiceHandoff:
    def __init__(self, chat):
        self.chat = chat
        self.runtime = chat.runtime

    def task_facts(self, turn_id):
        runtime = self.runtime
        if not history_preference(runtime)["history_enabled"]:
            return []
        character = runtime.character
        account = str(runtime.tasks.scope()[0] or "")
        context = self.chat.context
        return build_shared_task_summary(runtime, context, character, account, turn_id)

    def inherited_topic(self, turn_id):
        runtime = self.runtime
        memory = runtime.daily_memory
        scope = runtime.memory_organizer.scope()
        account, character, version = scope
        owner = memory.private_owner
        if not owner or not history_preference(runtime)["history_enabled"] or not memory.preference(scope)["enabled"]:
            return ""
        # The chat reader supplies the visible turn ID. Verify its kind and age before reading its words.
        now = time.time()
        row = runtime.store.one(
            "SELECT result FROM operator_chat_turns WHERE request_id=? AND character_id=? AND created_at BETWEEN ? AND ? "
            "AND json_extract(result,'$.owner_source')=? AND ((character_version=? AND json_extract(result,'$.account_id')=?) "
            "OR json_extract(result,'$.private_owner')=?)",
            (str(turn_id), character, now - 30 * 60, now, owner, version, account, owner),
        )
        if not row:
            return ""
        saved = json.loads(row["result"])
        if (not saved.get("private") or saved.get("temporary") or saved.get("task_reference")
                or saved.get("conversation_id", character) != self.chat.context.conversation(runtime.character)
                or not is_chat_turn(saved)):
            return ""
        key = f"turn:{turn_id}"
        source = original_turn(runtime.store.db, character, key)
        if not source:
            return ""
        if not memory.history_turn_available((source["account"], character, source["character_version"]), key, owner):
            # A corrected turn can still identify the current preference without
            # supplying the superseded utterance as the call's topic.
            return key if memory.lookup_source(scope, "operator", key) else ""
        words = source["message"].strip()
        return words if not contains_memory_credential(words) else ""

    def tasks(self, call, grant):
        runtime = self.runtime
        rows = runtime.store.all(
            "SELECT request_id FROM operator_chat_turns WHERE character_id=? AND character_version=? "
            "AND json_extract(result,'$.owner_source')=? AND json_extract(result,'$.call_origin.id')=? "
            "AND json_extract(result,'$.execution_scope')=json(?) AND json_extract(result,'$.card.type')='agent_task' "
            "ORDER BY created_at,request_id",
            (grant[1], grant[2], self.chat.private_owner, call.ticket_hash, dump(grant)),
        )
        return [task for row in rows if (task := runtime.tasks.executable(row["request_id"]))]

    def receipt(self, request_id, origin, grant):
        row = self.chat.context.turn(str(request_id))
        if not row:
            return None
        saved = json.loads(row["result"])
        if (saved.get("call_origin") != origin or saved.get("execution_scope") != grant
                or saved.get("owner_source") != self.chat.private_owner):
            raise HTTPException(409, "这句话已绑定其他通话")
        card = saved.get("card") or {}
        return {
            "turn_id": request_id,
            "task_id": card.get("data", {}).get("id") or saved.get("task_reference"),
            "message": saved["reply_text"],
        }

    async def submit(self, request_id, words, source, grant, action, task):
        await self.chat.send(
            ChatTurn(
                request_id=request_id,
                message=words,
                call_scope=content_hash(grant),
                intent=ChatIntent(action=action, reference=task["id"] if task else None),
            ),
            call_origin=source,
            call_task=task,
        )
