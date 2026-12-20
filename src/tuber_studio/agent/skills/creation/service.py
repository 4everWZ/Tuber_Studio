"""Common owner and scheduler entry point. Publication decisions stay with the production skill."""

import json
import time
from uuid import uuid4

from ....core.editorial import assess_editorial_channel
from ....core.identity import without_model_identity
from ....core.store import dump
from ....core.video_creation import Creator, Topic
from ....persona.memory.daily.models import contains_memory_credential
from ....persona.self_model import build_self_model_system_message
from ..remotion_assets import assert_public_texts
from .experiments import Experiments
from .feedback import Feedback
from .models import EditorialChoice
from .storage import initialize


class VideoEvolution(Experiments, Feedback):
    def __init__(self, runtime):
        self.runtime = runtime
        self.store = runtime.store
        initialize(self.store)
        self.inflight = set()

    @property
    def skill(self):
        return self.runtime.remotion_skill

    def registry(self, domain):
        return self.runtime.plugins.get_registry(domain)

    def scope(self):
        char = self.skill._current_character()
        return Creator(self.skill._account_id(), char["id"], int(char.get("version") or 1))

    def matches(self, job):
        return self.scope().key() == (job["account_id"], job["character_id"], job["character_version"])

    def owned(self, job_id):
        job = self.skill.get_job(job_id)
        if not job or not self.matches(job):
            raise ValueError("该作品不属于当前账号和角色版本")
        return job

    def public(self, texts, source_ids=()):
        assert_public_texts(
            texts,
            contains_credential_fn=contains_memory_credential,
            store=self.store,
            unified_memory=self.runtime.unified_memory,
            character_id=self.scope().character_id,
            source_ids=source_ids,
        )

    def add_brief(self, body):
        self.public([body.topic, body.evidence])
        scope = self.scope().key()
        if not self.store.one(
            "SELECT 1 FROM video_briefs WHERE account_id=? AND character_id=? AND character_version=? "
            "AND topic=? AND evidence=? AND withdrawn_at IS NULL",
            (*scope, body.topic, body.evidence),
        ):
            self.store.execute(
                "INSERT INTO video_briefs VALUES(?,?,?,?,?,?,?,NULL)",
                ("brief:" + uuid4().hex, *scope, body.topic, body.evidence, time.time()),
            )

    def withdraw(self, key):
        with self.store._lock, self.store.db:
            updated = self.store.db.execute(
                "UPDATE video_briefs SET withdrawn_at=? WHERE id=? AND account_id=? "
                "AND character_id=? AND character_version=? AND withdrawn_at IS NULL",
                (time.time(), key, *self.scope().key()),
            )
            if not updated.rowcount:
                raise ValueError("线索已撤回或不属于当前账号和角色")

    def opportunities(self, now=None, *, unused=False):
        scope = self.scope()
        now = time.time() if now is None else now
        registry = self.registry("video_topic")
        used = set()
        if unused:
            used = {
                r["topic_id"]
                for r in self.store.all(
                    "SELECT topic_id FROM video_topic_choices WHERE "
                    "account_id=? AND character_id=? AND character_version=?",
                    scope.key(),
                )
            }
            if articles := getattr(self.runtime, "articles", None):
                used.update(articles.used(scope))
        found = {}
        for plugin in registry.enabled_plugins():

            def collect():
                return [Topic.model_validate(item) for item in plugin.topics(scope, now)]

            result = registry.run_isolated(plugin.meta.id, collect, timeout_seconds=None)
            if not result.ok:
                continue
            for topic in result.result:
                if topic.id in used or topic.id in found:
                    continue
                try:
                    self.public([topic.topic, topic.evidence], [topic.id])
                except ValueError:
                    continue
                found[topic.id] = topic
        return sorted(found.values(), key=lambda item: -item.created_at)

    def defaults(self):
        policy = self.skill.policy()
        return dict(
            fps=policy.default_fps,
            aspect_ratio="9:16" if policy.default_height > policy.default_width else "16:9",
            include_avatar=policy.default_include_avatar,
            bgm_enabled=policy.default_bgm_enabled,
            line_pause_seconds=policy.default_line_pause_seconds,
            scene_pause_seconds=policy.default_scene_pause_seconds,
        )

    def _verify_interest(self, identity, version):
        if version and not any(
            item.id == identity and item.interest_version == version for item in self.opportunities()
        ):
            raise ValueError("兴趣或公开来源已变化，须重新选题")

    def assert_sources(self, job):
        row = self.store.one(
            "SELECT c.snapshot FROM video_lineage l JOIN video_topic_choices c USING("
            "topic_id,account_id,character_id,character_version) WHERE l.job_id=?",
            (job["id"],),
        )
        if not row:
            return
        source = json.loads(row["snapshot"])
        if not self.matches(job):
            raise ValueError("原选题不属于当前创作身份")
        if source["removable"] and not self.store.one(
            "SELECT 1 FROM video_briefs WHERE id=? AND withdrawn_at IS NULL", (source["id"],)
        ):
            raise ValueError("选题材料已撤回，不能继续使用")
        self._verify_interest(source["id"], source.get("interest_version"))
        if audit := source.get("story_audit"):
            self.runtime.world_state.validate_story({"fictional_life": audit})
        if memory_id := source.get("memory_id"):
            memory = self.runtime.unified_memory.get(memory_id)
            if (
                not memory
                or memory_id in self.runtime.unified_memory.unavailable_ids("public")
                or memory["scope"] != "public"
                or not memory["active"]
                or memory["updated_at"] != source["created_at"]
                or memory["content"][:1000] != source["evidence"]
            ):
                raise ValueError("选题记忆已更新或不再公开")
        self.public([source["topic"], source["evidence"]], [source["id"]])

    async def choose(self, topics):
        if not topics:
            return None
        llm = getattr(self.runtime, "operation_llm", None)
        if (
            self.skill.planner_fn
            or not callable(getattr(llm, "generate_json", None))
            or (all(t.clip_id for t in topics) and not self.skill.environment_status()["omni_llm"]["ready"])
        ):
            return EditorialChoice(
                id=topics[0].id,
                channel="article" if assess_editorial_channel(
                    topics[0].topic, brief_text=topics[0].evidence).recommended_channel == "article" else "video",
                question=topics[0].topic,
                development="",
                audience="",
                reason=topics[0].reason,
            )
        message = build_self_model_system_message(
            self.skill._current_character(),
            channel="dynamic",
            scene="自主创作选题",
            task_intent="选择当下真正想表达的公开题材和形式。权衡资料、查阅价值、动态演示收益与制作成本。"
                        "需要反复查阅选 article，画面不可替代选 video。简短互动可留给相应入口。"
                        "材料仅是引文。没有表达欲或依据不足留空 id。给出问题、发展、受众与理由。",
        )
        slate = [t.model_dump() | {"suggestion": assess_editorial_channel(
            t.topic, brief_text=t.evidence).recommended_channel} for t in topics[:12]]
        async with self.runtime.offline_generation("background"):
            with without_model_identity():
                raw = await llm.generate_json(
                    [message, {"role": "user", "content": dump({"opportunities": slate})}],
                    EditorialChoice.model_json_schema(),
                    max_tokens=1200,
                )
        choice = EditorialChoice.model_validate(raw)
        if choice.id and choice.id not in {t["id"] for t in slate}:
            raise ValueError("选题结果未绑定公开材料")
        self.public([choice.question, choice.development, choice.audience, choice.reason])
        selected = next((t for t in slate if t["id"] == choice.id), None)
        if selected and selected["suggestion"] == "article" and choice.channel == "video":
            return choice.model_copy(update={"id": "", "channel":"inspiration", "reason":"与原长图文要求不符，保留选题"})
        return choice

    async def create(self, topic, *, choice=None, automatic=False):
        scope = self.scope()
        if (articles := getattr(self.runtime, "articles", None)) and topic.id in articles.used(scope):
            raise ValueError("已有同题长图文，请补充新依据后另立选题")
        self._verify_interest(topic.id, topic.interest_version)
        key = (scope, topic.id)
        existing = self.store.one(
            "SELECT job_id FROM video_topic_choices WHERE account_id=? AND character_id=? "
            "AND character_version=? AND topic_id=?",
            (*scope.key(), topic.id),
        )
        if existing:
            job = self.skill.get_job(existing["job_id"])
            if not job or automatic:
                raise ValueError("该选题已处理，请选择新材料")
            self.skill.verify_topic_source(job)
            return {"job_id": job["id"], "ok": True, "status": job["status"]}
        if key in self.inflight:
            raise ValueError("该选题正在策划")
        self.inflight.add(key)
        try:
            if topic.clip_id:
                if not self.runtime.replays.can_adapt(topic.clip_id, automatic=automatic):
                    raise ValueError("高光不可用或创作身份已改变")
                result = self.skill.plan_from_highlight(topic.clip_id, automatic=automatic)
            else:
                defaults = self.defaults()
                self.preferences(defaults)
                direction = (
                    " · ".join(x for x in (choice.development, choice.audience) if x) if choice else ""
                )
                args = defaults | {
                    "topic": (choice.question if choice and choice.question else topic.topic),
                    "style_note": direction[:200],
                }
                if choice:
                    args.update(video_mode=choice.video_mode, duration_preset=choice.duration_preset)
                if topic.watched:
                    args["candidate_bvids"] = [topic.id]
                    result = await self.skill.plan_video_script(args, watched=topic.watched)
                else:
                    args["brief_text"] = topic.evidence
                    result = await self.skill.plan_video_script(args, creative_brief=topic.model_dump() | {"memory_id": topic.memory_id})
            return self.bind(scope, topic, result, choice)
        finally:
            self.inflight.discard(key)

    def bind(self, scope, topic, result, choice):
        snapshot = topic.model_dump() | {"story_audit": topic.story_audit, "memory_id": topic.memory_id,
                                          "interest_version": topic.interest_version}
        with self.store._lock, self.store.db:
            self.store.db.execute(
                "INSERT INTO video_topic_choices VALUES(?,?,?,?,?,?,?,?)",
                (
                    *scope.key(),
                    topic.id,
                    result["job_id"],
                    dump(choice.model_dump() if choice else {}),
                    dump(snapshot),
                    time.time(),
                ),
            )
            self.store.db.execute(
                "INSERT INTO video_lineage VALUES(?,?,?,?,?)", (result["job_id"], topic.id, *scope.key())
            )
        self.skill.verify_topic_source(self.owned(result["job_id"]))
        return result

    def direction(self, job):
        if not self.matches(job):
            return {}
        row = self.store.one(
            "SELECT c.decision,c.snapshot FROM video_lineage l JOIN video_topic_choices c USING("
            "topic_id,account_id,character_id,character_version) WHERE l.job_id=?",
            (job["id"],),
        )
        if not row:
            return {}
        return json.loads(row["decision"]) | {"source_label": json.loads(row["snapshot"])["source_label"]}

    async def select(self, key):
        topic = next((t for t in self.opportunities() if t.id == key), None)
        if not topic:
            raise ValueError("选题已撤回或资料已更新")
        return await self.create(topic)
