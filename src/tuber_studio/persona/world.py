"""Audience-specific reads over domain-owned state. No second memory store."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from ..core.models import StrictModel, content_hash
from ..core.observations import OwnerExperience
from .control_specs import always_on_activity_enabled, fictional_life_enabled
from .interests import InterestProgress, Interests
from .memory.activity_gaps import (
    LONG_GAP_SECONDS,
    latest_autonomous_activity,
    long_gap,
    previous_owner_contact,
)
from .memory.daily import MemoryChanged
from .memory.day_review import DayReviews, ReviewView
from .memory.relationships import OwnerRelationshipView
from .runtime.models import RelationshipAxes, RelationshipEvidence


class PersonState(StrictModel):
    name: str
    platform: str
    uid: str
    owner: bool
    stage: str
    cues: list[str]
    axes: RelationshipAxes
    verified_sessions: int
    sources: list[RelationshipEvidence]


class StoryEvent(StrictModel):
    id: str
    text: str
    observed_at: float
    character_version: int
    public: bool


class WorldOverview(StrictModel):
    account_id: str
    character_id: str
    character_version: int
    timezone: str
    as_of: float
    people: list[PersonState]
    experiences: list[OwnerExperience]
    activity: str
    story_enabled: bool
    stories: list[StoryEvent]
    next_intent: str
    private_reviews: list[ReviewView]
    interests: InterestProgress


@dataclass(frozen=True)
class OwnerContext:
    relationship: OwnerRelationshipView
    activity: str = ""
    context: str = ""
    audit: dict[str, Any] | None = None
    saved: tuple = ()

    def text_context(self) -> str:
        facts = [item.claim for item in self.relationship.verified_beliefs[:5]]
        claims = "已核实线索：" + "；".join(facts) if facts else ""
        return "\n".join(value for value in (self.context, claims) if value)


class WorldState:
    def __init__(self, store, relationships, daily_memory, saved_memory, activity, fictional_life, plugins, affect, timezone,
                 *, reassessment_context=None):
        self.store = store
        self.relationships = relationships
        self.memory = daily_memory
        self.reviews = DayReviews(store, daily_memory)
        self.interests = Interests(store)
        self.saved_memory = saved_memory
        self.activity = activity
        self.fictional_life = fictional_life
        self.plugins = plugins
        self.affect = affect
        self.timezone = timezone
        self._reassessment_context = reassessment_context

    def _experiences(self, character_id, account_id, now=None):
        registry = self.plugins.get_registry("observation")
        if registry is None:
            return []
        return registry.owner_experiences(character_id=character_id, account_id=account_id, now=now)

    def validate_experiences(self, binding, character):
        if binding["character_id"] != character["id"]:
            raise MemoryChanged("角色已切换，请重新生成")
        facts = self._experiences(character["id"], binding["account_id"])
        current = {item["source_id"]: content_hash(item) for item in facts}
        if any(current.get(key) != stamp for key, stamp in binding["sources"].items()):
            raise MemoryChanged("系统体验依据已变更，请重新生成")

    def _activity(self, character_id, account_id, now):
        if not always_on_activity_enabled(self.store):
            return ""
        return self.activity.prompt_summary(
            character_id, account_id=account_id, scope="owner", tz_name=self.timezone(), now=now,
        )

    def owner_context(self, character, account_id, *, temporary=False, focused=False, cues=None):
        """Shared by Studio text and voice. Never use this context for an external recipient."""
        relation = self.relationships.owner_view(
            character, account_id, self.memory, temporary=temporary, affect=self.affect,
        )
        if temporary or focused:
            return OwnerContext(relation)
        now = time.time()
        account = str(account_id or "")
        items = self._experiences(character["id"], account, now)
        # The text and voice compilers already render the stage from the tier.
        lines = list(relation.cues[1:])
        audit = None
        if items:
            lines.append("近期系统变化和实际体验（最近的在前）")
            lines.extend(item["fact"] for item in items)
            audit = {"owner_experiences": {
                "character_id": character["id"], "account_id": account,
                "sources": {item["source_id"]: content_hash(item) for item in items},
            }}
        if relation.scope:
            gaps = {}
            interruption = self.memory.current_downtime(character["id"], character["version"])
            if interruption and 0 <= now - interruption["resumed_at"] < LONG_GAP_SECONDS:
                lines.append("工作台运行记录：" + interruption["quote"])
                gaps["runtime"] = interruption
            if always_on_activity_enabled(self.store) and account:
                recent = latest_autonomous_activity(self.store, character, account, now)
                if elapsed := long_gap(recent, now=now, timezone=self.timezone()):
                    lines.append(f"本账号该角色上次记录到自主浏览或运营送达为{elapsed}。")
            if contact := previous_owner_contact(self.store, self.memory, relation.scope, now):
                if elapsed := long_gap(contact["at"], now=now, timezone=self.timezone()):
                    lines.append(f"在当前工作台会话，上次收到搭档发言为{elapsed}。")
                    gaps["contact"] = contact
            if self._reassessment_context:
                commitments = self._reassessment_context(account, character["id"], relation.scope.principal)
                if commitments:
                    lines.extend(f"需要重新确定的旧约定：{item['title']}，{item['summary']}。" for item in commitments)
                    gaps["commitments"] = commitments
            if gaps:
                audit = (audit or {}) | {"owner_gaps": {"scope": list(relation.scope), **gaps}}
        saved = self._saved(character, account, cues=cues) if relation.scope else ()
        if saved:
            audit = (audit or {}) | {"owner_saved": {"account_id": account, "ids": [item["id"] for item in saved], "stamp": content_hash(saved)}}
        return OwnerContext(relation, self._activity(character["id"], account, now), "\n".join(lines), audit, saved)

    def _saved(self, character, account, *, cues=None, ids=None):
        from .memory.association import associate

        if not self.memory.preference((account, character["id"], character["version"]))["enabled"]:
            return ()
        saved = self.saved_memory.for_prompt(
            "owner", character_id=character["id"], account_id=account, limit=self.saved_memory.limit if cues is not None or ids else 15,
        )
        if ids is not None:
            lookup = {item["id"]: item for item in saved}
            saved = [lookup[key] for key in ids if key in lookup]
        elif cues is not None:
            saved = associate(saved, cues)
        return tuple(self.saved_memory.describe(saved))

    def validate_owner(self, audit, character):
        if binding := audit.get("owner_experiences"):
            self.validate_experiences(binding, character)
        if saved := audit.get("owner_saved"):
            if content_hash(self._saved(character, saved["account_id"], ids=saved.get("ids"))) != saved["stamp"]:
                raise MemoryChanged("号主保存的记忆已变化，请重新生成")
        if gaps := audit.get("owner_gaps"):
            current = self.relationships.owner_scope(character, gaps["scope"][0], self.memory)
            if current is None or list(current) != gaps["scope"]:
                raise MemoryChanged("号主关系或历史授权已变化，请重新生成")
            if "runtime" in gaps and self.memory.current_downtime(character["id"], character["version"]) != gaps["runtime"]:
                raise MemoryChanged("工作台恢复记录已变化，请重新生成")
            if "contact" in gaps and previous_owner_contact(self.store, self.memory, current, time.time()) != gaps["contact"]:
                raise MemoryChanged("原会话的联系记录或授权已变化，请重新生成")
            if "commitments" in gaps and (not self._reassessment_context or self._reassessment_context(
                current.account_id, current.character_id, current.principal,
            ) != gaps["commitments"]):
                raise MemoryChanged("约定已重新安排或结束，请重新生成")

    def social_context(self, character, account_id, platform, uid, *, channel):
        """Project the current relationship and discrete affect, independently of fictional stories."""
        view = self.relationships.prompt_directive_view(
            character["id"], platform, uid, account_id=account_id, character=character,
            private_owner=self.memory.private_owner, channel=channel,
        )
        if not view:
            return {}
        if not self.memory.preference((account_id, character["id"], character["version"]))["enabled"]:
            return {key: view[key] for key in ("stage", "tier") if key in view}
        if account_id and uid and self.affect is not None:
            key = f"{account_id}:{character['id']}:{platform}:{uid}"
            emotion = self.affect.project_directive(key).avatar_emotion
            if emotion and emotion != "idle":
                view["current_emotion"] = emotion
        return view

    def live_context(self, character, session_id, event):
        account = str((event.get("metadata") or {}).get("_live_account") or event.get("account_id") or "")
        platform = str(event.get("platform") or "")
        uid = str(event.get("platform_user_id") or "")
        cues = self.relationships.world_view(
            character["id"], platform, uid, account_id=account, channel="live", character=character,
            private_owner=self.memory.private_owner, session_id=session_id,
        )["cues"]
        mood = self.relationships.live_topic_cue(
            session_id, character["id"], platform, event.get("room_id") or "", account_id=account,
        )
        return {"relationship": cues, "room_mood": mood}

    def _people(self, character, account, now):
        for name, platform, uid, view in self.relationships.world_people(character, account, self.memory, now):
            yield PersonState(
                name=name, platform=platform, uid=uid,
                **{key: view[key] for key in ("owner", "stage", "cues", "axes", "verified_sessions", "sources")},
            )

    def overview(self, character, account_id) -> WorldOverview:
        account = str(account_id or "")
        char = character["id"]
        now = time.time()
        story, _ = self.fictional_context(char, account)
        visible = set()
        if story:
            public = self.fictional_life.snapshot(account_id=account, character_id=char, public=True)
            visible = {event["id"] for event in public["events"]}
        return WorldOverview(
            account_id=account, character_id=char, character_version=character["version"],
            timezone=self.timezone(), as_of=now, people=list(self._people(character, account, now)),
            experiences=self._experiences(char, account, now), activity=self._activity(char, account, now),
            story_enabled=fictional_life_enabled(self.store),
            private_reviews=self.reviews.view(account, character), interests=self.interests.progress(char, account),
            stories=[StoryEvent(**event, public=event["id"] in visible) for event in (story or {}).get("events", [])],
            next_intent=(story or {}).get("next_intent", ""),
        )

    def fictional_context(self, character_id, account_id, *, public=False):
        if not fictional_life_enabled(self.store):
            return None, None
        snapshot = self.fictional_life.snapshot(account_id=account_id, character_id=character_id, public=public)
        projection = snapshot | {"events": snapshot["events"][:2]}
        if not projection["events"] and not projection["next_intent"]:
            return None, None
        return projection, {
            "account_id": account_id, "character_id": character_id, "public": public,
            "events": {event["id"]: content_hash(event) for event in projection["events"]},
            "intent": content_hash(projection["next_intent"]) if projection["next_intent"] else None,
        }

    def validate_story(self, audit):
        if audit and (fictional := audit.get("fictional_life")):
            if not fictional_life_enabled(self.store):
                raise MemoryChanged("角色故事当前已关闭，请重新生成")
            latest = self.fictional_life.snapshot(
                account_id=fictional["account_id"], character_id=fictional["character_id"], public=fictional["public"],
            )
            by_id = {event["id"]: content_hash(event) for event in latest["events"]}
            intent = fictional["intent"]
            if any(by_id.get(identifier) != stamp for identifier, stamp in fictional["events"].items()) or (
                intent is not None and content_hash(latest["next_intent"]) != intent
            ):
                raise MemoryChanged("角色故事的可见性或来源已变化，请重新生成")
