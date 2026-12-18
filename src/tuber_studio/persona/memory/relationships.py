"""One OC/user relationship across channels; updates are FSM-owned and bounded."""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal, NamedTuple

from pydantic import Field, StrictBool, StringConstraints, field_validator

from ...core.identity import owner_uids
from ...core.models import StrictModel
from ...core.store import dump
from ..runtime.models import (
    TIER_ORDER,
    AffectProjection,
    CandidateBelief,
    EpistemicBelief,
    FSMRules,
    RelationshipState,
    RelationshipTier,
    SemanticEvent,
)
from ..runtime.reducer import (
    apply_semantic_event,
    migrate_legacy_affinity,
    reconcile_beliefs,
    record_verified_session,
)
from ..runtime.rules_loader import load_fsm_rules

LIVE_SCORE_TTL = 7200
LIVE_SCORE_LIMIT = 2000
SCORE_COOLDOWN = 10
SCORE_DAILY_LIMIT = 50
FAMILIAR_AFFINITY_THRESHOLD = 60
FAMILIAR_TIERS = frozenset({"FAMILIAR", "CLOSE"})
DEFAULT_OWNER_TIER: RelationshipTier = "FAMILIAR"


class OwnerRelationshipScope(NamedTuple):
    account_id: str
    character_id: str
    character_version: int
    principal: str
    platform: str
    uid: str
    memory_revision: int
    profile_revision: float | None

    @property
    def affect_key(self) -> str:
        return "owner_chat:" + dump(self)


@dataclass(frozen=True)
class OwnerRelationshipView:
    scope: OwnerRelationshipScope | None = None
    tier: RelationshipTier = DEFAULT_OWNER_TIER
    affect_projection: AffectProjection | None = None
    verified_beliefs: tuple[EpistemicBelief, ...] = ()

_DEFAULT_RULES: FSMRules | None = None
_STATE_FIELDS = frozenset(RelationshipState.model_fields)


def _default_rules() -> FSMRules:
    global _DEFAULT_RULES
    if _DEFAULT_RULES is None:
        _DEFAULT_RULES = load_fsm_rules()
    return _DEFAULT_RULES


def is_familiar(view_or_val: Any) -> bool:
    """Return True when a relationship view/tier is FAMILIAR/CLOSE (or legacy int >= 60)."""
    if isinstance(view_or_val, dict):
        raw_tier = str(view_or_val.get("tier") or "").strip().upper()
        if raw_tier:
            return raw_tier in FAMILIAR_TIERS
        raw = view_or_val.get("affinity", 0)
    elif isinstance(view_or_val, str):
        upper = view_or_val.strip().upper()
        if upper in TIER_ORDER:
            return upper in FAMILIAR_TIERS
        raw = view_or_val
    else:
        raw = view_or_val
    try:
        return int(raw if raw is not None else 0) >= FAMILIAR_AFFINITY_THRESHOLD
    except (TypeError, ValueError):
        return False


_OPT_OUT_QUOTE_MARKERS_RE = re.compile(r"[「」『』“”‘’\"']")
_OPT_OUT_INDIRECT_RE = re.compile(
    r"(?:他说|她说|TA说|有人说|别人说|评论里?说|朋友说|网友说|假如|如果|比如|举例|例句|开玩笑|试着说|不是让你|别真)"
)
_OPT_OUT_FORGET_RE = re.compile(
    r"^(?:(?:麻烦|请|帮我|希望|以后|从现在起|能不能|可以)\s*)*"
    r"(?:忘了我(?:吧|好吗|行吗)?|忘记我(?:吧|好吗|行吗)?|"
    r"(?:清除|清空|删除|抹掉|取消)(?:对我)?的?记忆|"
    r"(?:请)?(?:别|不要)(?:再)?记住我(?:了|吧)?|"
    r"取消记住我)"
    r"(?:[，,、\s]*(?:谢谢|感谢|拜托了?|好吗|了))*$"
)
_OPT_OUT_REMEMBER_RE = re.compile(
    r"^(?:(?:麻烦|请|帮我|希望|可以)\s*)*"
    r"(?:重新记住我(?:吧|好吗)?|恢复记住我(?:吧|好吗)?|"
    r"再记住我(?:吧|好吗)?|恢复对我的记忆|取消遗忘)"
    r"(?:[，,、\s]*(?:谢谢|感谢|好吗|了))*$"
)


