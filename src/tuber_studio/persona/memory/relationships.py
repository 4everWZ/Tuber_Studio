"""One OC/user relationship across channels; updates are FSM-owned and bounded."""

from __future__ import annotations

import hashlib
import json
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from typing import Any

from ...core.store import dump
from ..runtime.live_topics import LiveTopicMood
from ..runtime.models import (
    CandidateBelief,
    FSMRules,
    RelationshipState,
    SemanticEvent,
)
from ..runtime.reducer import (
    admit_verified_interaction,
    apply_semantic_event,
    event_receipt_id,
    merge_relationship_states,
    migrate_legacy_affinity,
    reconcile_beliefs,
    record_verified_session,
)
from .live_encounters import (
    LiveEncounterStore,
    compute_fade_factor,
    is_memory_enabled,
    observe_live_durable,
)
from .relationship_models import (
    _STATE_FIELDS,
)
from .relationship_models import (
    FAMILIAR_AFFINITY_THRESHOLD as FAMILIAR_AFFINITY_THRESHOLD,
)
from .relationship_models import (
    FAMILIAR_TIERS as FAMILIAR_TIERS,
)
from .relationship_models import (
    LIVE_SCORE_LIMIT as LIVE_SCORE_LIMIT,
)
from .relationship_models import (
    LIVE_SCORE_TTL as LIVE_SCORE_TTL,
)
from .relationship_models import (
    SCORE_COOLDOWN as SCORE_COOLDOWN,
)
from .relationship_models import (
    SCORE_DAILY_LIMIT as SCORE_DAILY_LIMIT,
)
from .relationship_models import (
    OwnerRelationshipScope as OwnerRelationshipScope,
)
from .relationship_models import (
    OwnerRelationshipView as OwnerRelationshipView,
)
from .relationship_models import (
    ProfileEntry as ProfileEntry,
)
from .relationship_models import (
    UserProfile as UserProfile,
)
from .relationship_models import (
    default_fsm_rules as _default_rules,
)
from .relationship_models import (
    is_familiar as is_familiar,
)
from .relationship_signals import (
    _signal_to_semantic_event,
)
from .relationship_signals import (
    detect_memory_opt_out_command as detect_memory_opt_out_command,
)
from .relationship_signals import (
    detect_negative_sentiment as detect_negative_sentiment,
)
from .relationship_signals import (
    detect_positive_sentiment as detect_positive_sentiment,
)
from .relationship_world import (
    DEFAULT_OWNER_TIER as DEFAULT_OWNER_TIER,
)
from .relationship_world import audience_for, interaction_audience, project_relationship
from .sharing import linked_actors


