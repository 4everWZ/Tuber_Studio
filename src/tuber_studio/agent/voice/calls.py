"""Private call lifecycle state, incoming call receipts, and live visual media source tracking."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import Field, StrictBool

from ...core.models import StrictModel, content_hash
from ...core.store import dump
from .control_specs import (
    DefaultCallAuthorizationPolicy,
    private_call_policy,
    save_private_call_policy,
)
from .policy import (
    STUDIO_CHANNEL,
    CallAuthorizationDecision,
    CallAuthorizationPolicy,
    CallContactPolicy,
    CallInitiationRequest,
    ContactDecision,
    DefaultCallContactPolicy,
    NativeCallCapability,
    PrivateCallPolicy,
    VisualCaptureState,
    VisualSourceKind,
    check_native_call_capability,
)


class MediaSourceState(StrictModel):
    """Live capture state for one visual media source (camera or screen)."""

    enabled: StrictBool = False
    state: VisualCaptureState = "off"
    source_id: str | None = Field(default=None, max_length=128)
    label: str = Field(default="", max_length=200)
    epoch: int = Field(default=0, strict=True, ge=0)
    updated_at: float = 0.0
    reason: str = Field(default="", max_length=200)


class ActiveMediaState(StrictModel):
    """Live media state owned by Line F for an active call."""

    audio: StrictBool = True
    camera: MediaSourceState = Field(default_factory=MediaSourceState)
    screen: MediaSourceState = Field(default_factory=MediaSourceState)
    active_visual_source: Literal["camera", "screen", "both"] | None = None


class MediaStateUpdate(StrictModel):
    """Explicit owner action or browser capture transition for camera/screen."""

    source: VisualSourceKind
    enabled: StrictBool
    state: VisualCaptureState
    source_id: str | None = Field(default=None, max_length=128)
    label: str = Field(default="", max_length=200)
    reason: str = Field(default="", max_length=200)


class CallActionReason(StrictModel):
    reason: str = Field(default="", max_length=200)


class MatterCompletion(StrictModel):
    outcome: str = Field(min_length=1, max_length=500)


class CallInitiationOutcome(StrictModel):
    """Structured outcome returned when requesting an incoming call."""

    accepted: bool
    duplicate: bool = False
    denied_by: Literal["contact_policy", "authorization_policy", "capability_missing", "call_busy"] | None = None
    reason: str = ""
    fallback_prohibited: bool = True
    join_link_sent: bool = False
    contact: ContactDecision | None = None
    authorization: CallAuthorizationDecision | None = None
    capability: NativeCallCapability | None = None
    call: dict[str, Any] | None = None


def _default_active_media() -> dict[str, Any]:
    return ActiveMediaState().model_dump()


def _compute_active_visual_source(media: dict[str, Any]) -> Literal["camera", "screen", "both"] | None:
    cam_live = bool(media.get("camera", {}).get("enabled")) and media.get("camera", {}).get("state") == "live"
    scr_live = bool(media.get("screen", {}).get("enabled")) and media.get("screen", {}).get("state") == "live"
    if cam_live and scr_live:
        return "both"
    if scr_live:
        return "screen"
    if cam_live:
        return "camera"
    return None


def install_calls(db: Any) -> None:
    """Create the private call lifecycle & receipt table (never stores transcript text)."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS private_call_sessions(
            call_id TEXT PRIMARY KEY,
            request_id TEXT NOT NULL,
            scope_hash TEXT NOT NULL,
            account_id TEXT NOT NULL,
            character_id TEXT NOT NULL,
            auth_version TEXT NOT NULL,
            channel TEXT NOT NULL,
            call_type TEXT NOT NULL,
            direction TEXT NOT NULL,
            state TEXT NOT NULL,
            reason TEXT NOT NULL,
            topic TEXT NOT NULL DEFAULT '',
            related_item_json TEXT,
            preferred_session TEXT,
            origin_session TEXT,
            requested_media_json TEXT NOT NULL,
            active_media_json TEXT NOT NULL,
            media_epoch INTEGER NOT NULL DEFAULT 0,
            accepted_at REAL NOT NULL,
            delivered_at REAL,
            responded_at REAL,
            response TEXT NOT NULL DEFAULT '',
            ended_at REAL,
            end_reason TEXT NOT NULL DEFAULT '',
            matter_completed_at REAL,
            matter_outcome TEXT NOT NULL DEFAULT '',
            expires_at REAL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            UNIQUE(scope_hash, request_id)
        )"""
    )


def _row_to_view(row: Any) -> dict[str, Any]:
    active_media = json.loads(row["active_media_json"]) if row["active_media_json"] else _default_active_media()
    return {
        "call_id": row["call_id"],
        "request_id": row["request_id"],
        "account_id": row["account_id"],
        "character_id": row["character_id"],
        "auth_version": row["auth_version"],
        "channel": row["channel"],
        "call_type": row["call_type"],
        "direction": row["direction"],
        "state": row["state"],
        "reason": row["reason"],
        "topic": row["topic"],
        "related_item": json.loads(row["related_item_json"]) if row["related_item_json"] else None,
        "preferred_session": row["preferred_session"],
        "origin_session": row["origin_session"],
        "requested_media": json.loads(row["requested_media_json"]) if row["requested_media_json"] else ["audio"],
        "active_media": active_media,
        "media_epoch": int(row["media_epoch"]),
        "receipts": {
            "accepted_at": row["accepted_at"],
            "delivered_at": row["delivered_at"],
            "responded_at": row["responded_at"],
            "response": row["response"] or None,
            "ended_at": row["ended_at"],
            "end_reason": row["end_reason"] or None,
            "matter_completed_at": row["matter_completed_at"],
            "matter_outcome": row["matter_outcome"] or None,
        },
        "expires_at": row["expires_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


class PrivateCallManager:
    """Owns studio call lifecycle, incoming call receipts, media source state, and live SSE broadcast."""

    def __init__(
        self,
        runtime: Any,
        *,
        contact_policy: CallContactPolicy | None = None,
        auth_policy: CallAuthorizationPolicy | None = None,
    ) -> None:
        self.runtime = runtime
        self.store = runtime.store
        install_calls(self.store.db)
        self.contact_policy: CallContactPolicy = contact_policy or DefaultCallContactPolicy()
        self.auth_policy: CallAuthorizationPolicy = auth_policy or DefaultCallAuthorizationPolicy(self.store)
        self._subscribers: set[asyncio.Queue[tuple[str, dict[str, Any]]]] = set()
        self._on_invalidate: Any = None

    def bind_contact_policy(self, policy: CallContactPolicy) -> None:
        """Attach C's contact planning evaluator."""
        self.contact_policy = policy

    def bind_authorization_policy(self, policy: CallAuthorizationPolicy) -> None:
        """Attach D's identity, quiet-hours, type, and channel authorization evaluator."""
        self.auth_policy = policy

    def bind_invalidation_hook(self, callback: Any) -> None:
        """Notify live call guards when authorization or call state invalidates an active call."""
        self._on_invalidate = callback

    def _scope(self) -> tuple[str, str, str]:
        grant = self.runtime.tasks.scope()
        account_id = str(grant[0] or "")
        character_id = str(grant[1] or self.runtime.character["id"])
        return account_id, character_id, content_hash(grant)

    def _emit(self, event: str, payload: dict[str, Any] | None = None, *, now: float | None = None) -> None:
        if not self._subscribers:
            return
        data = payload if payload is not None else self.current_snapshot(now=now)
        for queue in list(self._subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait((event, data))
            except asyncio.QueueFull:
                pass

    def _notify_guards(self) -> None:
        if callable(self._on_invalidate):
            self._on_invalidate()

    def policy(self) -> PrivateCallPolicy:
        return private_call_policy(self.store)

    def update_policy(self, patch: PrivateCallPolicy | dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
        updated, version = save_private_call_policy(self.store, patch)
        self.reconcile(now=now)
        self._notify_guards()
        self._emit("call_state")
        account_id, character_id, _ = self._scope()
        return {
            "policy": updated.model_dump(),
            "policy_version": version,
            "auth_version": self.auth_policy.current_auth_version(
                account_id=account_id, character_id=character_id
            ),
        }

    def has_active_or_ringing(self, *, now: float | None = None) -> bool:
        self.reconcile(now=now)
        _, _, scope_hash = self._scope()
        row = self.store.one(
            "SELECT call_id FROM private_call_sessions WHERE scope_hash=? AND state IN ('ringing', 'active') LIMIT 1",
            (scope_hash,),
        )
        return row is not None

    def reconcile(self, *, now: float | None = None) -> list[str]:
        """Expire overdue ringing calls and cancel calls invalidated by scope/auth changes."""
        ts = time.time() if now is None else float(now)
        account_id, character_id, scope_hash = self._scope()
        changed_ids: list[str] = []
        rows = self.store.all(
            "SELECT * FROM private_call_sessions WHERE state IN ('ringing', 'active')"
        )
        for row in rows:
            call_id = row["call_id"]
            if row["state"] == "ringing" and row["expires_at"] is not None and ts >= float(row["expires_at"]):
                self.store.execute(
                    """UPDATE private_call_sessions
                       SET state='missed', response='missed', responded_at=?, ended_at=?, end_reason='timeout',
                           active_media_json=?, media_epoch=media_epoch+1, updated_at=?
                       WHERE call_id=? AND state='ringing'""",
                    (float(row["expires_at"]), float(row["expires_at"]), dump(_default_active_media()), ts, call_id),
                )
                changed_ids.append(call_id)
                continue

            if row["scope_hash"] != scope_hash:
                self.store.execute(
                    """UPDATE private_call_sessions
                       SET state='cancelled', response=CASE WHEN response='' THEN 'cancelled' ELSE response END,
                           responded_at=COALESCE(responded_at, ?), ended_at=?, end_reason='scope_changed',
                           active_media_json=?, media_epoch=media_epoch+1, updated_at=?
                       WHERE call_id=? AND state IN ('ringing', 'active')""",
                    (ts, ts, dump(_default_active_media()), ts, call_id),
                )
                changed_ids.append(call_id)
                continue

            if row["direction"] == "incoming":
                auth = self.auth_policy.authorize_call(
                    account_id=account_id,
                    character_id=character_id,
                    channel=row["channel"],
                    call_type=row["call_type"],
                    session_id=row["preferred_session"] or row["origin_session"],
                    auth_version=row["auth_version"],
                    now=ts,
                )
                if not auth.allowed:
                    self.store.execute(
                        """UPDATE private_call_sessions
                           SET state='cancelled', response=CASE WHEN response='' THEN 'cancelled' ELSE response END,
                               responded_at=COALESCE(responded_at, ?), ended_at=?, end_reason=?,
                               active_media_json=?, media_epoch=media_epoch+1, updated_at=?
                           WHERE call_id=? AND state IN ('ringing', 'active')""",
                        (ts, ts, auth.reason or "authorization_revoked", dump(_default_active_media()), ts, call_id),
                    )
                    changed_ids.append(call_id)
        if changed_ids:
            self._notify_guards()
            self._emit("call_state", now=ts)
        return changed_ids

    def initiate_incoming(
        self, request: CallInitiationRequest, *, now: float | None = None
    ) -> CallInitiationOutcome:
        """Run C contact policy, D authorization, and native capability check before ringing."""
        ts = time.time() if now is None else float(now)
        self.reconcile(now=ts)
        account_id, character_id, scope_hash = self._scope()

        existing = self.store.one(
            "SELECT * FROM private_call_sessions WHERE scope_hash=? AND request_id=?",
            (scope_hash, request.request_id),
        )
        if existing is not None:
            return CallInitiationOutcome(
                accepted=True,
                duplicate=True,
                reason="duplicate_request",
                call=_row_to_view(existing),
            )

        contact = self.contact_policy.evaluate_call_contact(
            account_id=account_id,
            character_id=character_id,
            request=request,
            now=ts,
        )
        if not contact.allowed:
            return CallInitiationOutcome(
                accepted=False,
                denied_by="contact_policy",
                reason=contact.reason or "contact_denied",
                contact=contact,
            )

        session_id = request.preferred_session or request.origin_session
        auth = self.auth_policy.authorize_call(
            account_id=account_id,
            character_id=character_id,
            channel=request.channel,
            call_type=request.call_type,
            session_id=session_id,
            auth_version=request.auth_version,
            now=ts,
        )
        if not auth.allowed:
            return CallInitiationOutcome(
                accepted=False,
                denied_by="authorization_policy",
                reason=auth.reason or "authorization_denied",
                contact=contact,
                authorization=auth,
            )

        capability = check_native_call_capability(self.runtime, request.channel, request.requested_media)
        if not capability.supported:
            return CallInitiationOutcome(
                accepted=False,
                denied_by="capability_missing",
                reason=capability.reason or "native_call_capability_missing",
                fallback_prohibited=True,
                join_link_sent=False,
                contact=contact,
                authorization=auth,
                capability=capability,
            )

        busy = self.store.one(
            "SELECT call_id FROM private_call_sessions WHERE scope_hash=? AND state IN ('ringing', 'active') LIMIT 1",
            (scope_hash,),
        )
        if busy is not None:
            return CallInitiationOutcome(
                accepted=False,
                denied_by="call_busy",
                reason="call_already_in_progress",
                contact=contact,
                authorization=auth,
                capability=capability,
            )

        call_id = f"call_{uuid4().hex[:16]}"
        expires_at = request.expires_at if request.expires_at is not None else ts + request.ttl_seconds
        if expires_at <= ts:
            raise HTTPException(422, "来电有效时间已过")
        delivered_at = ts if request.channel == STUDIO_CHANNEL else None
        # Authorized dialing NEVER enables camera or screen capture automatically.
        active_media = _default_active_media()
        self.store.execute(
            """INSERT INTO private_call_sessions(
                call_id, request_id, scope_hash, account_id, character_id, auth_version,
                channel, call_type, direction, state, reason, topic, related_item_json,
                preferred_session, origin_session, requested_media_json, active_media_json,
                media_epoch, accepted_at, delivered_at, responded_at, response, ended_at,
                end_reason, matter_completed_at, matter_outcome, expires_at, created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                call_id,
                request.request_id,
                scope_hash,
                account_id,
                character_id,
                auth.auth_version,
                request.channel,
                request.call_type,
                "incoming",
                "ringing",
                request.reason,
                request.topic,
                dump(request.related_item) if request.related_item is not None else None,
                request.preferred_session,
                request.origin_session,
                dump(request.requested_media),
                dump(active_media),
                0,
                ts,
                delivered_at,
                None,
                "",
                None,
                "",
                None,
                "",
                expires_at,
                ts,
                ts,
            ),
        )
        view = self.get_call(call_id, now=ts)
        self._emit("call_ringing", now=ts)
        return CallInitiationOutcome(
            accepted=True,
            reason="ringing",
            contact=contact,
            authorization=auth,
            capability=capability,
            call=view,
        )

    def register_outgoing(self, *, topic: str = "", temporary: bool = False, now: float | None = None) -> dict[str, Any]:
        """Track an owner-initiated studio call so media source state and hangup share one state machine."""
        ts = time.time() if now is None else float(now)
        self.reconcile(now=ts)
        account_id, character_id, scope_hash = self._scope()
        auth_version = self.auth_policy.current_auth_version(account_id=account_id, character_id=character_id)
        call_id = f"call_{uuid4().hex[:16]}"
        request_id = f"outgoing_{call_id}"
        active_media = _default_active_media()
        self.store.execute(
            """INSERT INTO private_call_sessions(
                call_id, request_id, scope_hash, account_id, character_id, auth_version,
                channel, call_type, direction, state, reason, topic, related_item_json,
                preferred_session, origin_session, requested_media_json, active_media_json,
                media_epoch, accepted_at, delivered_at, responded_at, response, ended_at,
                end_reason, matter_completed_at, matter_outcome, expires_at, created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                call_id,
                request_id,
                scope_hash,
                account_id,
                character_id,
                auth_version,
                STUDIO_CHANNEL,
                "companion",
                "outgoing",
                "active",
                "owner_initiated" if not temporary else "owner_temporary_call",
                "" if temporary else topic,
                None,
                None,
                None,
                dump(["audio"]),
                dump(active_media),
                0,
                ts,
                ts,
                ts,
                "answered",
                None,
                "",
                None,
                "",
                None,
                ts,
                ts,
            ),
        )
        view = self.get_call(call_id, now=ts)
        self._emit("call_state", now=ts)
        return view

    def _require_scoped_row(self, call_id: str, *, now: float | None = None) -> Any:
        self.reconcile(now=now)
        _, _, scope_hash = self._scope()
        row = self.store.one(
            "SELECT * FROM private_call_sessions WHERE call_id=? AND scope_hash=?",
            (call_id, scope_hash),
        )
        if row is None:
            raise HTTPException(404, "未找到对应通话记录")
        return row

    def get_call(self, call_id: str, *, now: float | None = None) -> dict[str, Any]:
        return _row_to_view(self._require_scoped_row(call_id, now=now))

    def verify_active_call(self, call_id: str, *, now: float | None = None) -> dict[str, Any]:
        row = self._require_scoped_row(call_id, now=now)
        if row["state"] != "active":
            raise HTTPException(409, "通话已结束或尚未接通，请重新连接")
        return _row_to_view(row)

    def answer_call(self, call_id: str, *, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        row = self._require_scoped_row(call_id, now=ts)
        if row["state"] != "ringing":
            raise HTTPException(409, f"当前来电状态为 {row['state']}，无法接听")
        # Accepting a call NEVER enables camera or screen capture automatically.
        active_media = _default_active_media()
        self.store.execute(
            """UPDATE private_call_sessions
               SET state='active', response='answered', responded_at=?,
                   delivered_at=COALESCE(delivered_at, ?),
                   active_media_json=?, updated_at=?
               WHERE call_id=? AND state='ringing'""",
            (ts, ts, dump(active_media), ts, call_id),
        )
        view = self.get_call(call_id, now=ts)
        self._emit("call_state", now=ts)
        return view

    def reject_call(self, call_id: str, *, reason: str = "owner_rejected", now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        row = self._require_scoped_row(call_id, now=ts)
        if row["state"] != "ringing":
            raise HTTPException(409, f"当前来电状态为 {row['state']}，无法拒绝")
        self.store.execute(
            """UPDATE private_call_sessions
               SET state='rejected', response='rejected', responded_at=?, ended_at=?,
                   end_reason=?, active_media_json=?, media_epoch=media_epoch+1, updated_at=?
               WHERE call_id=? AND state='ringing'""",
            (ts, ts, reason or "owner_rejected", dump(_default_active_media()), ts, call_id),
        )
        view = self.get_call(call_id, now=ts)
        self._emit("call_state", now=ts)
        return view

    def end_call(self, call_id: str, *, reason: str = "owner_hangup", now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        row = self._require_scoped_row(call_id, now=ts)
        if row["state"] in {"ended", "rejected", "missed", "cancelled"}:
            return _row_to_view(row)
        self.store.execute(
            """UPDATE private_call_sessions
               SET state='ended', ended_at=?, end_reason=?,
                   active_media_json=?, media_epoch=media_epoch+1, updated_at=?
               WHERE call_id=? AND state IN ('ringing', 'active')""",
            (ts, reason or "owner_hangup", dump(_default_active_media()), ts, call_id),
        )
        view = self.get_call(call_id, now=ts)
        self._notify_guards()
        self._emit("call_state", now=ts)
        return view

    def update_media_state(
        self, call_id: str, patch: MediaStateUpdate, *, now: float | None = None
    ) -> dict[str, Any]:
        """Update camera or screen capture state and increment media_epoch on every transition."""
        ts = time.time() if now is None else float(now)
        row = self._require_scoped_row(call_id, now=ts)
        if row["state"] != "active":
            raise HTTPException(409, "仅在已接通通话中可更新画面来源状态")
        media = json.loads(row["active_media_json"]) if row["active_media_json"] else _default_active_media()
        next_epoch = int(row["media_epoch"]) + 1
        media[patch.source] = MediaSourceState(
            enabled=bool(patch.enabled and patch.state in {"requesting", "live"}),
            state=patch.state,
            source_id=patch.source_id if patch.enabled else None,
            label=patch.label if patch.enabled else "",
            epoch=next_epoch,
            updated_at=ts,
            reason=patch.reason,
        ).model_dump()
        media["active_visual_source"] = _compute_active_visual_source(media)
        self.store.execute(
            """UPDATE private_call_sessions
               SET active_media_json=?, media_epoch=?, updated_at=?
               WHERE call_id=? AND state='active'""",
            (dump(media), next_epoch, ts, call_id),
        )
        view = self.get_call(call_id, now=ts)
        self._emit("call_state", now=ts)
        return view

    def complete_matter(self, call_id: str, *, outcome: str, now: float | None = None) -> dict[str, Any]:
        """Record matter completion separately from call acceptance, delivery, and response."""
        ts = time.time() if now is None else float(now)
        self._require_scoped_row(call_id, now=ts)
        cleaned = outcome.strip()
        if not cleaned:
            raise HTTPException(422, "请填写事项完成说明")
        self.store.execute(
            """UPDATE private_call_sessions
               SET matter_completed_at=?, matter_outcome=?, updated_at=?
               WHERE call_id=?""",
            (ts, cleaned, ts, call_id),
        )
        view = self.get_call(call_id, now=ts)
        self._emit("call_state", now=ts)
        return view

    def current_snapshot(self, *, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        self.reconcile(now=ts)
        account_id, character_id, scope_hash = self._scope()
        ringing_row = self.store.one(
            "SELECT * FROM private_call_sessions WHERE scope_hash=? AND state='ringing' ORDER BY created_at DESC LIMIT 1",
            (scope_hash,),
        )
        active_row = self.store.one(
            "SELECT * FROM private_call_sessions WHERE scope_hash=? AND state='active' ORDER BY updated_at DESC LIMIT 1",
            (scope_hash,),
        )
        recent_rows = self.store.all(
            """SELECT * FROM private_call_sessions
               WHERE scope_hash=? AND state IN ('missed', 'rejected', 'ended', 'cancelled')
               ORDER BY updated_at DESC LIMIT 10""",
            (scope_hash,),
        )
        return {
            "ringing": _row_to_view(ringing_row) if ringing_row else None,
            "active": _row_to_view(active_row) if active_row else None,
            "recent": [_row_to_view(item) for item in recent_rows],
            "policy": self.policy().model_dump(),
            "auth_version": self.auth_policy.current_auth_version(
                account_id=account_id, character_id=character_id
            ),
        }

    async def events(self):
        """Server-Sent Events generator pushing incoming call and call-state updates."""
        queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=16)
        self._subscribers.add(queue)
        try:
            yield f"event: ready\ndata: {dump(self.current_snapshot())}\n\n"
            while True:
                try:
                    event_name, payload = await asyncio.wait_for(queue.get(), timeout=2.0)
                    yield f"event: {event_name}\ndata: {dump(payload)}\n\n"
                except TimeoutError:
                    # Periodically reconcile ringing expirations so missed transitions push promptly.
                    expired = self.reconcile()
                    if not expired:
                        yield ": keepalive\n\n"
        finally:
            self._subscribers.discard(queue)
