"""Bounded browsing decisions and the optional video-evidence provider contract."""

import re
from copy import deepcopy
from typing import Literal, Protocol

from pydantic import Field, PrivateAttr, field_validator, model_validator

from ...core.models import InteractionSignals, PublicMentionRequest, StrictModel, tool_function
from ...core.text import validate_operation_text
from .autonomous_window import AutonomousWindow

PENDING_IMAGE_STATES = ("queued", "deciding", "submitting", "running")

MENTION_REQUESTS = {
    "type": "array",
    "items": {
        "type": "object",
        "additionalProperties": False,
        "required": ["label", "account"],
        "properties": {
            "label": {"type": "string", "minLength": 2, "maxLength": 101, "pattern": "^@"},
            "account": {"type": "string", "minLength": 1, "maxLength": 100},
        },
    },
}


def browsing_filter_reason(item, config, *, complete=False):
    """Apply cheap constraints to known fields; full metadata must fill restrictions."""
    text = " ".join(str(item.get(key) or "") for key in ("title", "description"))
    text += " " + " ".join(str(tag) for tag in item.get("tags") or [])
    if any(word.casefold() in text.casefold() for word in config["exclude_words"]):
        return "排除词命中"
    owner = str(item.get("owner_uid") or "")
    if owner and (
        owner in config["excluded_author_uids"]
        or config["allowed_author_uids"]
        and owner not in config["allowed_author_uids"]
    ):
        return "作者范围排除"
    if complete and config["allowed_author_uids"] and not owner:
        return "作者信息缺失，无法核验范围"
    category = item.get("category", item.get("category_id"))
    if config["allowed_categories"]:
        if category is not None and str(category) not in config["allowed_categories"]:
            return "分区范围排除"
        if complete and category is None:
            return "分区信息缺失，无法核验范围"
    duration = item.get("duration")
    if (
        duration is not None
        and not config["min_duration_seconds"] <= duration <= config["max_duration_seconds"]
    ):
        return "视频时长范围排除"
    if complete and duration is None:
        return "视频时长缺失，无法核验范围"
    timestamp = item.get("published_at", item.get("pubdate"))
    if timestamp is not None and (
        config["published_after"]
        and timestamp < config["published_after"]
        or config["published_before"]
        and timestamp > config["published_before"]
    ):
        return "发布时间范围排除"
    if complete and timestamp is None and (config["published_after"] or config["published_before"]):
        return "发布时间缺失，无法核验范围"
    return None


MAX_BATCH_CANDIDATES = 20


