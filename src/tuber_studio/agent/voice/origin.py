"""Verify the machine transcript independently of an owner's editable confirmation."""

from fastapi import HTTPException
from pydantic import Field

from ...core.models import StrictModel
from ...infra.inference.realtime_voice import (
    VoiceOriginError,
    build_ticket_context,
    sign_voice_fields,
    verify_call_signature,
    verify_voice_origin,
)


class CallOrigin(StrictModel):
    ticket_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    scope_signature: str = Field(pattern=r"^[a-f0-9]{64}$")


def verify_call(origin, key, scope):
    try:
        verify_call_signature(origin.ticket_hash, origin.scope_signature, key, scope)
    except VoiceOriginError as exc:
        raise HTTPException(409, str(exc)) from None


class VoiceOrigin(CallOrigin):
    machine_text: str = Field(min_length=1, max_length=2000)
    capture_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    samples: int = Field(strict=True, gt=0, le=240000)
    receipt: str = Field(pattern=r"^[a-f0-9]{64}$")
    transcript_receipt: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


def sign(key, fields):
    return sign_voice_fields(key, fields)


def ticket_context(key, ticket, scope):
    return build_ticket_context(key, ticket, scope)


def verify_origin(origin, key, scope, *, for_routing=False):
    verify_call(origin, key, scope)
    try:
        verify_voice_origin(
            ticket_hash=origin.ticket_hash,
            scope_signature=origin.scope_signature,
            capture_id=origin.capture_id,
            samples=origin.samples,
            machine_text=origin.machine_text,
            receipt=origin.receipt,
            transcript_receipt=origin.transcript_receipt,
            key=key,
            scope=scope,
            for_routing=for_routing,
        )
    except VoiceOriginError as exc:
        raise HTTPException(409, str(exc)) from None


def install(db):
    # Store no conversation words, transcript hashes, raw tickets or caller-provided IDs.
    db.execute("""CREATE TABLE IF NOT EXISTS private_voice_playback(
        scope_hash TEXT NOT NULL, ticket_hash TEXT NOT NULL, item_key TEXT NOT NULL,
        segment INTEGER NOT NULL, end_ms INTEGER NOT NULL, sentence_count INTEGER NOT NULL,
        confirmed_at REAL NOT NULL, PRIMARY KEY(ticket_hash,item_key,segment))""")
    db.execute("""CREATE TABLE IF NOT EXISTS confirmed_voice_origins(
        item_id INTEGER NOT NULL, source_key TEXT NOT NULL, machine_text TEXT NOT NULL,
        capture_id TEXT NOT NULL, samples INTEGER NOT NULL, receipt TEXT NOT NULL, ticket_hash TEXT NOT NULL,
        PRIMARY KEY(item_id,source_key), FOREIGN KEY(item_id,source_key)
        REFERENCES memory_sources(item_id,source_key) ON DELETE CASCADE)""")


def save(db, item_id, source_key, origin):
    db.execute("""INSERT OR IGNORE INTO confirmed_voice_origins
        (item_id,source_key,machine_text,capture_id,samples,receipt,ticket_hash) VALUES(?,?,?,?,?,?,?)""",
        (item_id, source_key, origin.machine_text, origin.capture_id, origin.samples, origin.receipt, origin.ticket_hash))


def attach(store, item):
    origin = store.one("""SELECT machine_text,capture_id,samples FROM confirmed_voice_origins
                          WHERE item_id=? AND source_key=?""", (item["id"], item["source_key"]))
    if origin:
        item["voice_origin"] = dict(origin) | {"owner_edited": item["quote"] != origin["machine_text"]}
    return item
