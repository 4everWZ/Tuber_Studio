"""Native OpenAI function tool schemas, boundary executors, and speech post-guard."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from ...core.errors import PlatformRejected, PublishUncertain
from ...core.models import content_hash
from ...core.text import detect_reasoning_leak, validate_comment_body, validate_operation_text
from ...infra.web_client.fetch import fetch_excerpt
from ...infra.web_client.search import search_public_web
from ...persona.memory.unified import propose_public_memory
from .control import canonical_intent
from .follow_drafts import create_follow_draft
from .l2_bridge import (
    EmbodimentService,
    MemoryScope,
    execute_saved_memory_tool,
    recall_history,
    recall_history_tool_schema,
    saved_memory_tool_schemas,
    slice_video_segments,
)
from .quotas import BrowsingQuotas

ALL_OPERATION_TOOL_NAMES = (
    "search_web",
    "inspect_video_frames",
    "read_video_segment",
    "inspect_self_appearance",
    "save_memory",
    "recall_history",
    "like_video",
    "skip_reply",
    "queue_dm_handoff",
    "get_account_status",
    "propose_follow",
)

_INTERNAL_TAG_RE = re.compile(
    r"<(?:think|thought|tool_call|analysis)>.*?</(?:think|thought|tool_call|analysis)>|<\|[^|>]+\|>",
    re.DOTALL,
)
_BRACKET_TAG_RE = re.compile(r"(?:[（(]?\s*指\s*ref\s*:\s*\d+\s*[)）]?|\[(?:ref:\d+|e\d+(?:\|[^\]]*)?)\])", re.IGNORECASE)
_WORD_REF_RE = re.compile(r"(?<![A-Za-z0-9_])ref:\d+(?![A-Za-z0-9_])", re.IGNORECASE)
_FORBIDDEN_WRAPPER_KEYS = frozenset({"action", "evidence_ids", "text_ref", "quote_ref", "public_text_ref", "source_ids"})
_META_ANNOUNCEMENT_PREFIX_RE = re.compile(
    r"^\s*(?:"
    r"(?:主评|评论|回复|留言|动态|私信)(?:就发这句|文案|内容|如下)?"
    r"|(?:已|就|拟|准备|打算)发(?:主评|评论|回复|动态|这句)?"
    r"|(?:Comment|Reply|Draft|Response|Output)\s*"
    r")\s*[:：]",
    re.IGNORECASE,
)
_META_PROTOCOL_MENTION_RE = re.compile(
    r"(?:"
    r"私信转接不适用(?:这个|当前|该)?场景"
    r"|不适用(?:于)?\s*(?:queue_dm_handoff|propose_follow|like_video|skip_reply)"
    r"|(?:queue_dm_handoff|propose_follow|skip_reply|inspect_video_frames|read_video_segment)\s*(?:工具|不适用|无法)"
    r")",
    re.IGNORECASE,
)
_UNCONFIRMED_PUBLICATION_MEMORY_RE = re.compile(
    r"(?:"
    r"(?:^|[，,。；;\s])(?:我|本人|已经|已|刚|刚刚|刚才)?(?:发了|发布了|发过|发表了|发出|发送了|留了|写好并发了|评论了|回复了)\s*(?:一条|这?条)?(?:主评|评论|回复|动态|私信)"
    r"|(?:^|[，,。；;\s])(?:已发主评|已发布主评|已评论|已回复|已发动态|已发送私信)"
    r"|(?:在|给|对)\s*(?:BV[0-9A-Za-z]{10}|这[条个]?(?:视频|动态|评论))[^\n。]{0,24}(?:发了主评|留了主评|发了评论|留了评论|发了回复|已发主评|已评论|已回复)"
    r")",
    re.IGNORECASE,
)
_DRAFTING_MEMORY_CHANNELS = frozenset(
    {"video_browsing", "comment_reply", "comment_draft", "dynamic_post", "direct_message"}
)


def detect_unconfirmed_publication_memory(text: str) -> str | None:
    """Reject memory writes during drafting that claim unconfirmed platform publication."""
    stripped = str(text or "").strip()
    if not stripped:
        return None
    if _UNCONFIRMED_PUBLICATION_MEMORY_RE.search(stripped):
        return "起草阶段尚未实际发布到平台，禁止将未确认发送的草稿或评论行为写入长期记忆"
    return None


def sanitize_spoken_text(text: str | None) -> str:
    """Strip accidental model reasoning or chat control tokens from plain-text speech."""
    cleaned = _INTERNAL_TAG_RE.sub("", str(text or ""))
    cleaned = re.sub(r"\A[\s\S]*?</(?:think|thought|analysis)>", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


def detect_internal_protocol_leak(text: str) -> str | None:
    """Reject internal citation ceremony or JSON-wrapped speech in final plain text."""
    stripped = str(text or "").strip()
    if not stripped:
        return None
    if _BRACKET_TAG_RE.search(stripped) or _WORD_REF_RE.search(stripped):
        return "正文不能包含 [ref:N]、ref:N 或 [eN] 编号"
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            parsed = json.loads(stripped)
        except Exception:
            parsed = None
        if isinstance(parsed, dict) and (_FORBIDDEN_WRAPPER_KEYS & parsed.keys() or set(parsed.keys()) <= {"text", "content", "reason"}):
            return "正文不能是 JSON 包裹结构，请直接说出自然话语"
    if _META_ANNOUNCEMENT_PREFIX_RE.search(stripped):
        return "正文不能包含「主评就发这句：」「已发主评：」「Comment:」等元说明前缀，请直接说出自然话语"
    if _META_PROTOCOL_MENTION_RE.search(stripped):
        return "正文不能提及内部工具或「私信转接不适用」等协议说明"
    if leak := detect_reasoning_leak(stripped):
        return leak
    return None


def validate_spoken_output(text: str, *, kind: str = "reply_public", max_length: int | None = None) -> str:
    """Apply lightweight post-guard and core text safety checks to plain-text speech."""
    cleaned = sanitize_spoken_text(text)
    if leak := detect_internal_protocol_leak(cleaned):
        raise ValueError(leak)
    validated = (
        validate_comment_body(cleaned)
        if kind in {"comments", "comment_reply", "reply_public", "top_level"}
        else validate_operation_text(cleaned)
    )
    if max_length is not None and len(validated) > max_length:
        raise ValueError(f"正文超过长度上限（最多{max_length}字）")
    return validated


def _response_tool(name: str, description: str, parameters: dict[str, Any]) -> dict[str, Any]:
    return {"type": "function", "name": name, "description": description, "parameters": parameters}


def operation_tool_definitions(
    *,
    format: str = "responses",
    include: tuple[str, ...] | list[str] | set[str] | None = None,
) -> list[dict[str, Any]]:
    """Build native tool definitions for search, video inspection, memory, and control."""
    allowed = set(include) if include is not None else set(ALL_OPERATION_TOOL_NAMES)
    tools: list[dict[str, Any]] = []

    if "search_web" in allowed:
        tools.append(
            _response_tool(
                "search_web",
                "联网搜索公开网页资料，核实不确定的外部知识、版本号、人物或事件事实。",
                {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "简短精准的公开搜索关键词。"},
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            )
        )
    if "inspect_video_frames" in allowed:
        tools.append(
            _response_tool(
                "inspect_video_frames",
                "查看视频指定分P和时间区间的真实画面帧，确认字幕没说清的画面细节、数字或操作。",
                {
                    "type": "object",
                    "properties": {
                        "part": {"type": ["integer", "null"], "description": "分P序号（从1开始），单P可传null或1。"},
                        "start_seconds": {"type": "number", "description": "起始秒数。"},
                        "end_seconds": {"type": "number", "description": "结束秒数。"},
                        "reason": {"type": "string", "description": "想看这段画面的具体问题。"},
                    },
                    "required": ["start_seconds", "end_seconds", "reason"],
                    "additionalProperties": False,
                },
            )
        )
    if "read_video_segment" in allowed:
        tools.append(
            _response_tool(
                "read_video_segment",
                "读取视频指定分P或时间范围内的详细字幕／文稿片段，支持长视频分段精读。",
                {
                    "type": "object",
                    "properties": {
                        "part": {"type": ["integer", "null"], "description": "分P序号（从1开始）。"},
                        "start_seconds": {"type": ["number", "null"], "description": "可选起始秒数。"},
                        "end_seconds": {"type": ["number", "null"], "description": "可选结束秒数。"},
                    },
                    "required": [],
                    "additionalProperties": False,
                },
            )
        )
    if "inspect_self_appearance" in allowed:
        tools.append(
            _response_tool(
                "inspect_self_appearance",
                "仅当视频、评论、动态或私信话题实际提及你的外观、穿搭、形态（Q版/成女）或配图构思时调用，查看当前穿戴造型与参考外观；普通日常话题切勿调用。",
                {
                    "type": "object",
                    "properties": {
                        "include_image": {
                            "type": "boolean",
                            "default": True,
                            "description": "是否附带当前造型参考图以供视觉核对，默认 true。",
                        },
                        "form": {
                            "type": "string",
                            "enum": ["active", "q", "mature"],
                            "default": "active",
                            "description": "要查看的形态：active（当前形态）、q（Q版）或 mature（成女）。",
                        },
                    },
                    "required": [],
                    "additionalProperties": False,
                },
            )
        )
    if "save_memory" in allowed:
        for schema in saved_memory_tool_schemas(format="responses", allow_save=True, allow_update=False, allow_delete=False):
            if schema.get("name") == "save_memory":
                schema = dict(schema)
                schema["description"] = (
                    "将长期有效的稳定偏好、观众特点或已核实的长期事实写入公开记忆（只写已确认的观察或长期偏好；"
                    "当前仍在起草、尚未经审批送达的评论／回复／动态绝不可写成「已发主评／已评论／已回复／已发布」）。"
                )
                params = dict(schema.get("parameters") or {})
                props = dict(params.get("properties") or {})
                if isinstance(props.get("content"), dict):
                    props["content"] = {
                        **props["content"],
                        "description": "清晰、独立的长期事实或观众偏好；严禁写入尚未确认送达的草稿或假定已发出的平台操作。",
                    }
                    params["properties"] = props
                    schema["parameters"] = params
            tools.append(schema)
    if "recall_history" in allowed:
        tools.append(recall_history_tool_schema(format="responses"))
    if "like_video" in allowed:
        tools.append(
            _response_tool(
                "like_video",
                "表达对当前视频的真实喜欢／收藏／投币态度（与是否留言评论相互独立）。",
                {
                    "type": "object",
                    "properties": {
                        "like": {"type": "boolean", "description": "是否点赞这个视频。"},
                        "favorite": {"type": "boolean", "description": "是否特别值得收藏（标准更高）。"},
                        "coin": {"type": "boolean", "description": "是否投币支持（需开启视频投币且未超每日限额）。"},
                        "coin_count": {"type": "integer", "enum": [1, 2], "description": "投币数量（1 或 2，默认 1）。"},
                        "reason": {"type": "string", "description": "简短真实的喜欢或判断理由。"},
                    },
                    "required": ["like", "favorite", "reason"],
                    "additionalProperties": False,
                },
            )
        )
    if "skip_reply" in allowed:
        tools.append(
            _response_tool(
                "skip_reply",
                "明确选择本次不发言、不回复或暂时跳过（结束本次而不输出公开／私信文本）。",
                {
                    "type": "object",
                    "properties": {
                        "reason": {
                            "type": "string",
                            "description": "简洁原因码。看懂但没有补充用 nothing_to_add，无兴趣用 no_interest，另可用 addressed_other / cooldown / handled / duplicate。",
                        },
                        "explanation": {"type": "string", "description": "简短内部原因说明。"},
                    },
                    "required": ["reason", "explanation"],
                    "additionalProperties": False,
                },
            )
        )
    if "queue_dm_handoff" in allowed:
        tools.append(
            _response_tool(
                "queue_dm_handoff",
                "仅当当前评论存在对方对本账号的明确私聊邀请时，将原话与收件人交由私信模块接手处理。",
                {
                    "type": "object",
                    "properties": {
                        "reason": {"type": "string", "description": "为何转入私信处理。"},
                        "summary": {"type": "string", "description": "私信需要承接的话题摘要。"},
                    },
                    "required": ["reason", "summary"],
                    "additionalProperties": False,
                },
            )
        )
    if "get_account_status" in allowed:
        tools.append(
            _response_tool(
                "get_account_status",
                "只读查询当前登录 B 站账号的粉丝数、播放与获赞总览、24h/7d变化趋势、未读计数及近期投稿表现。",
                {
                    "type": "object",
                    "properties": {
                        "force_refresh": {"type": "boolean", "description": "是否强制联网刷新账号统计，默认 false。"},
                    },
                    "additionalProperties": False,
                },
            )
        )
    if "propose_follow" in allowed:
        tools.append(
            _response_tool(
                "propose_follow",
                "向号主提交一条需要人工审核确认的关注草稿建议（绝不自动关注，必须由号主逐条审批）。",
                {
                    "type": "object",
                    "properties": {
                        "uid": {"type": "string", "description": "建议关注的 B 站用户 UID。"},
                        "name": {"type": "string", "description": "对方用户名/昵称。"},
                        "reason": {"type": "string", "description": "为什么建议关注这个账号的简洁理由。"},
                    },
                    "required": ["uid", "name", "reason"],
                    "additionalProperties": False,
                },
            )
        )
    if format == "chat":
        return [
            {
                "type": "function",
                "function": {
                    "name": item["name"],
                    "description": item.get("description", ""),
                    "parameters": item.get("parameters", {"type": "object", "properties": {}}),
                },
            }
            for item in tools
        ]
    return tools


@dataclass
class OperationToolSession:
    """Boundary-enforced executor and provenance recorder for one operations turn loop."""

    channel: str
    character: dict[str, Any]
    account_id: str
    store: Any = None
    unified_memory: Any = None
    settings: Any = None
    material: dict[str, Any] | None = None
    self_uid: str | None = None
    resource: str | None = None
    root_id: str | None = None
    video_engagement_enabled: bool = False
    visual_allowed: bool = False
    web_search_allowed: bool = True
    handoff_eligibility: dict[str, Any] = field(default_factory=dict)
    account_stats: Any = None
    embodiment_service: Any = None
    browsing: Any = None
    adapter: Any = None
    operations: Any = None
    quotas: Any = None
    policy: dict[str, Any] = field(default_factory=dict)
    video_coin_enabled: bool | None = None
    video_coin_auto_publish: bool | None = None
    daily_coin_limit: int | None = None
    follow_draft_enabled: bool | None = None
    search_fn: Callable[[str], Awaitable[list[str]]] | None = None
    web_url_allowed: Callable[[httpx.URL], bool] | None = None
    inspect_frames_fn: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None
    recall_fn: Callable[[dict[str, Any], dict[str, Any] | None], dict[str, Any]] | None = None
    provenance: list[str] = field(default_factory=list)
    read_segments: list[dict[str, Any]] = field(default_factory=list)
    inspected_frames: list[dict[str, Any]] = field(default_factory=list)
    web_results: list[dict[str, Any]] = field(default_factory=list)
    video_engagement: dict[str, Any] | None = None
    follow_drafts: list[dict[str, Any]] = field(default_factory=list)
    skipped: dict[str, str] | None = None
    handoff_queued: dict[str, Any] | None = None
    tool_events: list[dict[str, Any]] = field(default_factory=list)
    _pending_visual_observations: list[list[dict[str, Any]]] = field(default_factory=list, repr=False)

    def add_provenance(self, identifier: str) -> None:
        item = str(identifier or "").strip()
        if item and item not in self.provenance:
            self.provenance.append(item)

    def _character_id(self) -> str:
        return str((self.character or {}).get("id") or "")

    def _embodiment(self) -> Any:
        if self.embodiment_service is not None:
            return self.embodiment_service
        if self.browsing is not None:
            runtime = getattr(self.browsing, "runtime", None)
            svc = getattr(runtime, "embodiment", None) if runtime is not None else None
            if svc is not None:
                self.embodiment_service = svc
                return svc
        if (
            self.store is not None
            and getattr(self.store, "db", None) is not None
            and callable(getattr(self.store, "character", None))
        ):
            self.embodiment_service = EmbodimentService(self.settings, self.store)
            return self.embodiment_service
        return None

    def queue_visual_observation(
        self,
        image_uri: str,
        *,
        caption: str = "[照镜子参考图：仅供核对当前外观与穿搭，勿复读设定]",
    ) -> None:
        uri = str(image_uri or "").strip()
        if not uri:
            return
        self._pending_visual_observations.append(
            [
                {"type": "text", "text": caption},
                {"type": "image_url", "image_url": {"url": uri}},
            ]
        )

    def pop_visual_observations(self) -> list[list[dict[str, Any]]]:
        if not self._pending_visual_observations:
            return []
        observations = list(self._pending_visual_observations)
        self._pending_visual_observations.clear()
        return observations

    async def execute(self, name: str, raw_arguments: dict[str, Any] | str) -> dict[str, Any]:
        args = json.loads(raw_arguments) if isinstance(raw_arguments, str) else dict(raw_arguments or {})
        result = await self._dispatch(name, args)
        self.tool_events.append({"name": name, "arguments": args, "ok": bool(result.get("ok", True))})
        return result

    def restore_result(self, name: str, args: dict[str, Any], result: dict[str, Any]) -> None:
        if result.get("ok", True):
            if name == "skip_reply":
                self._skip_reply(args)
            elif name == "recall_history" and self.recall_fn:
                self.recall_fn(args, result)
            elif name == "search_web":
                for item in result.get("results", ()):
                    if item.get("url"):
                        self.add_provenance("web:" + item["url"])
            elif name == "inspect_self_appearance" and result.get("image_attached"):
                svc = self._embodiment()
                character_id = self._character_id()
                form = str((args or {}).get("form") or "active").strip().lower()
                if svc is not None and character_id and form in ("active", "q", "mature"):
                    try:
                        snapshot = svc.build_mirror_snapshot(character_id, form=form, include_image=True)
                    except (ValueError, LookupError):
                        snapshot = {}
                    if uri := snapshot.get("image_data_uri"):
                        self.queue_visual_observation(str(uri))
        self.tool_events.append({"name": name, "arguments": args, "ok": bool(result.get("ok", True))})

    async def _dispatch(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "search_web":
            return await self._search_web(args)
        if name == "inspect_video_frames":
            return await self._inspect_video_frames(args)
        if name == "read_video_segment":
            return self._read_video_segment(args)
        if name == "inspect_self_appearance":
            return self._inspect_self_appearance(args)
        if name == "save_memory":
            return self._save_memory(args)
        if name == "recall_history":
            return self._recall_history(args)
        if name == "like_video":
            return await self._like_video(args)
        if name == "skip_reply":
            return self._skip_reply(args)
        if name == "queue_dm_handoff":
            return self._queue_dm_handoff(args)
        if name == "get_account_status":
            return await self._get_account_status(args)
        if name == "propose_follow":
            return self._propose_follow(args)
        return {"ok": False, "reason": "unknown_tool", "message": f"未知工具：{name}"}

    async def _search_web(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.channel == "direct_message":
            return {"ok": False, "reason": "private_session_search", "results": [],
                    "message": "当前私信上下文没有将查询内容提交给外部搜索服务的授权。"}
        query = " ".join(str(args.get("query") or "").split())
        if not query:
            return {"ok": False, "reason": "empty_query", "results": []}
        if not self.web_search_allowed:
            return {"ok": False, "reason": "web_search_disabled", "message": "当前设置未启用联网搜索。"}
        if self.search_fn is None and self.settings is None:
            return {"ok": False, "reason": "web_search_unavailable", "message": "联网搜索配置不可用。"}
        search = self.search_fn or search_public_web
        try:
            urls = await search(query)
        except (TimeoutError, httpx.HTTPError, OSError, ValueError):
            return {"ok": False, "reason": "web_search_unavailable", "results": [],
                    "message": "本次搜索未取得可用链接。"}

        async def read_page(url):
            try:
                return await fetch_excerpt(url, allow_url=self.web_url_allowed)
            except (TimeoutError, httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, LookupError):
                return None

        # A search hit is a lead. Only pages actually read can support a reply.
        pages = await asyncio.gather(*(read_page(url) for url in dict.fromkeys(urls)))
        normalized = []
        for page in pages:
            if page and page["excerpt"]:
                self.add_provenance("web:" + page["url"])
                normalized.append({"title": page["title"], "url": page["url"], "snippet": page["excerpt"][:400]})
        self.web_results.extend(normalized)
        return {"ok": bool(normalized), "query": query, "results": normalized, "count": len(normalized),
                **({"reason": "no_readable_results", "message": "本次未读到可用网页正文。"} if not normalized else {})}

    async def _inspect_video_frames(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self.material:
            return {"ok": False, "reason": "no_video_material", "message": "当前场景没有可查看的视频材料。"}
        if not self.visual_allowed or self.inspect_frames_fn is None:
            return {"ok": False, "reason": "visual_unavailable", "message": "当前不可取帧，请结合已有字幕或评论处理。"}
        request = {
            "part": args.get("part"),
            "start_seconds": float(args.get("start_seconds") or 0.0),
            "end_seconds": float(args.get("end_seconds") or 0.0),
            "reason": str(args.get("reason") or "").strip(),
        }
        res = await self.inspect_frames_fn(request)
        if not isinstance(res, dict):
            return {"ok": False, "reason": "visual_failed", "message": "取帧返回格式无效。"}
        for seg in res.get("segments") or ():
            if isinstance(seg, dict) and seg.get("id"):
                self.add_provenance(str(seg["id"]))
                self.inspected_frames.append(seg)
        return res

    def _read_video_segment(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self.material:
            return {"ok": False, "reason": "no_video_material", "message": "当前场景没有可读取的视频字幕。"}
        res = slice_video_segments(
            self.material,
            part=args.get("part"),
            start_seconds=args.get("start_seconds"),
            end_seconds=args.get("end_seconds"),
        )
        raw_segments = res.get("segments") or []
        for seg in raw_segments:
            if isinstance(seg, dict) and seg.get("id"):
                self.add_provenance(str(seg["id"]))
                self.read_segments.append(seg)
        return {
            "ok": bool(res.get("ok", True)),
            "bvid": res.get("bvid", ""),
            "part": res.get("part"),
            "start_seconds": res.get("start_seconds"),
            "end_seconds": res.get("end_seconds"),
            "content": res.get("content", ""),
            "segment_count": int(res.get("segment_count") or len(raw_segments)),
            "has_more": bool(res.get("has_more")),
            "next_start_seconds": res.get("next_start_seconds"),
        }

    def _inspect_self_appearance(self, args: dict[str, Any]) -> dict[str, Any]:
        character_id = self._character_id()
        if not character_id:
            return {"ok": False, "reason": "missing_character", "message": "当前角色标识缺失。"}
        form = str(args.get("form") or "active").strip().lower()
        if form not in ("active", "q", "mature"):
            return {"ok": False, "reason": "invalid_form", "message": "形态参数仅支持 active、q 或 mature。"}
        raw_include = args.get("include_image")
        include_image = True if raw_include is None else bool(raw_include)
        svc = self._embodiment()
        if svc is None:
            return {
                "ok": False,
                "reason": "embodiment_unavailable",
                "message": "当前无法访问角色形象服务。",
            }
        try:
            snapshot = svc.build_mirror_snapshot(
                character_id,
                form=form,
                include_image=include_image,
            )
        except (ValueError, LookupError) as error:
            return {"ok": False, "reason": "mirror_unavailable", "message": str(error)}
        out = dict(snapshot)
        image_uri = out.pop("image_data_uri", None)
        if image_uri:
            self.queue_visual_observation(str(image_uri))
        out["ok"] = True
        out["image_attached"] = bool(image_uri)
        if include_image and not image_uri:
            out["image_unavailable_reason"] = "当前造型暂无可用参考图，已仅返回文字外观与穿搭信息。"
        return out

    def _save_memory(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.channel == "direct_message":
            return {"ok": False, "action": "rejected", "reason": "private_session_memory",
                    "message": "私信资料只保留在原会话，不能写入共享记忆。"}
        if self.unified_memory is None:
            return {"ok": False, "action": "rejected", "reason": "memory_store_unavailable"}
        content = str(args.get("content") or "")
        if self.channel in _DRAFTING_MEMORY_CHANNELS:
            if reason := detect_unconfirmed_publication_memory(content):
                return {
                    "ok": False,
                    "action": "rejected",
                    "scope": str(MemoryScope.PUBLIC),
                    "reason": "unconfirmed_publication_memory",
                    "error": reason,
                    "message": reason,
                }
        if self.channel == "dynamic_post" and not self.unified_memory.find_duplicate(
            content, scope="public", character_id=self._character_id(),
        ):
            try:
                return propose_public_memory(
                    self.unified_memory, args, character_id=self._character_id(),
                    memory_id="dynamic-proposal:" + content_hash([self.account_id, self._character_id(), content.strip()]),
                )
            except ValueError as error:
                return {"ok": False, "action": "rejected", "error": str(error)}
        # Hard Python isolation: operations tools may ONLY ever write PUBLIC scope.
        return execute_saved_memory_tool(
            self.unified_memory,
            "save_memory",
            {"content": content, "tags": list(args.get("tags") or ())},
            scope=MemoryScope.PUBLIC,
            character_id=self._character_id(),
            source=self.channel,
            allowed_scopes=(MemoryScope.PUBLIC,),
        )

    def _recall_history(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.recall_fn:
            return self.recall_fn(args, None)
        if self.store is None:
            return {"ok": True, "scope": str(MemoryScope.PUBLIC), "items": [], "count": 0}
        # Hard Python isolation: never read OWNER scope or operator chat turns from operations tools.
        return recall_history(
            self.store,
            query=str(args.get("query") or ""),
            scope=MemoryScope.PUBLIC,
            character_id=self._character_id(),
            account_id=str(self.account_id or ""),
            days=int(args.get("days") or 14),
            limit=int(args.get("limit") or 8),
            private_owner=False,
            resource=args.get("resource") or self.resource,
            root_id=args.get("root_id") or self.root_id,
        )

    def _effective_policy(self) -> dict[str, Any]:
        if self.policy:
            return self.policy
        if self.browsing is not None and hasattr(self.browsing, "policy"):
            return self.browsing.policy()
        return {}

    def _coin_quotas(self) -> BrowsingQuotas | None:
        if self.quotas is not None:
            return self.quotas
        if self.browsing is not None and getattr(self.browsing, "quotas", None) is not None:
            return self.browsing.quotas
        if self.store is not None:
            return BrowsingQuotas(self.store)
        return None

    async def _like_video(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self.video_engagement_enabled:
            return {"ok": False, "reason": "not_video_task", "message": "当前非视频浏览场景，不能对视频执行赞藏投币。"}
        like = bool(args.get("like"))
        favorite = bool(args.get("favorite"))
        coin = bool(args.get("coin", False))
        coin_count = int(args.get("coin_count") or 1)
        if coin_count not in (1, 2):
            return {"ok": False, "reason": "invalid_coin_count", "message": "投币数量只能为 1 或 2。"}
        reason = str(args.get("reason") or "").strip()[:1024]
        cfg = self._effective_policy()

        coin_receipt: dict[str, Any] | None = None
        if coin:
            coin_enabled = (
                self.video_coin_enabled
                if self.video_coin_enabled is not None
                else bool(cfg.get("video_coin_enabled", False))
            )
            if not coin_enabled:
                return {
                    "ok": False,
                    "reason": "video_coin_disabled",
                    "message": "当前未开启视频投币开关（video_coin_enabled），不能投币。",
                }
            coin_limit = (
                self.daily_coin_limit
                if self.daily_coin_limit is not None
                else int(cfg.get("daily_coin_limit", 5))
            )
            tz = str(cfg.get("business_timezone") or "Asia/Taipei")
            quotas = self._coin_quotas()
            if quotas is not None and coin_limit > 0:
                status = quotas.coin_status(self.account_id, coin_limit, tz)
                if status["used"] + coin_count > coin_limit:
                    return {
                        "ok": False,
                        "reason": "daily_coin_limit_reached",
                        "message": f"今日投币额度已达上限（{status['used']}/{coin_limit}），不能继续投币。",
                        "coin_status": status,
                    }

            auto_coin = (
                self.video_coin_auto_publish
                if self.video_coin_auto_publish is not None
                else bool(cfg.get("video_coin_auto_publish", False))
            )
            meta = (self.material or {}).get("metadata") or {}
            bvid = str(meta.get("bvid") or self.resource or "")
            if self.adapter is not None and auto_coin and bvid:
                ops = self.operations
                if ops is None and self.browsing is not None:
                    ops = getattr(self.browsing, "operations", None)
                intent_key = canonical_intent("bilibili", bvid, "coin", self._character_id() or "operator")
                binding = {"account_id": str(self.account_id), "bvid": bvid, "multiply": coin_count}
                token: str | None = None

                def before_send() -> None:
                    nonlocal token
                    if token is not None:
                        raise ValueError("同一投币操作不能重复发送")
                    if ops is not None and hasattr(ops, "reserve"):
                        token = ops.reserve(
                            str(self.account_id),
                            self.character,
                            intent_key,
                            "video_coins",
                            automatic=True,
                            binding=binding,
                        )
                    else:
                        token = intent_key
                    if quotas is not None:
                        quotas.reserve_coin(token, self.account_id, bvid, coin_count, coin_limit, tz)

                try:
                    coin_receipt = await self.adapter.coin_video(
                        bvid,
                        multiply=coin_count,
                        select_like=1 if like else 0,
                        before_send=before_send,
                    )
                except PublishUncertain as error:
                    reconciled = None
                    if hasattr(self.adapter, "video_coin_status"):
                        try:
                            reconciled = await self.adapter.video_coin_status(bvid)
                        except Exception:
                            reconciled = None
                    if reconciled and reconciled.get("coined") and int(reconciled.get("multiply") or 0) >= coin_count:
                        if ops is not None and hasattr(ops, "finish") and token:
                            ops.finish(token, "published", receipt=reconciled)
                        if quotas is not None and token:
                            quotas.settle_coin(token, "published")
                        coin_receipt = reconciled
                    else:
                        if ops is not None and hasattr(ops, "finish") and token:
                            ops.finish(token, "uncertain", error=str(error))
                        if quotas is not None and token:
                            quotas.settle_coin(token, "uncertain")
                        return {
                            "ok": False,
                            "status": "publish_uncertain",
                            "reason": "publish_uncertain",
                            "write_token": token,
                            "message": str(error),
                        }
                except (PlatformRejected, ValueError) as error:
                    if ops is not None and hasattr(ops, "finish") and token:
                        ops.finish(token, "rejected", error=str(error))
                    if quotas is not None and token:
                        quotas.settle_coin(token, "rejected")
                    return {"ok": False, "reason": "coin_rejected", "message": str(error)}
                else:
                    if ops is not None and hasattr(ops, "finish") and token:
                        ops.finish(token, "published", receipt=coin_receipt)
                    if quotas is not None and token:
                        quotas.settle_coin(token, "published")

        self.video_engagement = {
            "should_like": like,
            "should_favorite": favorite,
            "should_coin": coin,
            "coin_count": coin_count if coin else 0,
            "reason": reason,
            **({"coin_receipt": coin_receipt} if coin_receipt is not None else {}),
        }
        return {
            "ok": True,
            "should_like": like,
            "should_favorite": favorite,
            "should_coin": coin,
            "coin_count": coin_count if coin else 0,
            "reason": reason,
            **({"coin_receipt": coin_receipt} if coin_receipt is not None else {}),
        }

    async def _get_account_status(self, args: dict[str, Any]) -> dict[str, Any]:
        svc = self.account_stats
        if svc is None and self.browsing is not None:
            runtime = getattr(self.browsing, "runtime", None)
            svc = getattr(runtime, "account_stats", None) if runtime is not None else None
        if svc is None:
            return {
                "ok": False,
                "available": False,
                "reason": "account_stats_unavailable",
                "message": "当前无法访问账号统计服务。",
            }
        stats = await svc.query(
            account_id=str(self.account_id or "") or None,
            force_refresh=bool(args.get("force_refresh", False)),
        )
        return {"ok": True, **stats}

    def _propose_follow(self, args: dict[str, Any]) -> dict[str, Any]:
        cfg = self._effective_policy()
        enabled = (
            self.follow_draft_enabled
            if self.follow_draft_enabled is not None
            else bool(cfg.get("follow_draft_enabled", False))
        )
        if not enabled:
            return {
                "ok": False,
                "reason": "follow_draft_disabled",
                "message": "当前未开启关注草稿建议开关，无法创建关注草稿。",
            }
        if self.store is None:
            return {"ok": False, "reason": "store_unavailable", "message": "存储不可用，无法创建关注草稿。"}
        try:
            draft = create_follow_draft(
                self.store,
                account_id=str(self.account_id or ""),
                character_id=self._character_id(),
                target_uid=str(args.get("uid") or "").strip(),
                target_name=str(args.get("name") or "").strip(),
                reason=str(args.get("reason") or "").strip(),
                source_ref=str(self.resource or ""),
            )
        except ValueError as error:
            return {"ok": False, "reason": "invalid_follow_draft", "message": str(error)}
        self.follow_drafts.append(draft)
        return {"ok": True, "action": "follow_draft_created", "draft": draft}

    def _skip_reply(self, args: dict[str, Any]) -> dict[str, Any]:
        reason = str(args.get("reason") or "skip").strip() or "skip"
        explanation = str(args.get("explanation") or "").strip()[:1024]
        self.skipped = {"reason": reason, "explanation": explanation}
        return {"ok": True, "action": "skip", "reason": reason}

    def _queue_dm_handoff(self, args: dict[str, Any]) -> dict[str, Any]:
        eligibility = dict(self.handoff_eligibility or {})
        if not eligibility.get("eligible"):
            return {
                "ok": False,
                "reason": eligibility.get("blocked_reason") or "handoff_ineligible",
                "message": eligibility.get("message") or "当前评论没有经过核实的对本账号明确私信邀请，或暂不可转入私信；请直接在公开区回应或跳过。",
            }
        # Always bind original recipient UID and verbatim invitation quote inside Python boundaries.
        self.handoff_queued = {
            "reason": str(args.get("reason") or "confirmed_invitation").strip()[:240],
            "summary": str(args.get("summary") or "").strip()[:500],
            "recipient_uid": str(eligibility.get("recipient_uid") or ""),
            "source_comment_id": str(eligibility.get("source_comment_id") or ""),
            "source_quote": str(eligibility.get("source_quote") or ""),
        }
        return {
            "ok": True,
            "action": "queue_dm_handoff",
            "recipient_uid": self.handoff_queued["recipient_uid"],
            "source_comment_id": self.handoff_queued["source_comment_id"],
        }