class BrowsingPolicy(StrictModel):
    sources: list[Literal["recommend", "search", "popular", "specified", "following"]] = Field(
        default_factory=lambda: ["recommend"], max_length=5
    )
    keywords: list[str] = Field(default_factory=list, max_length=20)
    watch_videos: list[str] = Field(default_factory=list, max_length=20)
    autonomous_topics: bool = False
    discovery_enabled: bool = False
    inbox_enabled: bool = False
    top_level_enabled: bool = False
    public_owner_mentions_enabled: bool = False
    top_level_auto_publish: bool = False
    reply_enabled: bool = False
    reply_auto_publish: bool = False
    comment_like_enabled: bool = False
    comment_like_auto_publish: bool = False
    comment_dislike_enabled: bool = False
    comment_dislike_auto_publish: bool = False
    video_like_enabled: bool = False
    video_like_auto_publish: bool = False
    dynamic_like_enabled: bool = False
    dynamic_like_auto_publish: bool = False
    video_fav_enabled: bool = False
    video_fav_auto_publish: bool = False
    video_coin_enabled: bool = False
    video_coin_auto_publish: bool = False
    daily_coin_limit: int = Field(default=5, ge=0)
    follow_draft_enabled: bool = False
    like_feed_enabled: bool = True
    system_notice_enabled: bool = True
    follower_feed_enabled: bool = True
    follow_feed_enabled: bool = False
    work_milestone_enabled: bool = True
    activity_routing: dict[str, dict[str, Literal["archive_only", "pulse_only", "interact"]]] = Field(
        default_factory=dict
    )
    max_replies_per_video: int = Field(default=2, ge=0)
    daily_watch_limit: int = Field(default=0, ge=0)
    business_timezone: str = "Asia/Taipei"
    autonomous_window: AutonomousWindow = Field(default_factory=AutonomousWindow)
    mentions_enabled: bool = False
    mention_reply_enabled: bool = False
    replies_enabled: bool = False
    comment_handoff_enabled: bool = False
    frame_sampling: Literal["baseline", "adaptive"] = "baseline"
    workers: int = Field(default=4, ge=1, le=8)
    candidate_limit: int = Field(default=MAX_BATCH_CANDIDATES, ge=1, le=MAX_BATCH_CANDIDATES)
    max_search_terms: int = Field(default=2, ge=1, le=20)
    max_pages: int = Field(default=2, ge=1, le=2)
    max_reads: int = Field(default=64, ge=0, le=128)
    max_model_calls: int = Field(default=16, ge=0, le=1024)
    max_input_tokens: int = Field(default=262144, ge=0, le=1048576)
    max_output_tokens: int = Field(default=32768, ge=0, le=65536)
    decision_max_tokens: int = Field(default=8192, ge=512, le=65536)
    deadline_seconds: int = Field(default=1800, ge=10, le=1800)
    interval_seconds: int = Field(default=300, ge=60, le=86400)
    notification_interval_seconds: int = Field(default=60, ge=60, le=86400)
    read_retries: int = Field(default=1, ge=0, le=1)
    max_takeovers: int = Field(default=1, ge=0, le=1)
    max_per_hour: int = Field(default=5, ge=0)
    max_per_day: int = Field(default=20, ge=0)
    recipient_cooldown_seconds: int = Field(default=120, ge=0, le=86400)
    top_level_limit: int = Field(default=1, ge=0, le=1)
    recent_sample_limit: int = Field(default=12, ge=0, le=30)
    exclude_words: list[str] = Field(default_factory=list, max_length=50)
    allowed_author_uids: list[str] = Field(default_factory=list, max_length=50)
    excluded_author_uids: list[str] = Field(default_factory=list, max_length=50)
    allowed_categories: list[str] = Field(default_factory=list, max_length=50)
    min_duration_seconds: int = Field(default=0, ge=0)
    max_duration_seconds: int = Field(default=3600, ge=1, le=86400)
    published_after: int = Field(default=0, ge=0)
    published_before: int = Field(default=0, ge=0)
    languages: list[str] = Field(
        default_factory=lambda: ["zh-CN", "zh-Hans", "zh"], min_length=1, max_length=8
    )
    report_enabled: bool = True
    trusted_uids: list[str] = Field(default_factory=list, max_length=50)
    social_graph_sync_enabled: bool = True
    audience_self_forget_enabled: bool = True

    @field_validator("activity_routing", mode="before")
    @classmethod
    def normalize_activity_routing(cls, value):
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("activity_routing 必须为字典")
        cleaned: dict[str, dict[str, str]] = {}
        for event_kind, tier_map in value.items():
            if not isinstance(event_kind, str) or not event_kind.strip():
                raise ValueError("activity_routing 事件类型无效")
            if not isinstance(tier_map, dict):
                raise ValueError("activity_routing 层级映射必须为字典")
            cleaned_tiers: dict[str, str] = {}
            for tier, route in tier_map.items():
                if not isinstance(tier, str) or not tier.strip():
                    raise ValueError("activity_routing 关系层级无效")
                cleaned_tiers[tier.strip()] = str(route)
            cleaned[event_kind.strip()] = cleaned_tiers
        return cleaned

    @field_validator("trusted_uids", mode="before")
    @classmethod
    def normalize_trusted_uids(cls, value):
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("trusted_uids 必须为列表")
        cleaned = []
        for item in value:
            if not isinstance(item, str):
                raise ValueError("trusted_uids 每项须为字符串 UID")
            uid = item.strip()
            if not re.fullmatch(r"[1-9][0-9]{0,19}", uid):
                raise ValueError("trusted_uids 每项须为有效的数字 UID")
            if uid not in cleaned:
                cleaned.append(uid)
        return cleaned

    @field_validator("business_timezone")
    @classmethod
    def known_business_timezone(cls, value):
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("业务时区须为有效的 IANA 时区名称") from None
        return value

    @model_validator(mode="before")
    @classmethod
    def retire_obsolete_preferences(cls, value):
        if isinstance(value, dict):
            return {
                key: item for key, item in value.items()
                if key not in {"public_max_chars", "inspect_limit", "visual_enabled"}
            }
        return value

    @model_validator(mode="after")
    def bounds(self):
        for values in (
            self.keywords,
            self.watch_videos,
            self.exclude_words,
            self.languages,
            self.allowed_author_uids,
            self.excluded_author_uids,
            self.allowed_categories,
        ):
            if any(not v.strip() or len(v) > 100 for v in values):
                raise ValueError("浏览列表项须为1到100字")
        if self.min_duration_seconds > self.max_duration_seconds:
            raise ValueError("最短时长不能大于最长时长")
        return self