def detect_memory_opt_out_command(text: str) -> Literal["forget", "remember"] | None:
    """Deterministically detect explicit direct opt-out/opt-in memory commands while ignoring quotes/indirect speech."""
    raw = " ".join(str(text or "").split()).strip()
    if not raw or len(raw) > 80:
        return None
    if _OPT_OUT_QUOTE_MARKERS_RE.search(raw) or _OPT_OUT_INDIRECT_RE.search(raw):
        return None
    stripped = re.sub(r"^(?:@\S+\s+)+", "", raw).strip()
    stripped = stripped.rstrip("！!。.~～呀啊吧啦呢嘛")
    stripped = re.sub(r"^(?:麻烦|请|帮我)\s*", "", stripped).strip()
    stripped = stripped.rstrip("！!。.~～呀啊吧啦呢嘛").strip()
    if not stripped or len(stripped) > 48:
        return None
    if _OPT_OUT_FORGET_RE.fullmatch(stripped):
        return "forget"
    if _OPT_OUT_REMEMBER_RE.fullmatch(stripped):
        return "remember"
    return None


def detect_negative_sentiment(text: str) -> int:
    """Detect hostile, toxic, or abusive input in live chat or comments.

    Returns a widened negative signal (-12 or -30) or 0 if neutral/positive.
    """
    text_clean = "".join(text.casefold().split())
    severe = ("去死", "滚出去", "nmsl", "cnm", "傻逼", "弱智", "恶心死了", "垃圾主播", "废物")
    if any(pattern in text_clean for pattern in severe):
        return -30
    mild = (
        "真菜", "好菜", "真下饭", "退订", "取关", "别叫了", "闭嘴", "真无聊", "关播吧",
        "人工智障", "智障", "讨饭",
    )
    if any(pattern in text_clean for pattern in mild):
        return -12
    return 0


def detect_positive_sentiment(text: str) -> int:
    """Detect positive engagement strength for deterministic interaction signals."""
    if detect_negative_sentiment(text) < 0:
        return 0
    stripped = text.strip()
    if len(set(stripped)) <= 1:
        return 0
    text_clean = "".join(stripped.casefold().split())
    warm = ("喜欢", "可爱", "支持", "谢谢", "感谢", "真棒", "太棒", "好听", "厉害", "有趣", "贴心", "辛苦", "宝藏", "神回")
    has_warm = any(pattern in text_clean for pattern in warm)
    if has_warm and (len(stripped) >= 40 or any(k in text_clean for k in ("超喜欢", "太喜欢", "太棒了", "一直支持", "宝藏", "神回"))):
        return 25
    if has_warm or len(stripped) >= 40:
        return 15
    return 5


