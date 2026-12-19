"""Independently enabled sources. Only public or deliberately supplied material enters the slate."""

import json
import re

from ....core.models import content_hash
from ....core.plugins import PluginMeta
from ....core.video_creation import Topic
from ....operations.facade import latest_completed_video
from ....persona.memory.projection import automatic_public_memory


class Source:
    def __init__(self, runtime):
        self.runtime = runtime
        self.store = runtime.store


class CompletedWatch(Source):
    meta = PluginMeta(id="watched_material", domain="video_topic", name="完整公开观看")

    def topics(self, scope, now):
        item = latest_completed_video(
            getattr(self.runtime, "browsing_repository", None),
            account_id=scope.account_id,
            character_id=scope.character_id,
            as_of=now,
        )
        if not item or not re.fullmatch(r"BV[A-Za-z0-9]{10}", str(item.get("bvid") or "")):
            return []
        return [
            Topic(
                id=item["bvid"],
                kind="watch",
                topic=(item.get("title") or item["bvid"])[:160],
                evidence=item["summary"][:1200],
                source_label="完整观看 · " + item["bvid"],
                reason="已看完整内容，有可回查的公开依据。",
                watched=item,
            )
        ]


class CreatorBriefs(Source):
    meta = PluginMeta(id="creator_briefs", domain="video_topic", name="公开兴趣与调查材料")

    def topics(self, scope, now):
        return [
            Topic(
                id=r["id"],
                kind="brief",
                topic=r["topic"],
                evidence=r["evidence"],
                removable=True,
                source_label="号主提供的公开材料",
                reason="从公开线索自行决定切入点，可独立成片。",
                created_at=r["created_at"],
            )
            for r in self.store.all(
                "SELECT * FROM video_briefs WHERE account_id=? AND character_id=? AND character_version=? "
                "AND withdrawn_at IS NULL AND created_at<=? ORDER BY created_at DESC",
                (*scope.key(), now),
            )
        ]


class PublicExperiences(Source):
    meta = PluginMeta(id="public_experiences", domain="video_topic", name="角色公开经历与兴趣")

    def topics(self, scope, now):
        dynamics = getattr(getattr(self.runtime, "browsing", None), "dynamics", None)
        interests = getattr(dynamics, "public_interest_materials", lambda _: [])(scope)
        memories = automatic_public_memory(self.runtime, scope.key(), "video", limit=10).items
        return [
            Topic(
                id="memory:" + str(m["id"]),
                kind="memory",
                public_kind="public_memory",
                memory_id=str(m["id"]),
                topic=m["content"][:120],
                source_label="已授权的公开记忆",
                reason="从公开经历中寻找值得展开的问题。",
                evidence=m["content"][:1000],
                created_at=m["updated_at"],
            )
            for m in memories
            if m.get("content") and m["updated_at"] <= now
        ] + [
            Topic(id=item["id"], kind="interest", topic=item["topic"], evidence=item["evidence"],
                  created_at=item["created_at"], interest_version=item["version"],
                  source_label="角色兴趣 · 公开素材", reason="从仍在关注的公开素材中继续选题。")
            for item in interests if item["created_at"] <= now
        ]


class PublicStories(Source):
    meta = PluginMeta(id="permitted_stories", domain="video_topic", name="获准公开的虚构日常")

    def topics(self, scope, now):
        world = getattr(self.runtime, "world_state", None)
        if not world:
            return []
        stories, audit = world.fictional_context(scope.character_id, scope.account_id, public=True)
        if not stories or not audit:
            return []
        items = []
        for event in stories["events"]:
            if event["character_version"] != scope.character_version or event["observed_at"] > now:
                continue
            stamp = audit | {"intent": None, "events": {event["id"]: audit["events"][event["id"]]}}
            items.append(
                Topic(
                    id="story:" + event["id"],
                    kind="story",
                    topic="角色故事 · " + event["text"][:120],
                    evidence="虚构日常素材，仅用于角色故事。" + event["text"][:1250],
                    source_label="角色故事（虚构）",
                    reason="已获准公开，用故事形式呈现，不能作为实际运营或直播回执。",
                    created_at=event["observed_at"],
                    story_audit=stamp,
                )
            )
        return items


class HighlightSources(Source):
    meta = PluginMeta(id="saved_highlights", domain="video_topic", name="已独立保存的直播高光")

    def topics(self, scope, now):
        rows = self.store.all(
            "SELECT c.* FROM replay_clips c JOIN replay_owners o ON c.id=o.owner_id "
            "JOIN creative_assets a ON c.asset_id=a.id WHERE o.account_id=? AND o.character_id=? "
            "AND o.character_version=? AND c.created_at<=? AND c.duration_ms>=1000 ORDER BY c.created_at DESC LIMIT 20",
            (*scope.key(), now),
        )
        items = []
        for row in rows:
            if not self.runtime.replays.can_adapt(row["id"], automatic=True):
                continue
            try:
                self.runtime.creative_space.path(row["asset_id"])
            except (ValueError, OSError):
                continue
            lines = [
                f"{e['at_ms'] / 1000:.1f}s {e['text']}"
                for e in json.loads(row["events"])
                if e["kind"] in {"speech", "barrage", "emotion"}
            ]
            items.append(
                Topic(
                    id="clip:" + row["id"],
                    kind="highlight",
                    topic=row["title"],
                    source_label="直播高光",
                    clip_id=row["id"],
                    evidence=(" · ".join(lines) or row["title"])[:1000],
                    reason="有可播放的原声和现场时码，可直接转成分镜。",
                    created_at=row["created_at"],
                )
            )
        return items


class AudienceQuestions(Source):
    meta = PluginMeta(id="audience_questions", domain="video_topic", name="已核实投稿的观众反馈")

    def topics(self, scope, now):
        rows = self.store.all(
            "SELECT s.comments,s.platform_id,s.observed_at,j.title FROM video_feedback_samples s "
            "JOIN remotion_video_jobs j ON j.id=s.job_id WHERE j.account_id=? AND j.character_id=? "
            "AND j.character_version=? AND j.status='published' AND s.observed_at<=? "
            "ORDER BY s.observed_at DESC LIMIT 20",
            (*scope.key(), now),
        )
        items = {}
        for row in rows:
            for comment in json.loads(row["comments"]):
                text = " ".join(comment.split())
                if not text:
                    continue
                key = "response:" + content_hash([row["platform_id"], text])[:24]
                items.setdefault(
                    key,
                    Topic(
                        id=key,
                        kind="feedback",
                        public_kind="public_comment",
                        topic=text[:140],
                        source_label="投稿 " + row["platform_id"],
                        reason="公开评论提供了可继续讨论的角度。",
                        evidence=f"原作《{row['title']}》的观众留言「{text}」",
                        created_at=row["observed_at"],
                    ),
                )
        return list(items.values())[:12]