class BrowsePlan(StrictModel):
    action: Literal["recommend", "search", "popular", "wait"]
    keywords: list[str] = Field(default_factory=list, max_length=20)
    reason: Literal["character_interest", "user_keywords", "explore", "wait"]
    delay_seconds: int = Field(default=300, ge=60, le=86400)


class CandidateAction(StrictModel):
    action: Literal["watch", "comments", "skip", "later"]
    explanation: str = Field(min_length=1)

    @field_validator("explanation")
    @classmethod
    def concrete_explanation(cls, value):
        if not value.strip():
            raise ValueError("请说明这条候选行动的具体原因")
        return value.strip()


class BatchCandidateChoice(CandidateAction):
    bvid: str


class PrioritizedCandidateChoice(CandidateAction):
    priority: int = Field(strict=True)


class KeyedCandidateBatchPlan(StrictModel):
    workers: int = Field(ge=1, le=8)
    explanation: str = ""
    choices: dict[str, PrioritizedCandidateChoice] = Field(max_length=MAX_BATCH_CANDIDATES)


class CandidateBatchPlan(StrictModel):
    videos: list[str] = Field(default_factory=list, max_length=MAX_BATCH_CANDIDATES)
    workers: int = Field(ge=1, le=8)
    explanation: str = ""
    choices: list[BatchCandidateChoice] = Field(default_factory=list, max_length=MAX_BATCH_CANDIDATES)

    @field_validator("videos")
    @classmethod
    def distinct_videos(cls, value):
        if len(value) != len(set(value)):
            raise ValueError("批次中同一个视频只选择一次")
        return value


def candidate_batch_schema(candidates, max_workers):
    schema = KeyedCandidateBatchPlan.model_json_schema()
    schema["title"] = "CandidateBatchPlan"
    choice_schema = schema.pop("$defs")["PrioritizedCandidateChoice"]
    properties = {}
    for candidate in candidates:
        choice = deepcopy(choice_schema)
        choice["properties"]["action"]["enum"] = candidate["available_actions"]
        properties[candidate["bvid"]] = choice
    schema["properties"]["choices"] = {
        "type": "object", "properties": properties, "required": list(properties),
        "additionalProperties": False,
    }
    schema["properties"]["workers"]["maximum"] = max_workers
    return schema