def _signal_to_semantic_event(
    text: str,
    *,
    source_id: str | None = None,
    delta: int | None = None,
    now: float,
    live: bool = False,
) -> tuple[SemanticEvent | None, int]:
    """Map deterministic text sentiment or explicit delta into a bounded SemanticEvent."""
    if delta is not None:
        score = int(delta)
        if score == 0:
            return None, 0
        if score <= -25:
            ev_type = "HOSTILE_ATTACK"
            conf = 0.95
        elif score < 0:
            ev_type = "TROLL_BAIT"
            conf = 0.85
        elif score >= 20:
            ev_type = "WARM_ACKNOWLEDGEMENT"
            conf = 0.9
        else:
            ev_type = "LIGHT_ENGAGEMENT"
            conf = 0.85
        return (
            SemanticEvent(
                event_type=ev_type,
                confidence=conf,
                evidence="explicit_signal",
                source_id=source_id,
                timestamp=now,
            ),
            score,
        )

    neg = detect_negative_sentiment(text)
    if neg <= -25:
        return (
            SemanticEvent(
                event_type="HOSTILE_ATTACK",
                confidence=0.95,
                evidence="deterministic_severe_negative",
                source_id=source_id,
                timestamp=now,
            ),
            neg,
        )
    if neg < 0:
        return (
            SemanticEvent(
                event_type="TROLL_BAIT",
                confidence=0.85,
                evidence="deterministic_mild_negative",
                source_id=source_id,
                timestamp=now,
            ),
            neg,
        )

    stripped = text.strip()
    if len(stripped) >= 4 and len(set(stripped)) <= 1:
        return (
            SemanticEvent(
                event_type="REPEATED_SPAM",
                confidence=0.85,
                evidence="deterministic_repeated_spam",
                source_id=source_id,
                timestamp=now,
            ),
            -10,
        )

    if live and len(set(stripped)) < 4:
        return None, 0

    pos = detect_positive_sentiment(text)
    if pos >= 25:
        return (
            SemanticEvent(
                event_type="WARM_ACKNOWLEDGEMENT",
                confidence=0.9,
                evidence="deterministic_warm_positive",
                source_id=source_id,
                timestamp=now,
            ),
            pos,
        )
    if pos >= 15:
        return (
            SemanticEvent(
                event_type="WARM_ACKNOWLEDGEMENT",
                confidence=0.82,
                evidence="deterministic_positive",
                source_id=source_id,
                timestamp=now,
            ),
            pos,
        )
    if pos > 0:
        return (
            SemanticEvent(
                event_type="LIGHT_ENGAGEMENT",
                confidence=0.8,
                evidence="deterministic_light_engagement",
                source_id=source_id,
                timestamp=now,
            ),
            pos,
        )
    return None, 0


ProfileEntry = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class UserProfile(StrictModel):
    personalization_enabled: StrictBool
    nickname: Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)]
    preferences: list[ProfileEntry] = Field(max_length=10)
    important_events: list[ProfileEntry] = Field(max_length=10)

    @field_validator("preferences", "important_events")
    @classmethod
    def unique_entries(cls, entries):
        return list(dict.fromkeys(entries))


