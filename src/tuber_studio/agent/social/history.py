"""Read one authorized social timeline. Topic links carry no original conversation text."""

import json

from ...core.meter import count_json_tokens
from ...core.models import content_hash
from ...core.store import dump
from ...persona.interaction import Interaction


def history_before(service, thread, account, seq):
    rows = service.store.all(
        """SELECT id,direction,sender,text,at,wire_id,quote,reply_to,audit,voice FROM social_messages
        WHERE thread=? AND rowid<? AND grant=? AND text<>'' AND
          ((direction='in' AND source_kind IN ('user','group') AND state NOT IN ('blocked','command','discarded'))
           OR (direction='out' AND state='verified' AND receipt<>''))
        ORDER BY rowid""",
        (thread["id"], seq, service.guard_key(thread, account)),
    )
    messages, wire, incoming = [], {}, []
    for row in rows:
        outbound = row["direction"] == "out"
        source = row["id"]
        entry = {"source": source, "direction": row["direction"], "sender": row["sender"], "at": row["at"]}
        if row["voice"]:
            entry["voice_transcript"] = True
        if not outbound:
            incoming.append((source, row["sender"], row["wire_id"]))
        if target := row["reply_to"] or wire.get(row["quote"]):
            entry["reply_to"] = target
        audit = json.loads(row["audit"] or "{}")
        # Never retain original text or transitive grants from a private derived reply.
        if outbound and any(audit.get(k) for k in ("sharing", "linked_sources", "owner_binding", "fictional_life")):
            entry["unavailable"] = True
        else:
            entry["text"] = row["text"]
        wire[row["wire_id"]] = source if row["wire_id"] not in wire else None
        messages.append(entry)
    return messages, wire, incoming


def dialogue(service, thread, account, current):
    messages, wire, sources = history_before(service, thread, account, current["seq"])
    stamp = {"before": current["seq"], "revision": content_hash(messages)}
    links = Interaction(service.store).topic_links(
        channel=thread["channel"], account=service.scope()[0], character=service.runtime.character["id"],
        thread=thread["id"], sources=sources,
    )
    reference = wire.get(current["quote"]) if current["quote"] else None
    labels = {}
    for item in messages:
        if link := links.get(item["source"]) or links.get(item.get("reply_to")):
            topic, due = link
            item["topic"] = labels.setdefault(topic, len(labels) + 1)
            if due and item["direction"] == "in":
                item["pending"] = True
        if item["source"] == reference:
            item["referenced"] = True
    return messages, stamp


async def prepare_decision(runtime, message, payload, schema, output):
    """Meter the authorized timeline and linked excerpts with the actual decision schema."""
    provider = runtime.operation_llm
    if not getattr(provider, "uses_model_card", False):
        return [message, {"role": "user", "content": dump(payload)}]
    body = dict(payload)
    history = []
    if isinstance(body.get("shared_memory"), list):
        history.extend([[{"role": "user", "content": dump({"authorized_excerpt": text})}]
                        for text in body.pop("shared_memory")])
    for entry in body.pop("conversation", []):
        if entry.get("referenced"):
            body["referenced_message"] = entry
            continue
        role = "assistant" if entry["direction"] == "out" else "user"
        history.append([{"role": role, "content": dump(entry), "_source_id": entry["source"]}])

    async def count(items):
        return await count_json_tokens(provider, items, schema, max_tokens=output)

    return await runtime.operation_context.prepare_transcript(
        None, runtime.character, [message], history, [{"role": "user", "content": dump(body)}],
        count_tokens=count, output_tokens=output, provider=provider, persist=False,
    )