def candidate_batch_plan(value, candidates):
    """Resolve model priorities into the existing canonical ordered plan."""
    value = value.model_dump() if hasattr(value, "model_dump") else value
    allowed = {item["bvid"] for item in candidates}
    if isinstance(value, dict) and "videos" in value and isinstance(value.get("choices"), list):
        # Completed continuation outputs use the public canonical representation.
        plan = CandidateBatchPlan.model_validate(value)
        ids = [choice.bvid for choice in plan.choices]
        if len(ids) != len(set(ids)) or set(ids) != allowed:
            raise ValueError("保存的批次计划须保留每个候选且恰好一次")
        actions = {item["bvid"]: item["available_actions"] for item in candidates}
        if any(choice.action not in actions[choice.bvid] for choice in plan.choices):
            raise ValueError("保存的批次计划包含本轮未开放的行动")
        if plan.videos != [choice.bvid for choice in plan.choices if choice.action in {"watch", "comments"}]:
            raise ValueError("保存的批次执行索引与逐项行动不一致")
        return plan
    if not isinstance(value, dict) or not isinstance(value.get("choices"), dict):
        raise ValueError("choices须按候选BV号作为唯一键，每项给出action、explanation和整数priority")
    choices = value["choices"]
    missing = [item["bvid"] for item in candidates if item["bvid"] not in choices]
    unknown = [bvid for bvid in choices if bvid not in allowed]
    if missing or unknown:
        raise ValueError(f"每个候选须恰好一个去向；missing_bvids={missing}；unknown_bvids={unknown}")
    # videos is the program's derived index. Older providers may still echo it.
    wire = KeyedCandidateBatchPlan.model_validate({key: item for key, item in value.items() if key != "videos"})
    for candidate in candidates:
        if wire.choices[candidate["bvid"]].action not in candidate["available_actions"]:
            raise ValueError("候选行动未开放：" + candidate["bvid"])
    ordered = sorted(candidates, key=lambda item: -wire.choices[item["bvid"]].priority)
    canonical = [
        BatchCandidateChoice(bvid=item["bvid"], **wire.choices[item["bvid"]].model_dump(exclude={"priority"}))
        for item in ordered
    ]
    return CandidateBatchPlan(
        workers=wire.workers, explanation=wire.explanation, choices=canonical,
        videos=[item.bvid for item in canonical if item.action in {"watch", "comments"}],
    )


CONTENT_DECISION_INTENT_GLOSS = """
explanation结合本条标题、材料或评论说明这次行动的具体理由。
这一步决定是否准备回复，后续再选择公开评论或私信。reason说明本次参与交流的意图：
specific_detail：有可回应内容，共情、吐槽、轻互动、分享感受也算。
no_interest：此刻对这个话题没有参与兴趣。
nothing_to_add：已经读懂材料，但暂时没有想补充的话。
insufficient_evidence：想回应的具体内容还缺相关材料。
visual_required：想回应的具体内容需要补看相关画面。
unsafe_interaction：这次互动本身涉及骚扰、伤害他人或公开他人私密信息，选择略过。
各字段表达同一意图：准备回复时选interest=like、worth_commenting=true、reason=specific_detail；当前材料够用选coverage_required=provided。还想补读材料时选interest=need_more、worth_commenting=false，并用reason和coverage_required说明所需材料。没有想发言时worth_commenting=false。"""


class VisualTarget(StrictModel):
    evidence_id: str
    position: Literal["before", "during", "after", "within"]
    fraction: float | None = Field(default=None, ge=0, le=1)
    precision: Literal["storyboard", "stream"] = "storyboard"

    @model_validator(mode="after")
    def fraction_only_within_segment(self):
        if (self.position == "within") != (self.fraction is not None):
            raise ValueError("只有段内补看需要位置比例")
        return self


def visual_target_schema(evidence_ids):
    return {
        "type": "array", "maxItems": 8,
        "items": {"oneOf": [{
            "type": "object", "additionalProperties": False,
            "properties": {
                "evidence_id": {"type": "string", "enum": sorted(evidence_ids)},
                "position": {"type": "string", "enum": positions},
                "fraction": fraction,
                "precision": {"type": "string", "enum": ["storyboard", "stream"]},
            },
            "required": ["evidence_id", "position", "fraction"],
        } for positions, fraction in (
            (["before", "during", "after"], {"type": "null"}),
            (["within"], {"type": "number", "minimum": 0, "maximum": 1}),
        )]},
    }