class Relationships:
    is_familiar = staticmethod(is_familiar)

    def __init__(self, store, *, rules: FSMRules | None = None):
        self.store = store
        self._live_scores: OrderedDict[tuple[str, ...], dict[str, Any]] = OrderedDict()
        self._rules = rules or _default_rules()
        store.execute(
            "CREATE TABLE IF NOT EXISTS relation_events(character_id TEXT,user_id INTEGER,source_id TEXT,content_hash TEXT,delta INTEGER,created_at REAL,PRIMARY KEY(character_id,user_id,source_id))"
        )
        store.execute(
            "CREATE TABLE IF NOT EXISTS account_relations(account_id TEXT,character_id TEXT,user_id INTEGER,data TEXT NOT NULL,PRIMARY KEY(account_id,character_id,user_id))"
        )
        store.execute(
            "CREATE TABLE IF NOT EXISTS account_relation_events(account_id TEXT,character_id TEXT,user_id INTEGER,source_id TEXT,content_hash TEXT,delta INTEGER,created_at REAL,PRIMARY KEY(account_id,character_id,user_id,source_id))"
        )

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
            if b.status == "verified"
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

    def view(self, character_id, platform, uid, name="", *, account_id=""):
        if not uid:
            return {}
        data = self._user_data(account_id, character_id, platform, uid)
        if data.get("personalization_enabled") is False:
            return {}
        state = self._state_from_data(data, actor_key=f"{platform}:{uid}")
        return self._view_from_state(state, data)

    def prompt_directive_view(
        self,
        character_id: str,
        platform: str,
        uid: str | None,
        *,
        account_id: str = "",
    ) -> dict[str, Any]:
        """Return discrete prompt-safe relationship summary (ZERO raw floats or numeric scores)."""
        if not uid:
            return {}
        data = self._user_data(account_id, character_id, platform, uid)
        if data.get("personalization_enabled") is False:
            return {}
        state = self._state_from_data(data, actor_key=f"{platform}:{uid}")
        tier_rule = self._rules.tiers[state.tier]
        verified_beliefs = [
            {"subject": b.subject, "claim": b.claim}
            for b in state.beliefs
            if b.status == "verified"
        ]
        result: dict[str, Any] = {
            "tier": state.tier,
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
        owners = owner_uids(character)
        platform, uid = ("bilibili", owners[0]) if owners else ("studio", memory.private_owner)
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
        return OwnerRelationshipView(
            scope=scope,
            tier=state.tier if state.tier != "STRANGER" else DEFAULT_OWNER_TIER,
            affect_projection=affect.project_directive(scope.affect_key) if affect is not None else None,
            verified_beliefs=tuple(b for b in state.beliefs if b.status == "verified"),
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
    ) -> dict[str, Any]:
        """Slow-path writeback for NeutralObserverService using reducer + epistemic hygiene."""
        if not uid:
            return {}
        user_id = self.store.ensure_user(platform, uid, name)
        now = time.time()
        where, values = self._scope(account_id, character_id, user_id)
        relation_table = "account_relations" if account_id else "relations"
        actor_key = f"{platform}:{uid}"
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            data = self._data(account_id, character_id, user_id)
            if data.get("personalization_enabled") is False:
                return {}
            state = self._state_from_data(data, actor_key=actor_key)
            for raw_ev in events or ():
                ev = raw_ev if isinstance(raw_ev, SemanticEvent) else SemanticEvent.model_validate(raw_ev)
                if source_id and not ev.source_id:
                    ev = ev.model_copy(update={"source_id": source_id})
                state = apply_semantic_event(state, ev, self._rules, now)
            if candidate_beliefs:
                normalized_candidates: list[CandidateBelief] = []
                for raw_cand in candidate_beliefs:
                    cand = raw_cand if isinstance(raw_cand, CandidateBelief) else CandidateBelief.model_validate(raw_cand)
                    if source_id and not cand.source_id:
                        cand = cand.model_copy(update={"source_id": source_id})
                    normalized_candidates.append(cand)
                state = reconcile_beliefs(state, normalized_candidates, now, self._rules)
            updated = self._dump_state(data, state)
            self.store.db.execute(
                f"INSERT OR REPLACE INTO {relation_table} VALUES({','.join('?' for _ in (*values, ''))})",
                (*values, dump(updated)),
            )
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
    ):
        if not uid:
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
                text, source_id=source_id, delta=delta, now=now, live=False
            )
            applied_delta = 0
            if ev is not None and not is_dup_content:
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

    def _live_record(self, key: tuple[str, ...], now: float, *, actor_key: str = "default") -> dict[str, Any]:
        record = self._live_scores.get(key)
        if record is not None and now - record["at"] < LIVE_SCORE_TTL:
            self._live_scores.move_to_end(key)
            return record
        self._live_scores.pop(key, None)
        return {"at": now, "state": RelationshipState(actor_key=actor_key), "recent": []}

    def live_view(self, session_id, character_id, platform, uid, *, account_id=""):
        if not uid:
            return {}
        data = self._user_data(account_id, character_id, platform, uid) if account_id else {}
        if data:
            view = self._view_from_state(self._state_from_data(data, actor_key=f"{platform}:{uid}"), data)
            return {key: view[key] for key in ("tier", "stage", "strategy_hint") if key in view}
        key = (session_id, str(account_id), character_id, platform, uid)
        rec = self._live_record(key, time.time(), actor_key=f"{platform}:{uid}")
        view = self._view_from_state(rec["state"], {})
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
    ):
        """Score an admitted interaction, retaining only approved identities across sessions."""
        if not uid:
            return {}
        now = time.time()
        actor_key = f"{platform}:{uid}"
        key = (session_id, str(account_id), character_id, platform, uid)
        record = self._live_record(key, now, actor_key=actor_key)
        recent = [item for item in record["recent"] if now - item[0] < 86400]
        text_hash = hashlib.sha256("".join(text.casefold().split()).encode()).hexdigest()
        ev, signal_delta = (
            (None, 0)
            if support
            else _signal_to_semantic_event(text, source_id=source_id, delta=delta, now=now, live=True)
        )
        if account_id:
            user = self.store.one("SELECT id FROM users WHERE platform=? AND platform_user_id=?", (platform, uid))
            data = self._data(account_id, character_id, user["id"]) if user else {}
            if data.get("personalization_enabled") is False:
                return {}
            if data or confirmed or support:
                user_id = user["id"] if user else self.store.ensure_user(platform, uid, name)
                view = self._observe_live_durable(
                    account_id,
                    character_id,
                    user_id,
                    source_id,
                    text_hash,
                    record,
                    now,
                    None if support else ev,
                    0 if support else signal_delta,
                    actor_key=actor_key,
                )
                self._live_scores.pop(key, None)
                return view

        is_dup = any(src == source_id or h == text_hash for _, src, h, _, _ in recent)
        if ev is not None and not is_dup:
            new_state = apply_semantic_event(record["state"], ev, self._rules, now)
            if new_state != record["state"]:
                record["state"] = new_state
                recent.append((now, source_id, text_hash, signal_delta, ev))
        record.update(at=now, recent=recent)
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
        where, values = self._scope(account_id, character_id, user_id)
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            data = self._data(account_id, character_id, user_id)
            if data.get("personalization_enabled") is False:
                return {}
            rows = self.store.all(
                f"SELECT created_at,source_id,content_hash,delta FROM account_relation_events WHERE {where}"
                " AND created_at>?",
                (*values, now - 86400),
            )
            live_recent = [item for item in record["recent"] if now - item[0] < 86400]
            # Live receipts are bounded by a rolling day; the live source includes its unique session.
            self.store.db.execute(
                f"DELETE FROM account_relation_events WHERE {where} AND source_id LIKE 'live:%' AND created_at<=?",
                (*values, now - 86400),
            )
            base_state = (
                self._state_from_data(data, actor_key=actor_key)
                if data
                else record["state"]
            )
            seen_sources = {r["source_id"] for r in rows}
            seen_hashes = {r["content_hash"] for r in rows}
            state = base_state
            for item in live_recent:
                at, old_source, old_hash, old_delta, old_ev = item
                if old_source not in seen_sources and old_hash not in seen_hashes and old_ev is not None:
                    state = apply_semantic_event(state, old_ev, self._rules, at)
                    seen_sources.add(old_source)
                    seen_hashes.add(old_hash)
            applied = False
            if ev is not None and source_id not in seen_sources and text_hash not in seen_hashes:
                new_state = apply_semantic_event(state, ev, self._rules, now)
                if new_state != state:
                    state = new_state
                    applied = True
            self.store.db.executemany(
                "INSERT OR IGNORE INTO account_relation_events VALUES(?,?,?,?,?,?,?)",
                ((*values, old_source, old_hash, old_delta, at) for at, old_source, old_hash, old_delta, _ in live_recent),
            )
            if applied:
                self.store.db.execute(
                    "INSERT OR IGNORE INTO account_relation_events VALUES(?,?,?,?,?,?,?)",
                    (*values, source_id, text_hash, signal_delta, now),
                )
            if applied or "schema_version" not in data:
                updated = self._dump_state(data, state)
                updated["updated_at"] = now
                self.store.db.execute(
                    "INSERT OR REPLACE INTO account_relations VALUES(?,?,?,?)",
                    (*values, dump(updated)),
                )
                data = updated
        return self._view_from_state(state, data)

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