class Relationships:
    is_familiar = staticmethod(is_familiar)

    def __init__(self, store, *, rules: FSMRules | None = None):
        self.store = store
        self._live_scores: OrderedDict[tuple[str, ...], dict[str, Any]] = OrderedDict()
        self._rules = rules or _default_rules()
        self._live_topics = LiveTopicMood(self._rules)
        self._live_encounters = LiveEncounterStore(store)
        self._channels = None
        store.execute(
            "CREATE TABLE IF NOT EXISTS relation_events(character_id TEXT,user_id INTEGER,source_id TEXT,content_hash TEXT,delta INTEGER,created_at REAL,PRIMARY KEY(character_id,user_id,source_id))"
        )
        store.execute(
            "CREATE TABLE IF NOT EXISTS account_relations(account_id TEXT,character_id TEXT,user_id INTEGER,data TEXT NOT NULL,PRIMARY KEY(account_id,character_id,user_id))"
        )
        store.execute(
            "CREATE TABLE IF NOT EXISTS account_relation_events(account_id TEXT,character_id TEXT,user_id INTEGER,source_id TEXT,content_hash TEXT,delta INTEGER,created_at REAL,PRIMARY KEY(account_id,character_id,user_id,source_id))"
        )

    def bind_channels(self, registry):
        self._channels = registry

    @staticmethod
    def stage(tier_or_affinity: str | int) -> str:
        rules = _default_rules()
        if isinstance(tier_or_affinity, str):
            upper = tier_or_affinity.strip().upper()
            if upper in rules.tiers:
                return rules.tiers[upper].label
        try:
            migrated = migrate_legacy_affinity(int(tier_or_affinity))
            return rules.tiers[migrated.tier].label
        except (TypeError, ValueError):
            return rules.tiers["STRANGER"].label

    @staticmethod
    def strategy_hint(tier_or_affinity: str | int) -> str:
        rules = _default_rules()
        if isinstance(tier_or_affinity, str):
            upper = tier_or_affinity.strip().upper()
            if upper in rules.tiers:
                return rules.tiers[upper].strategy_hint
        try:
            migrated = migrate_legacy_affinity(int(tier_or_affinity))
            return rules.tiers[migrated.tier].strategy_hint
        except (TypeError, ValueError):
            return rules.tiers["STRANGER"].strategy_hint

    def _state_from_data(self, data: dict[str, Any], *, actor_key: str = "default") -> RelationshipState:
        resolved_actor = actor_key or "default"
        if isinstance(data, dict) and data.get("schema_version") == 2:
            payload = {k: v for k, v in data.items() if k in _STATE_FIELDS}
            if not str(payload.get("actor_key") or "").strip():
                payload["actor_key"] = resolved_actor
            return RelationshipState.model_validate(payload)
        if isinstance(data, dict) and "affinity" in data:
            return migrate_legacy_affinity(
                int(data.get("affinity", 0) or 0),
                actor_key=resolved_actor,
                verified_sessions=data.get("verified_sessions"),
                now=data.get("updated_at"),
            )
        return RelationshipState(actor_key=resolved_actor)

    @staticmethod
    def _dump_state(existing: dict[str, Any], state: RelationshipState) -> dict[str, Any]:
        merged = dict(existing or {})
        merged.pop("affinity", None)
        merged.update(state.model_dump(mode="json"))
        return merged

    def _view_from_state(self, state: RelationshipState, data: dict[str, Any]) -> dict[str, Any]:
        if data.get("personalization_enabled") is False:
            return {}
        tier_rule = self._rules.tiers[state.tier]
        verified_beliefs = [
            {
                "belief_id": b.belief_id,
                "subject": b.subject,
                "claim": b.claim,
                "status": b.status,
            }
            for b in state.beliefs
            if b.status == "verified" and b.audience == "public"
        ]
        result: dict[str, Any] = {
            "tier": state.tier,
            "stage": tier_rule.label,
            "strategy_hint": tier_rule.strategy_hint,
            "verified_sessions": state.verified_sessions,
            "verified_beliefs": verified_beliefs,
            "nickname": data.get("nickname", ""),
        }
        if data.get("profile_confirmed_at"):
            for key in ("preferences", "important_events"):
                if data.get(key):
                    result[key] = data[key]
        return result

    def sharing_status(self, account_id, character_id, platform, uid):
        data = self._user_data(account_id, character_id, platform, uid)
        return {
            "enabled": data.get("personalization_enabled") is not False,
            "revision": data.get("opt_out_updated_at"),
        }

    def view(self, character_id, platform, uid, name="", *, account_id=""):
        if not uid:
            return {}
        data = self._user_data(account_id, character_id, platform, uid)
        if data.get("personalization_enabled") is False:
            return {}
        state = self._state_from_data(data, actor_key=f"{platform}:{uid}")
        return self._view_from_state(state, data)

    def world_view(
        self, character_id, platform, uid, *, account_id="", owner=False, now=None,
        character=None, private_owner=None, channel="comment_reply", session_id=None,
    ) -> dict:
        """Resolve current, authorized bindings on read. Never merge stored per-channel profiles."""
        scoped = bool(uid and (account_id or channel != "live"))
        data = self._user_data(account_id, character_id, platform, uid) if scoped else {}
        peers = ()
        linked_owner = False
        if account_id and character and character.get("id") == character_id and uid:
            peers = linked_actors(character, platform, uid, private_owner, self._channels)
            linked_owner = bool(peers)
            if not peers and hasattr(self._channels, "relationship_links"):
                peers = self._channels.relationship_links(character).get((platform, uid), ())
        now_ts = time.time() if now is None else float(now)
        impression = (
            self.live_impression(
                character_id,
                platform,
                uid,
                account_id=account_id,
                now=now_ts,
                private_owner=private_owner,
            )
            if scoped and account_id and data.get("personalization_enabled") is not False
            else {}
        )
        return self._project_actor(
            platform, uid, data, peers, lambda actor: self._user_data(account_id, character_id, *actor),
            owner=owner, linked_owner=linked_owner, now=now_ts, channel=channel,
            live_key=(session_id, str(account_id), character_id, platform, uid) if session_id else None,
            impression=impression,
        )

    def world_people(self, character, account, memory, now):
        """One joined read and one verified identity group per overview, regardless of audience size."""
        char = character["id"]
        scope = self.owner_scope(character, account, memory)
        owner_key = (scope.platform, scope.uid) if scope else None
        group = ()
        if account and scope:
            group = (owner_key, *linked_actors(character, *owner_key, memory.private_owner, self._channels))
        table = "account_relations" if account else "relations"
        where = " AND r.account_id=?" if account else ""
        rows = self.store.all(
            f"SELECT u.platform, u.platform_user_id, u.display_name, r.data FROM {table} r "
            f"JOIN users u ON u.id=r.user_id WHERE r.character_id=?{where} ORDER BY r.rowid DESC",
            (char, account) if account else (char,),
        )
        names = {owner_key: "号主"} if owner_key else {}
        data = {}
        for row in rows:
            key = row["platform"], row["platform_user_id"]
            data[key] = json.loads(row["data"])
            if row["platform"] != "studio":
                names.setdefault(key, row["display_name"])
        links = self._channels.relationship_links(character) if hasattr(self._channels, "relationship_links") else {}
        for key, name in names.items():
            peers = [peer for peer in group if peer != key] if key in group else links.get(key, ())
            view = self._project_actor(
                *key, data.get(key, {}), peers, lambda actor: data.get(actor, {}),
                owner=key == owner_key, linked_owner=key in group, now=now, channel="comment_reply",
            )
            if view["enabled"]:
                platform, uid = key
                yield name, platform, "" if platform == "studio" else uid, view

    def _project_actor(
        self, platform, uid, data, peers, lookup, *, owner, linked_owner, now, channel,
        live_key=None, impression=None,
    ):
        if not uid or data.get("personalization_enabled") is False:
            return {
                "enabled": False, "owner": owner, "tier": "", "stage": "", "cues": [],
                "axes": {}, "verified_sessions": 0, "sources": [],
            }
        now_ts = time.time() if now is None else float(now)
        local = self._state_from_data(data, actor_key=f"{platform}:{uid}")
        if not owner and not linked_owner and ("schema_version" in data or "affinity" in data):
            last_at = float(data.get("updated_at") or local.updated_at or now_ts)
            factor = compute_fade_factor(now_ts - last_at)
            if factor < 1.0 and local.axes.familiarity > 0:
                local = local.model_copy(
                    update={"axes": local.axes.model_copy(update={"familiarity": round(local.axes.familiarity * factor, 4)})}
                )
        states = [local] if "schema_version" in data or "affinity" in data else []
        if live_key and channel == "live" and not data:
            entry = self._live_record(live_key, now_ts, actor_key=local.actor_key)
            if entry["recent"]:
                states.append(entry["state"])
        if impression and not owner:
            imp_state = self._live_encounters.to_relationship_state(
                impression, self._rules, actor_key=local.actor_key, now=now_ts
            )
            if imp_state is not None:
                states.append(imp_state)
        for peer_platform, peer_uid in dict.fromkeys(peers):
            peer = lookup((peer_platform, peer_uid))
            if peer.get("personalization_enabled") is False:
                continue
            if "schema_version" in peer or "affinity" in peer:
                states.append(self._state_from_data(peer, actor_key=f"{peer_platform}:{peer_uid}"))
        return project_relationship(
            merge_relationship_states(states or [local], self._rules), self._rules,
            owner=owner, linked_owner=linked_owner, now=now_ts,
            audience="owner" if owner else interaction_audience(channel), local=local,
        )

    def prompt_directive_view(
        self,
        character_id: str,
        platform: str,
        uid: str | None,
        *,
        account_id: str = "",
        character=None,
        private_owner=None,
        channel="comment_reply",
    ) -> dict[str, Any]:
        """Return discrete prompt-safe relationship summary (ZERO raw floats or numeric scores)."""
        if not uid:
            return {}
        data = self._user_data(account_id, character_id, platform, uid)
        if data.get("personalization_enabled") is False:
            return {}
        state = self._state_from_data(data, actor_key=f"{platform}:{uid}")
        projection = self.world_view(
            character_id, platform, uid, account_id=account_id, channel=channel,
            character=character, private_owner=private_owner,
        )
        tier_rule = self._rules.tiers[projection["tier"]]
        audience = interaction_audience(channel)
        verified_beliefs = [
            {"subject": b.subject, "claim": b.claim}
            for b in state.beliefs
            if b.status == "verified" and b.audience in {"public", audience}
        ]
        result: dict[str, Any] = {
            "tier": projection["tier"],
            "cues": projection["cues"],
            "stage": tier_rule.label,
            "strategy_hint": tier_rule.strategy_hint,
            "nickname": data.get("nickname", ""),
            "verified_beliefs": verified_beliefs,
        }
        if data.get("profile_confirmed_at"):
            for key in ("preferences", "important_events"):
                if data.get(key):
                    result[key] = list(data[key])
        return result

    def state_for(
        self,
        character_id: str,
        platform: str,
        uid: str | None,
        *,
        account_id: str = "",
    ) -> RelationshipState:
        """Read current RelationshipState (migrating legacy rows in-memory without DB write)."""
        if not uid:
            return RelationshipState(actor_key="default")
        data = self._user_data(account_id, character_id, platform, uid)
        if data.get("personalization_enabled") is False:
            return RelationshipState(actor_key=f"{platform}:{uid}")
        return self._state_from_data(data, actor_key=f"{platform}:{uid}")

    def _user_data(self, account_id, character_id, platform, uid):
        user = self.store.one("SELECT id FROM users WHERE platform=? AND platform_user_id=?", (platform, uid))
        return self._data(account_id, character_id, user["id"]) if user else {}

    def _owner_data(self, character, account_id, memory):
        if not memory.private_owner:
            return None, {}
        account_id = str(account_id or "")
        character_id, version = character["id"], character["version"]
        preference = memory.preference((account_id, character_id, version))
        if not preference["enabled"]:
            return None, {}
        local = ("studio", memory.private_owner)
        endpoints = linked_actors(character, *local, memory.private_owner, self._channels)
        platform, uid = endpoints[0] if endpoints else local
        data = self._user_data(account_id, character_id, platform, uid)
        if data.get("personalization_enabled") is False:
            return None, {}
        scope = OwnerRelationshipScope(
            account_id, character_id, version, memory.private_owner, platform, uid,
            preference["revision"], data.get("profile_revision"),
        )
        return scope, data

    def owner_scope(self, character, account_id, memory) -> OwnerRelationshipScope | None:
        """Recheck a regular turn's grant without projecting beliefs or reading transient affect."""
        return self._owner_data(character, account_id, memory)[0]

    def owner_view(self, character, account_id, memory, *, temporary=False, affect=None) -> OwnerRelationshipView:
        """Resolve private text, call and observer state against the same authorized owner."""
        if temporary:
            return OwnerRelationshipView()
        scope, data = self._owner_data(character, account_id, memory)
        if scope is None:
            return OwnerRelationshipView()
        state = self._state_from_data(data, actor_key=f"{scope.platform}:{scope.uid}")
        projection = self.world_view(
            scope.character_id, scope.platform, scope.uid, account_id=scope.account_id,
            character=character, private_owner=memory.private_owner, owner=True,
        )
        return OwnerRelationshipView(
            scope=scope,
            tier=projection["tier"],
            cues=tuple(projection["cues"]),
            affect_projection=affect.project_directive(scope.affect_key) if affect is not None else None,
            verified_beliefs=tuple(
                b for b in state.beliefs if b.status == "verified" and b.audience in {"owner", "public"}
            ),
        )

    def profile(self, account_id, character_id, platform, uid):
        data = self._user_data(account_id, character_id, platform, uid)
        confirmed_at = data.get("profile_confirmed_at")
        disabled = data.get("personalization_enabled") is False
        state = (
            RelationshipState(actor_key=f"{platform}:{uid}")
            if disabled
            else self._state_from_data(data, actor_key=f"{platform}:{uid}")
        )
        tier_rule = self._rules.tiers[state.tier]
        verified_beliefs = [
            {
                "belief_id": b.belief_id,
                "subject": b.subject,
                "claim": b.claim,
                "status": b.status,
            }
            for b in state.beliefs
            if b.status == "verified"
        ]
        return {
            "personalization_enabled": data.get("personalization_enabled", True),
            "nickname": data.get("nickname", ""),
            "preferences": data.get("preferences", []) if confirmed_at else [],
            "important_events": data.get("important_events", []) if confirmed_at else [],
            "tier": state.tier,
            "stage": tier_rule.label,
            "strategy_hint": tier_rule.strategy_hint,
            "verified_sessions": state.verified_sessions,
            "verified_beliefs": verified_beliefs,
            "last_interaction_at": data.get("updated_at"),
            "confirmed_at": confirmed_at,
            "source": "operator_confirmed" if confirmed_at else None,
            "opt_out_source_id": data.get("opt_out_source_id"),
            "opt_out_updated_at": data.get("opt_out_updated_at"),
            "opt_out_quote": data.get("opt_out_quote"),
        }

    def profile_revision(self, account_id, character_id, platform, uid):
        if account_id and uid:
            return self._user_data(account_id, character_id, platform, uid).get("profile_revision")

    def event_profile_revision(self, character_id, event):
        return self.profile_revision(
            event.get("account_id"), character_id, event.get("platform"), event.get("platform_user_id")
        )

    def set_profile(self, account_id, character_id, platform, uid, profile=None):
        if not account_id or not uid:
            raise ValueError("用户档案需要已核验的账号及用户身份")
        user_id = self.store.ensure_user(platform, uid, "")
        now = time.time()
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            data = self._data(account_id, character_id, user_id)
            if profile is None:
                data = {"personalization_enabled": data.get("personalization_enabled", True)}
            else:
                data.update(profile.model_dump(), profile_confirmed_at=now)
            data["profile_revision"] = now
            self.store.db.execute(
                "INSERT OR REPLACE INTO account_relations VALUES(?,?,?,?)",
                (str(account_id), character_id, user_id, dump(data)),
            )
        if profile is None or not profile.personalization_enabled:
            prefix = (str(account_id), character_id, platform, uid)
            self._live_topics.forget(*prefix)
            self._live_encounters.forget(str(account_id), character_id, platform, uid)
            for key in [key for key in self._live_scores if key[1:] == prefix]:
                del self._live_scores[key]
        return self.profile(account_id, character_id, platform, uid)

    def apply_audience_opt_out(
        self,
        account_id,
        character_id,
        platform,
        uid,
        *,
        enabled: bool,
        source_id: str,
        quote: str = "",
    ):
        """Atomically opt a viewer out (clearing relationship state/profile) or back in while keeping audit metadata."""
        uid_str = str(uid or "").strip()
        if not uid_str:
            raise ValueError("需要有效的平台用户 ID")
        user_id = self.store.ensure_user(platform, uid_str, "")
        now = time.time()
        acct = str(account_id or "")
        relation_table = "account_relations" if acct else "relations"
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            existing = self._data(acct, character_id, user_id)
            if enabled:
                data = dict(existing)
                data["personalization_enabled"] = True
            else:
                data = {"personalization_enabled": False}
            data["opt_out_source_id"] = str(source_id or "")
            data["opt_out_updated_at"] = now
            data["opt_out_quote"] = str(quote or "")[:300]
            data["profile_revision"] = now
            row_values = (acct, character_id, user_id, dump(data)) if acct else (character_id, user_id, dump(data))
            self.store.db.execute(
                f"INSERT OR REPLACE INTO {relation_table} VALUES({','.join('?' for _ in row_values)})",
                row_values,
            )
        if not enabled:
            prefix = (acct, character_id, platform, uid_str)
            self._live_topics.forget(*prefix)
            self._live_encounters.forget(acct, character_id, platform, uid_str)
            for key in [key for key in self._live_scores if key[1:] == prefix]:
                del self._live_scores[key]
        return self.profile(acct, character_id, platform, uid_str)

    @staticmethod
    def _scope(account_id, character_id, user_id):
        return (
            ("account_id=? AND " if account_id else "") + "character_id=? AND user_id=?",
            ((str(account_id),) if account_id else ()) + (character_id, user_id),
        )

    def _data(self, account_id, character_id, user_id):
        where, values = self._scope(account_id, character_id, user_id)
        table = "account_relations" if account_id else "relations"
        row = self.store.one(f"SELECT data FROM {table} WHERE {where}", values)
        return json.loads(row["data"]) if row else {}

    def apply_semantic_events(
        self,
        character_id: str,
        platform: str,
        uid: str | None,
        name: str,
        events: Sequence[SemanticEvent | dict[str, Any]],
        *,
        account_id: str = "",
        source_id: str = "",
        candidate_beliefs: Sequence[CandidateBelief | dict[str, Any]] = (),
        channel: str = "comment_reply",
        user_text: str = "",
        on_accepted: Callable[[SemanticEvent], None] | None = None,
    ) -> dict[str, Any]:
        """Slow-path writeback for NeutralObserverService using reducer + epistemic hygiene."""
        if not uid or not source_id or audience_for(channel) == "legacy":
            return {}
        user_id = self.store.ensure_user(platform, uid, name)
        now = time.time()
        _, values = self._scope(account_id, character_id, user_id)
        relation_table = "account_relations" if account_id else "relations"
        events_table = "account_relation_events" if account_id else "relation_events"
        accepted = []
        receipt = event_receipt_id(source_id)
        actor_key = f"{platform}:{uid}"
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            data = self._data(account_id, character_id, user_id)
            if data.get("personalization_enabled") is False:
                return {}
            state = self._state_from_data(data, actor_key=actor_key)
            # One provider result per original inbound source, even after cooldown expiry or restart.
            row = (*values, "observation:" + receipt, "", 0, now)
            inserted = self.store.db.execute(
                f"INSERT OR IGNORE INTO {events_table} VALUES({','.join('?' for _ in row)})", row,
            )
            if not inserted.rowcount:
                return self._view_from_state(state, data)
            if channel == "owner_chat":
                state = admit_verified_interaction(state, self._rules, now)
            for raw_ev in events or ():
                ev = raw_ev if isinstance(raw_ev, SemanticEvent) else SemanticEvent.model_validate(raw_ev)
                if ev.event_type in {"AGREEMENT_MADE", "CORRECTION_RECEIVED", "AGREEMENT_KEPT"}:
                    quote = ev.evidence.strip()
                    if not quote or quote not in user_text:
                        continue
                ev = ev.model_copy(update={"source_id": source_id, "channel": channel, "timestamp": now})
                updated_state = apply_semantic_event(state, ev, self._rules, now)
                if updated_state != state:
                    accepted.append(ev)
                    state = updated_state
            if candidate_beliefs:
                normalized_candidates: list[CandidateBelief] = []
                for raw_cand in candidate_beliefs:
                    cand = raw_cand if isinstance(raw_cand, CandidateBelief) else CandidateBelief.model_validate(raw_cand)
                    normalized_candidates.append(cand.model_copy(update={"source_id": receipt, "belief_id": None}))
                state = reconcile_beliefs(
                    state, normalized_candidates, now, self._rules, audience=audience_for(channel),
                )
            updated = self._dump_state(data, state)
            self.store.db.execute(
                f"INSERT OR REPLACE INTO {relation_table} VALUES({','.join('?' for _ in (*values, ''))})",
                (*values, dump(updated)),
            )
        if on_accepted is not None:
            for event in accepted:
                on_accepted(event)
        return self._view_from_state(state, updated)

    def record_verified_session(
        self,
        character_id: str,
        platform: str,
        uid: str | None,
        *,
        account_id: str = "",
        name: str = "",
        count: int = 1,
    ) -> dict[str, Any]:
        """Increment verified_sessions for an actor and re-evaluate tier promotion hysteresis."""
        if not uid:
            return {}
        user_id = self.store.ensure_user(platform, uid, name)
        now = time.time()
        relation_table = "account_relations" if account_id else "relations"
        _, values = self._scope(account_id, character_id, user_id)
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            data = self._data(account_id, character_id, user_id)
            if data.get("personalization_enabled") is False:
                return {}
            state = self._state_from_data(data, actor_key=f"{platform}:{uid}")
            state = record_verified_session(state, self._rules, now, count=count)
            updated = self._dump_state(data, state)
            self.store.db.execute(
                f"INSERT OR REPLACE INTO {relation_table} VALUES({','.join('?' for _ in (*values, ''))})",
                (*values, dump(updated)),
            )
        return self._view_from_state(state, updated)

    def observe(
        self,
        character_id,
        platform,
        uid,
        name,
        source_id,
        text,
        *,
        account_id="",
        delta=None,
        channel="comment_reply",
    ):
        if not uid or not source_id:
            return {}
        user_id = self.store.ensure_user(platform, uid, name)
        now = time.time()
        content_hash = hashlib.sha256("".join(text.casefold().split()).encode()).hexdigest()
        where, values = self._scope(account_id, character_id, user_id)
        event_table = "account_relation_events" if account_id else "relation_events"
        relation_table = "account_relations" if account_id else "relations"
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            data = self._data(account_id, character_id, user_id)
            if data.get("personalization_enabled") is False:
                return {}
            if self.store.one(
                f"SELECT 1 FROM {event_table} WHERE {where} AND source_id=?", (*values, source_id)
            ):
                return self.view(character_id, platform, uid, name, account_id=account_id)
            recent = self.store.all(
                f"SELECT * FROM {event_table} WHERE {where} AND created_at>?",
                (*values, now - 86400),
            )
            state = self._state_from_data(data, actor_key=f"{platform}:{uid}")
            is_dup_content = any(
                row["source_id"] == source_id or row["content_hash"] == content_hash
                for row in recent
            )
            ev, signal_delta = _signal_to_semantic_event(
                text, delta=delta, now=now, live=False,
            )
            applied_delta = 0
            if account_id:
                state = admit_verified_interaction(state, self._rules, now)
            if ev is not None and not is_dup_content:
                ev = ev.model_copy(update={"source_id": source_id, "channel": channel})
                new_state = apply_semantic_event(state, ev, self._rules, now)
                if new_state != state:
                    state = new_state
                    applied_delta = signal_delta
            updated = self._dump_state(data, state)
            updated["updated_at"] = now

            event_values = (*values, source_id, content_hash, applied_delta, now)
            relation_values = (*values, dump(updated))
            self.store.db.execute(
                f"INSERT INTO {event_table} VALUES({','.join('?' for _ in event_values)})",
                event_values,
            )
            self.store.db.execute(
                f"INSERT OR REPLACE INTO {relation_table} VALUES({','.join('?' for _ in relation_values)})",
                relation_values,
            )
        return self._view_from_state(state, updated)

    def clear_live(self):
        self._live_scores.clear()
        self._live_topics.clear()

    def observe_live_topic(
        self, session_id, character_id, platform, room_id, uid, source_id, text, *, account_id="", now=None,
    ):
        if not uid or not session_id or not platform or not room_id:
            return
        if self._user_data(account_id, character_id, platform, uid).get("personalization_enabled") is False:
            return
        key = (session_id, str(account_id), character_id, platform, str(room_id))
        self._live_topics.admit(key, str(uid), str(source_id or ""), text, time.time() if now is None else now)

    def live_topic_cue(self, session_id, character_id, platform, room_id, *, account_id="", now=None):
        key = (session_id, str(account_id), character_id, platform, str(room_id))
        return self._live_topics.cue(key, time.time() if now is None else now)

    def _live_record(self, key: tuple[str, ...], now: float, *, actor_key: str = "default") -> dict[str, Any]:
        record = self._live_scores.get(key)
        if record is not None and now - record["at"] < LIVE_SCORE_TTL:
            self._live_scores.move_to_end(key)
            return record
        self._live_scores.pop(key, None)
        return {"at": now, "state": RelationshipState(actor_key=actor_key), "recent": []}

    def live_impression(
        self,
        character_id: str,
        platform: str,
        uid: str | None,
        *,
        account_id: str = "",
        now: float | None = None,
        private_owner: str | None = None,
        memory_enabled: bool | None = None,
    ) -> dict[str, Any]:
        """Read cross-session ordinary familiarity and preserved verified shared experiences."""
        if not uid or not account_id:
            return {}
        if self._user_data(account_id, character_id, platform, uid).get("personalization_enabled") is False:
            return {}
        mem_on = (
            is_memory_enabled(self.store, account_id, character_id, private_owner=private_owner)
            if memory_enabled is None
            else bool(memory_enabled)
        )
        return self._live_encounters.read_impression(
            account_id, character_id, platform, uid, now=now, memory_enabled=mem_on
        )

    def record_live_experience(
        self,
        session_id: str,
        character_id: str,
        platform: str,
        uid: str | None,
        source_id: str,
        kind: str,
        summary: str,
        *,
        account_id: str = "",
        now: float | None = None,
        private_owner: str | None = None,
        memory_enabled: bool | None = None,
    ) -> dict[str, Any]:
        """Persist a meaningful, verifiable public shared experience across live sessions."""
        if not uid or not account_id:
            return {}
        if self._user_data(account_id, character_id, platform, uid).get("personalization_enabled") is False:
            return {}
        mem_on = (
            is_memory_enabled(self.store, account_id, character_id, private_owner=private_owner)
            if memory_enabled is None
            else bool(memory_enabled)
        )
        return self._live_encounters.record_shared_experience(
            account_id=account_id,
            character_id=character_id,
            platform=platform,
            uid=uid,
            session_id=session_id,
            source_id=source_id,
            kind=kind,
            summary=summary,
            now=time.time() if now is None else float(now),
            memory_enabled=mem_on,
        )

    def live_view(
        self,
        session_id,
        character_id,
        platform,
        uid,
        *,
        account_id="",
        now=None,
        private_owner=None,
        memory_enabled=None,
    ):
        if not uid:
            return {}
        now_ts = time.time() if now is None else float(now)
        data = self._user_data(account_id, character_id, platform, uid) if account_id else {}
        if data.get("personalization_enabled") is False:
            return {}
        actor_key = f"{platform}:{uid}"
        states: list[RelationshipState] = []
        if data:
            states.append(self._state_from_data(data, actor_key=actor_key))
        else:
            key = (session_id, str(account_id), character_id, platform, uid)
            rec = self._live_record(key, now_ts, actor_key=actor_key)
            if rec["recent"]:
                states.append(rec["state"])
        impression = self.live_impression(
            character_id, platform, uid, account_id=account_id, now=now_ts,
            private_owner=private_owner, memory_enabled=memory_enabled,
        )
        imp_state = self._live_encounters.to_relationship_state(
            impression, self._rules, actor_key=actor_key, now=now_ts
        )
        if imp_state is not None:
            states.append(imp_state)
        merged = merge_relationship_states(states, self._rules) if states else RelationshipState(actor_key=actor_key)
        view = self._view_from_state(merged, data)
        return {key: view[key] for key in ("tier", "stage", "strategy_hint") if key in view}

    def observe_live(
        self,
        session_id,
        character_id,
        platform,
        uid,
        name,
        source_id,
        text,
        *,
        account_id="",
        confirmed=False,
        support=False,
        delta=None,
        now=None,
        private_owner=None,
        memory_enabled=None,
    ):
        """Score an admitted interaction, retaining approved identities and cross-session familiarity."""
        if not uid:
            return {}
        now_ts = time.time() if now is None else float(now)
        actor_key = f"{platform}:{uid}"
        key = (session_id, str(account_id), character_id, platform, uid)
        record = self._live_record(key, now_ts, actor_key=actor_key)
        recent = [item for item in record["recent"] if now_ts - item[0] < 86400]
        text_hash = hashlib.sha256("".join(text.casefold().split()).encode()).hexdigest()
        ev, signal_delta = (
            (None, 0)
            if support
            else _signal_to_semantic_event(text, delta=delta, now=now_ts, live=True)
        )
        if ev is not None:
            ev = ev.model_copy(update={"source_id": source_id, "channel": "live"})
        is_negative = bool(
            (delta is not None and int(delta) < 0)
            or detect_negative_sentiment(text) < 0
            or (ev is not None and ev.event_type in {"HOSTILE_ATTACK", "TROLL_BAIT", "REPEATED_SPAM"})
        )
        if account_id:
            user = self.store.one("SELECT id FROM users WHERE platform=? AND platform_user_id=?", (platform, uid))
            data = self._data(account_id, character_id, user["id"]) if user else {}
            if data.get("personalization_enabled") is False:
                return {}
            mem_on = (
                is_memory_enabled(self.store, account_id, character_id, private_owner=private_owner)
                if memory_enabled is None
                else bool(memory_enabled)
            )
            if not support and not is_negative and mem_on and len(set(text.strip())) >= 2:
                sentiment_kind = (
                    "warm"
                    if ev is not None and ev.event_type == "WARM_ACKNOWLEDGEMENT"
                    else "light"
                )
                self._live_encounters.record_encounter(
                    account_id=account_id,
                    character_id=character_id,
                    platform=platform,
                    uid=uid,
                    session_id=session_id,
                    now=now_ts,
                    sentiment_kind=sentiment_kind,
                    memory_enabled=True,
                )
            if data or confirmed or support:
                user_id = user["id"] if user else self.store.ensure_user(platform, uid, name)
                view = self._observe_live_durable(
                    account_id,
                    character_id,
                    user_id,
                    source_id,
                    text_hash,
                    record,
                    now_ts,
                    None if support else ev,
                    0 if support else signal_delta,
                    actor_key=actor_key,
                )
                self._live_scores.pop(key, None)
                return view

        is_dup = any(src == source_id or h == text_hash for _, src, h, _, _ in recent)
        if ev is not None and not is_dup:
            new_state = apply_semantic_event(record["state"], ev, self._rules, now_ts)
            if new_state != record["state"]:
                record["state"] = new_state
                recent.append((now_ts, source_id, text_hash, signal_delta, ev))
        record.update(at=now_ts, recent=recent)
        self._live_scores[key] = record
        if len(self._live_scores) > LIVE_SCORE_LIMIT:
            self._live_scores.popitem(last=False)
        return self._view_from_state(record["state"], {})

    def _observe_live_durable(
        self,
        account_id,
        character_id,
        user_id,
        source_id,
        text_hash,
        record,
        now,
        ev: SemanticEvent | None,
        signal_delta: int,
        *,
        actor_key: str = "default",
    ):
        return observe_live_durable(
            self, account_id, character_id, user_id, source_id, text_hash,
            record, now, ev, signal_delta, actor_key=actor_key,
        )

    @staticmethod
    def _recent_scores(rows):
        return [(row["created_at"], row["source_id"], row["content_hash"], row["delta"]) for row in rows]

    @staticmethod
    def _bounded_delta(recent, now, source_id, text_hash, delta):
        if not delta or any(source == source_id or content == text_hash for _, source, content, _ in recent):
            return 0
        if any(change and now - at < SCORE_COOLDOWN for at, _, _, change in recent):
            return 0
        used = sum(abs(change) for _, _, _, change in recent if change * delta > 0)
        amount = min(abs(delta), max(0, SCORE_DAILY_LIMIT - used))
        return amount if delta > 0 else -amount