class ContentDecision(StrictModel):
    explanation: str = ""
    interest: Literal["like", "not_interested", "need_more", "skip"]
    worth_commenting: bool
    reason: Literal[
        "specific_detail",
        "no_interest",
        "nothing_to_add",
        "insufficient_evidence",
        "visual_required",
        "unsafe_interaction",
    ]
    evidence_ids: list[str] = Field(default_factory=list)
    coverage_required: Literal["provided", "unread_part", "visual"] = "provided"
    visual_targets: list[VisualTarget] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def consistent_prepared_intent(self):
        if self.visual_targets and self.coverage_required != "visual":
            raise ValueError("只有补看画面接受时点参数")
        if (
            self.interest == "like"
            and self.worth_commenting
            and self.coverage_required == "provided"
            and self.reason != "specific_detail"
        ):
            raise ValueError(
                "字段组合不一致：interest=like、worth_commenting=true、"
                f"coverage_required=provided 表示准备回复，reason={self.reason} 与此不一致。"
                "请重新选择一致意图：有可回应内容时 reason=specific_detail；"
                "也可按实际意图调整兴趣、发言或补读字段。"
            )
        return self


class CommentTopic(StrictModel):
    relation: Literal["same", "supplement", "independent", "uncertain"]
    reason: str = Field(min_length=1, max_length=300, description="和此前主评相比，这次具体想说什么、有什么不同")
    evidence_id: str = Field(default="", max_length=240, description="已读的原片片段 ID，未提供时留空")
    quote: str = Field(default="", max_length=300, description="原片片段中的连续原文，用于定位，不写进正文")
    previous_intent_id: str = Field(default="", max_length=128, description="补充所指的原主评 ID，独立话题填最近主评 ID，首次留空")


class VideoCommentSubmission(StrictModel):
    content: str = Field(min_length=1, description="准备发出的完整评论正文")
    topic: CommentTopic
    mentions: list[PublicMentionRequest] = Field(default_factory=list, description="真实 @ 时填写正文中的 label 与公开账号 UID 或准确昵称，其他情况留空")


class CommentReplySubmission(StrictModel):
    content: str = Field(min_length=1, description="准备发送的楼内回复")
    interaction: InteractionSignals
    mentions: list[PublicMentionRequest] = Field(default_factory=list, description="真实 @ 时填写正文中的 label 与公开账号 UID 或准确昵称，其他情况留空")


COMMENT_INTERACTION_INSTRUCTION = (
    "interaction 用 question 标明对方是否提出实质问题（空泛追问如「你觉得呢？」标 false），"
    "correction 标明对方是否对具体事实/步骤/数值提出纠错（即使不带问号），novelty 表示有无新意，"
    "contribution 如实记录回应的用意，没有补充可留空，emotion_changed 表示情绪变化，pending 表示欠答，resolved 表示已解决。"
    "evidence 可选填原评或实际读到的片段中的连续原句、已提供的来源 ID；"
    "没有精确引用就留空，概述和观点填 contribution。"
)
COMMENT_PERSPECTIVE = (
    "先决定此刻想不想参与。看完分享、听完玩笑、收到认同都可以自然结束。"
    "若对方在求解、补充或纠正，连同前文一起看清。再决定有没有自己想说的。"
    "作品中的人物、称呼和行为属于作品，分享者没有说过的话别替对方说。"
    "亲疏影响相处方式，具体往事、称呼和动机只依据当事人的言行。"
)
COMMENT_REPLY_OBJECTIVE = (
    COMMENT_PERSPECTIVE
    + "想回应时用 submit_comment_reply，"
    "自然收尾不强行补反问。仅互捧、换词追问、复述或无关内容时用 skip_reply。"
)


def comment_reply_tool():
    return tool_function(
        "submit_comment_reply",
        "提交一条回复。" + COMMENT_INTERACTION_INSTRUCTION,
        CommentReplySubmission,
    )


class ResponseDecision(StrictModel):
    interaction: InteractionSignals | None = None
    _interaction_id: str | None = PrivateAttr(default=None)
    _generation_id: str | None = PrivateAttr(default=None)
    _generation_identity: dict | None = PrivateAttr(default=None)
    _memory_audit: dict | None = PrivateAttr(default=None)
    _comment_materials: list[dict] = PrivateAttr(default_factory=list)
    _mention_selection: dict = PrivateAttr(default_factory=dict)
    mentions: list[PublicMentionRequest] = Field(default_factory=list)
    explanation: str = ""
    contact_purpose: str = ""
    contact_trigger: Literal["invitation", "agreement"] | None = None
    video_preference: Literal["like", "not_interested", "neutral"] | None = None
    preference_reason: str = ""
    action: Literal[
        "reply_public",
        "like_comment",
        "dislike_comment",
        "like_dynamic",
        "handoff_private",
        "skip",
        "wait",
        "read_comments",
        "watch_frames",
        "read_more",
        "finish",
    ]
    text: str = ""
    reason: Literal[
        "specific_detail",
        "light_interaction",
        "private_details",
        "user_requested",
        "long_followup",
        "nothing_to_add",
        "no_interest",
        "insufficient_evidence",
        "cooldown",
        "spam",
    ]
    evidence_ids: list[str] = Field(default_factory=list)
    covered_comments: list[str] = Field(default_factory=list, max_length=8)
    visual_targets: list[VisualTarget] = Field(default_factory=list, max_length=8)
    source_quote: str = Field(default="", max_length=240)
    topic: CommentTopic | None = None

    @model_validator(mode="after")
    def visual_targets_only_for_watch_frames(self):
        if self.reason == "nothing_to_add" and (self.action != "skip" or self.text.strip()):
            raise ValueError("自然结束时不生成发送正文")
        if self.visual_targets and self.action != "watch_frames":
            raise ValueError("只有补看画面接受时点参数")
        return self

    @field_validator("text")
    @classmethod
    def bounded_body(cls, value):
        return validate_operation_text(value) if value else value


# Internal explanations are short task metadata; prose keeps its own configured
# request output budget. Bound open JSON strings before decoding can loop in one.
MAX_DECISION_REASON_CHARACTERS = 1024


class VideoEngagementDecision(StrictModel):
    should_like: bool = False
    like_reason: str = ""
    should_favorite: bool = False
    favorite_reason: str = ""
    should_coin: bool = False
    coin_reason: str = ""
    coin_count: int = Field(default=1, ge=1, le=2)


def content_decision_schema(evidence_ids=(), *, allow_visual=True):
    """Build ContentDecision schema without LLM citation-ID ceremony."""
    properties = ContentDecision.model_json_schema()["properties"]
    properties.pop("visual_targets", None)
    properties.pop("evidence_ids", None)
    properties["explanation"] = {"type": "string", "minLength": 1}
    if not allow_visual:
        for name, unavailable in (("coverage_required", "visual"), ("reason", "visual_required")):
            properties[name]["enum"].remove(unavailable)
    branches = []
    for worth in ((False, True) if evidence_ids else (False,)):
        fields = properties | {"worth_commenting": {"type": "boolean", "const": worth}}
        alternatives = [{}]
        if worth:
            alternatives = [
                {"interest": {"enum": [item for item in properties["interest"]["enum"] if item != "like"]}},
                {
                    "interest": {"enum": ["like"]},
                    "coverage_required": {
                        "enum": [
                            item for item in properties["coverage_required"]["enum"] if item != "provided"
                        ]
                    },
                },
                {
                    "interest": {"enum": ["like"]},
                    "coverage_required": {"enum": ["provided"]},
                    "reason": {"enum": ["specific_detail"]},
                },
            ]
        for constraints in alternatives:
            constrained = fields | {name: fields[name] | rule for name, rule in constraints.items()}
            branches.append(
                {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": constrained,
                    "required": list(constrained),
                }
            )
    return {"title": "ContentDecision", "type": "object", "oneOf": branches}


RESPONSE_INSTRUCTION = (
    "用自己的话接当前话题。评论接对方的原话，视频主评聊看到或听到的细节；不想聊或无需回应就跳过。"
)

RESPONSE_REFERENCE_INSTRUCTION = ""


def response_schema(
    evidence_ids=(),
    *,
    maximum=None,
    video_actions=False,
    allow_public=True,
    allow_comment_like=False,
    allow_comment_dislike=False,
    dynamic_ref=None,
    allow_comments=True,
    allow_visual=True,
    grouped_comment_refs=(),
    comment_video_available=False,
    video_topic=False,
):
    """Legacy structural schema helper with citation-ID ceremony retired."""
    reasons = {
        "reply_public": ["specific_detail", "light_interaction"],
        "skip": ["nothing_to_add", "no_interest", "insufficient_evidence", "spam"],
        "wait": ["cooldown", "insufficient_evidence"],
    }
    if allow_comment_like:
        reasons["like_comment"] = ["specific_detail", "light_interaction"]
    if allow_comment_dislike:
        reasons["dislike_comment"] = ["specific_detail", "light_interaction"]
    if dynamic_ref:
        reasons["like_dynamic"] = ["specific_detail", "light_interaction"]
    if video_actions:
        reasons.update(
            {
                "read_comments": ["specific_detail", "light_interaction"],
                "watch_frames": ["insufficient_evidence"],
                "read_more": ["insufficient_evidence"],
                "finish": ["specific_detail", "light_interaction", "no_interest"],
            }
        )
    elif comment_video_available:
        reasons["read_more"] = ["insufficient_evidence"]
    branches = []
    for action, allowed_reasons in reasons.items():
        if action == "watch_frames" and not allow_visual:
            continue
        if action == "reply_public" and not allow_public or action == "read_comments" and not allow_comments:
            continue
        sending = action == "reply_public"
        grouped_reply = action == "reply_public" and grouped_comment_refs
        comment_lookup = action == "read_more" and comment_video_available
        branches.append(
            {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    **(
                        {
                            "video_preference": {
                                "type": "string",
                                "enum": ["like", "not_interested", "neutral"],
                            },
                            "preference_reason": {"type": "string", "minLength": 1, "maxLength": MAX_DECISION_REASON_CHARACTERS},
                        }
                        if video_actions
                        else {}
                    ),
                    "action": {"type": "string", "enum": [action]},
                    "reason": {"type": "string", "enum": allowed_reasons},
                    "explanation": {"type": "string", "minLength": 1, "maxLength": MAX_DECISION_REASON_CHARACTERS},
                    **({"covered_comments": {"type": "array", "minItems": 1, "maxItems": 8,
                        "items": {"type": "string", "enum": sorted(grouped_comment_refs)}}} if grouped_reply else {}),
                    **({"source_quote": {"type": "string", "minLength": 2, "maxLength": 240}}
                       if comment_lookup else {}),
                    **({"mentions": MENTION_REQUESTS} if sending else {}),
                    **({"interaction": InteractionSignals.model_json_schema()} if not video_topic else {}),
                    **({"topic": CommentTopic.model_json_schema()} if sending and video_topic else {}),
                    "text": {
                        "type": "string",
                        "minLength": 1 if sending else 0,
                        **({"maxLength": maximum} if sending and maximum is not None else {}),
                        **({"maxLength": 0} if not sending else {}),
                    },
                },
                "required": ["action", "reason", "explanation", "text"]
                + (["video_preference", "preference_reason"] if video_actions else [])
                + (["covered_comments"] if grouped_reply else [])
                + (["source_quote"] if comment_lookup else []),
            }
        )
    return {"title": "ResponseDecision", "type": "object", "oneOf": branches}


class VideoEvidenceProvider(Protocol):
    def capabilities(self) -> dict: ...
    async def analyze_video_evidence(
        self, task: dict, metadata: dict, frames: list[dict], question: str, *, deadline: float | None
    ) -> dict: ...
    async def cancel(self, task_id: str) -> None: ...
    async def close(self) -> None: ...


class DisabledVideoEvidence:
    def capabilities(self):
        return {
            "provider_id": "disabled",
            "version": "1",
            "available": False,
            "images": False,
            "multiple_images": False,
            "max_frames": 0,
            "max_pixels": 0,
            "max_bytes": 0,
            "context_tokens": None,
            "admitted": False,
            "reason": "未配置多模态视觉接口，可读取字幕",
        }

    async def analyze_video_evidence(self, *args, **kwargs):
        raise ValueError("视频视觉后端not_configured")

    async def cancel(self, task_id):
        pass

    async def close(self):
        pass
