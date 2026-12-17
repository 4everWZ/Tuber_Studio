"""Native multi-turn drafting with source receipts for public dynamics."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from pydantic import Field, ValidationError

from ....core.identity import runtime_identity
from ....core.models import StrictModel, content_hash, tool_function
from ....core.text import (
    detect_reasoning_leak,
    operation_character,
    operation_output_diagnostics,
    validate_operation_text,
)
from ....infra.platforms.bilibili.urls import COMMENT_ID
from ....persona.characters.front_persona import expressive_persona
from ....persona.context.temporal import (
    build_volatile_tail,
    format_relative_elapsed,
    format_volatile_clock,
)
from ....persona.control_specs import always_on_activity_enabled, fictional_life_enabled
from ....persona.memory.activity_state import AlwaysOnActivityService
from ....persona.memory.recall import (
    RecallHistoryArgs,
    RecallQuery,
    canonical_id,
    originals,
    recall_history,
    search_public,
)
from ...kernel.continuations import ContinuationCheckpoint
from ...kernel.feedback import coordinator_for
from ...kernel.generation import generate_with_recovery
from ...kernel.l2_bridge import (
    ContextNode,
    append_branch_turn,
    build_base_node,
    create_context_tree,
    render_openai_messages,
)
from ...kernel.session import run_tool_session, should_use_native_turns
from ...kernel.tools import OperationToolSession, sanitize_spoken_text
from ..mentions import MENTION_INSTRUCTION, bind_mentions, detect_plain_mentions
from .materials import dynamic_model_material, recalled_source_ids, source_links

_BV_RE = re.compile(r"\b(BV[0-9A-Za-z]{10})\b")

DYNAMIC_TOOL_NAMES = ("search_web", "recall_history", "save_memory", "skip_reply")


class DynamicSourceEvidence(StrictModel):
    source_id: str = Field(min_length=1, max_length=280, description="已读取素材的 ID")
    source_excerpt: str = Field(min_length=1, max_length=300, description="用于这次分享的原素材逐字段落")
    caption_excerpt: str = Field(min_length=1, max_length=300, description="动态正文中对应的逐字段落，可转述素材")


class DynamicDraftSubmission(StrictModel):
    content: str = Field(min_length=1, description="准备分享的完整动态正文")
    sources: list[DynamicSourceEvidence] = Field(max_length=12, description="真正用到的素材和对应片段，未使用素材时填空列表")


DYNAMIC_DRAFT_TOOL = tool_function(
    "submit_dynamic_draft",
    "一次提交最终动态正文及实际用到的材料。逐字摘录原素材和正文中的对应片段，两个片段可因转述而不同。"
    "不列未用候选。独立随想未取材时 sources 填 []。与取材或等待工具分开调用。",
    DynamicDraftSubmission,
)


def dynamic_decision_messages(character, recent_posts, public_sources, *, current_time):
    """Build the structured compatibility prompt used by older operation providers."""
    payload = {
        "character": expressive_persona(operation_character(character)),
        "current_time": current_time,
        "recent_public_posts": [{"published_at": post.get("published_at")} for post in recent_posts],
        "public_sources": public_sources,
    }
    return [
        {
            "role": "system",
            "content": (
                "用自己的口吻和关注你的人分享。今天想聊什么、想聊多长，由你决定。"
                "public_incident是公开经历和原评论。published_reply 的 text 是带回执的回复，"
                "original_comment 是来评，original_author 对应来评作者，reply_account_uid 对应回复账号。"
                "public_comment 是读到的评论，watched_video 是读到的视频内容。"
                "public_memory是角色故事摘录，runtime_event是运行记录，operator_note是号主确认的经历。"
                "有虚构标记的角色故事沿设定表达。"
                "随想、创作、兴趣、日常观察、角色小故事或公开互动都可以独立成稿，篇幅随话题。"
                "动态适合轻量单点分享、心情随想或视频预告；遇到多幕前后对比、系统架构图解或界面实操演示等高信息密度专题，动态里只做简短预热，完整展开留给视频成片。"
                "看过的视频、读到的公开评论和自己的心情都能单独分享，也可以自然地一起聊。"
                "几条素材在讲同一件事时可以合成一条。points 记录这次聊到的各个要点和对应的 source_ids。"
                "相关记录的来源和状态用于判断是否有后续。有新发现或进展可以接着分享。"
                "双轨发布：涉及具体视频、评论或事件时，将用到素材写入 source_ids 并附 link_source_ids（未填时系统自动补充最多 2 条可用链接）；"
                "纯个人随想、独立锐评或日常感悟无关特定视频时，source_ids 可留空 []。"
                + MENTION_INSTRUCTION +
                "分享时选post，content写动态正文。暂缓时选wait，content留空。"
                "reason说明决定，next_evaluation_seconds是下次评估间隔。"
            ),
        },
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False, sort_keys=True)},
    ]


def should_use_native_dynamic_turns(service: Any) -> bool:
    """Use native multi-turn dynamic drafting unless a test mocks legacy JSON hooks."""
    llm = getattr(service.runtime, "operation_llm", None)
    if llm is not None and getattr(llm, "output", None) is not None and type(llm).__name__ == "DynamicModel":
        return False
    return should_use_native_turns(service.runtime, llm_override_attrs=("generate_json",))


def _source_bvid(src: dict[str, Any]) -> str:
    """Extract BV id from structured source metadata or linked URLs."""
    for candidate in (
        src.get("bvid"),
        (src.get("video") or {}).get("bvid"),
        (src.get("reference") or {}).get("resource"),
        str(src.get("id") or "").removeprefix("video:"),
    ):
        value = str(candidate or "").strip()
        if re.fullmatch(r"BV[0-9A-Za-z]{10}", value):
            return value
    for candidate in (*source_links(src), src.get("source_url") or ""):
        if match := _BV_RE.search(str(candidate or "")):
            return match.group(1)
    return ""


def _source_author(src: dict[str, Any]) -> tuple[str, str]:
    """Return `(uid, name)` for the primary external/source author on a material item."""
    orig = src.get("original_comment") or {}
    original_author = src.get("original_author") or {}
    ref = src.get("reference") or {}
    participants = src.get("participants") or ()
    first_participant = next((item for item in participants if isinstance(item, dict)), {})
    for uid, name in (
        (original_author.get("uid"), original_author.get("name")),
        (orig.get("author_uid") or orig.get("platform_user_id"), orig.get("author_name") or orig.get("author")),
        (ref.get("author_uid"), ref.get("author_name")),
        (first_participant.get("uid"), first_participant.get("name")),
    ):
        if uid or name:
            return str(uid or "").strip(), str(name or "").strip()
    return "", ""


def _format_dynamic_sources(
    public_sources: list[dict[str, Any]], *, self_uid: str = "", tz_name: str = "Asia/Taipei"
) -> str:
    if not public_sources:
        return "最近没有强制要提的公开互动记录；如果你想分享个人随想、日常观察或角色灵感，也可以直接发表一条独立动态。"
    lines: list[str] = []
    for src in public_sources:
        stype = src.get("type") or src.get("kind") or "material"
        fictional_label = "虚构设定/故事" if src.get("fictional") else "真实公开经历"
        resource = (src.get("reference") or {}).get("resource") or _source_bvid(src)
        age = format_relative_elapsed(
            src.get("observed_at") if src.get("observed_at") is not None else (src.get("reference") or {}).get("created_at"),
            tz_name=tz_name,
        )
        age_suffix = f" · {age}" if age else ""
        if stype == "published_reply":
            orig = src.get("original_comment") or {}
            uid, author = _source_author(src)
            actor = f"@{author}" if author else "来评作者"
            if uid:
                actor += f"（UID {uid}）"
            quote = orig.get("text") or src.get("comment") or ""
            received = f"，原话 {json.dumps(quote, ensure_ascii=False)}" if quote else ""
            reply = src.get("reply") or src.get("text") or ""
            receipt = src.get("receipt_id")
            reply_account = str(src.get("reply_account_uid") or "")
            attributed = self_uid and self_uid == reply_account and COMMENT_ID.fullmatch(str(receipt))
            publisher = "你已发布的回复" if attributed else "记录中的已发布回复"
            lines.append(f"- [评论区互动 {resource}{age_suffix}] {actor}的评论 {orig.get('id') or '编号未保存'}{received}；"
                         f"{publisher} {receipt or ''}：{json.dumps(reply, ensure_ascii=False)}")
        elif stype == "public_comment":
            uid, author = _source_author(src)
            text = str(src.get("text") or src.get("quote") or "").strip()
            actor = f"@{author}" if author else "资料缺失"
            if uid:
                actor += f"（UID {uid}）"
            relation = "旁观到的他人评论" if uid else "读到的公开评论"
            if self_uid and uid and str(uid) == str(self_uid):
                relation = "同账号的公开评论，角色归属未确认"
            lines.append(f"- [{relation} {resource}{age_suffix}] 作者 {actor}，评论 "
                         f"{(src.get('reference') or {}).get('comment_id') or '编号未保存'}："
                         f"{json.dumps(text, ensure_ascii=False)}")
        elif stype == "public_incident":
            material_kind = src.get("original_material_kind")
            if material_kind:
                uid, name = _source_author(src)
                label = "收录的第三方评论" if material_kind == "comment" else "收录的视频字幕"
                author = f"作者 @{name}" if name else "作者资料未保存"
                if uid:
                    author += f"（UID {uid}）"
                text = str(src.get("text") or "").strip()
                lines.append(f"- [{label} {resource}{age_suffix}] {author}，摘录：{json.dumps(text, ensure_ascii=False)}")
                continue
            headline = src.get("headline") or ""
            anecdote = src.get("anecdote") or src.get("text") or ""
            quotes = [
                str(p.get("quote") or p.get("text") or "").strip()
                for p in (src.get("public_sources") or ())
                if isinstance(p, dict) and (p.get("quote") or p.get("text"))
            ]
            quote_part = f"；原评论：「{' / '.join(quotes)}」" if quotes else ""
            lines.append(f"- [公开经历记录 · {headline}{age_suffix}] 摘要：{anecdote}{quote_part}")
        elif stype in {"watched_video", "video_watch"}:
            video = src.get("video") or {}
            participant_uid, participant_name = _source_author(src)
            title = str(video.get("title") or src.get("title") or "").strip()
            owner = str(video.get("owner") or src.get("owner") or participant_name or "").strip()
            owner_uid = video.get("owner_uid") or participant_uid
            summary = str(src.get("text") or src.get("summary") or "").strip()
            video_header, separator, excerpts = summary.partition(" · 已读片段\n")
            title = title or (video_header if separator else "")
            owner_label = f"UP主 {owner}" if owner else "UP 主资料未保存"
            if owner_uid:
                owner_label += f"（UID {owner_uid}）"
            title_label = f"《{title}》 " if title else ""
            lines.append(f"- [观看素材 {resource}{age_suffix}] {title_label}{owner_label}，视频片段："
                         f"{json.dumps(excerpts if separator else summary, ensure_ascii=False)}")
        elif stype == "closeout_event":
            _, author = _source_author(src)
            text = str(src.get("text") or "")
            note = f"（来自 {author}）" if author else ""
            lines.append(f"- {text}{note}{age_suffix}")
        elif stype == "fictional_life_event":
            lines.append(f"- [角色故事 · 虚构{age_suffix}] {src['text']}")
        else:
            text = src.get("text") or src.get("quote") or src.get("summary") or ""
            if text:
                lines.append(f"- [{stype} · {fictional_label}{age_suffix}] {text}")
    return "\n".join(lines)


_QUOTED_SNIPPET_RE = re.compile(r'「([^「」]+)」|“([^“”]+)”|"([^"\n]+)"')
_GENERIC_AUTHOR_NAMES = frozenset({"路人", "作者", "用户", "观众", "网友", "匿名", "UP", "UP主", "资料缺失", "作者资料未保存", "未知"})
_AUTHOR_REF_CUES = ("评论", "刚才", "视频", "那条", "说", "留言", "回复", "吐槽", "提到")


def _nontrivial_chars(text: str) -> str:
    return "".join(ch for ch in text if ch.isalnum())


def _has_distinctive_author_ref(content: str, author: str) -> bool:
    name = str(author or "").strip()
    if not name or name in _GENERIC_AUTHOR_NAMES:
        return False
    if name.isascii():
        if len(name) < 3 or not re.search(rf"(?<![0-9A-Za-z_]){re.escape(name)}(?![0-9A-Za-z_])", content):
            return False
    elif len(name) < 2 or name not in content:
        return False
    return any(cue in content for cue in _AUTHOR_REF_CUES)


def _has_fragment_match(content: str, snippet: str) -> bool:
    """Match only verbatim quoted snippets (>= 8 chars) or exact distinctive phrases (>= 10 chars)."""
    text = str(snippet or "").strip()
    if not text:
        return False
    for match in _QUOTED_SNIPPET_RE.finditer(content):
        quoted = next((group for group in match.groups() if group is not None), "").strip()
        nontrivial = _nontrivial_chars(quoted)
        if len(nontrivial) >= 8 and len(set(nontrivial)) >= 4 and quoted in text:
            return True
    full_nontrivial = _nontrivial_chars(text)
    if len(full_nontrivial) < 10 or len(set(full_nontrivial)) < 5:
        return False
    if text in content:
        return True
    for start, ch in enumerate(text):
        if not ch.isalnum():
            continue
        chars: list[str] = []
        for end in range(start, len(text)):
            cur = text[end]
            if cur in "。！？!?\n":
                break
            if cur.isalnum():
                chars.append(cur)
                if len(chars) == 10:
                    if len(set(chars)) >= 5 and text[start : end + 1] in content:
                        return True
                    break
    return False


def _is_public_interaction(source: dict[str, Any]) -> bool:
    kind = source.get("type") or source.get("kind")
    if kind in {"public_comment", "published_reply"}:
        return True
    if kind == "public_incident":
        return source.get("original_material_kind") == "comment" or any(
            isinstance(ref, dict) and ref.get("comment_id") for ref in source.get("public_sources", ())
        )
    return kind == "closeout_event" and source.get("event_kind") in {"public_reply", "public_comment"}


def _source_evidence_text(source: dict[str, Any]) -> list[str]:
    return [
        piece for piece in (
            source.get("text"), source.get("reply"), source.get("quote"), source.get("title"),
            source.get("headline"), source.get("anecdote"),
            (source.get("video") or {}).get("title"),
            (source.get("original_comment") or {}).get("text"),
            *(ref.get("quote") for ref in source.get("public_sources", ()) if isinstance(ref, dict)),
        ) if isinstance(piece, str) and piece
    ]


def _verify_draft_sources(arguments: dict, text: str, candidates: dict[str, dict]) -> list[DynamicSourceEvidence]:
    submitted = DynamicDraftSubmission.model_validate(arguments)
    for claim in submitted.sources:
        source = candidates.get(claim.source_id)
        if (
            source is None
            or not _nontrivial_chars(claim.source_excerpt)
            or not _nontrivial_chars(claim.caption_excerpt)
            or claim.caption_excerpt not in text
            or not any(claim.source_excerpt in original for original in _source_evidence_text(source))
        ):
            raise ValueError("动态原稿的来源片段未能核对")
    return submitted.sources


def _match_grounded_sources(content: str, public_sources: list[dict[str, Any]], *, topic: str = "") -> tuple[list[str], list[str], str]:
    """Bind real source_ids & link_source_ids deterministically; standalone thoughts stay []."""
    matched_ids: list[str] = []
    link_ids: list[str] = []
    attached_links: set[str] = set()
    illustration = "none"
    lowered = content.casefold()

    for src in public_sources:
        sid = str(src.get("id") or "")
        if not sid:
            continue
        if topic and sid.startswith("operator-topic:"):
            matched_ids.append(sid)
            continue
        stype = src.get("type") or src.get("kind") or ""
        bvid = _source_bvid(src)
        discussion = (stype in {"published_reply", "public_incident", "public_comment"}
                      and src.get("original_material_kind") != "subtitle") or (
            stype == "closeout_event" and src.get("event_kind") in {"public_reply", "public_comment"}
        )
        links = source_links(src)
        title = str(src.get("title") or (src.get("video") or {}).get("title") or "").strip()
        if not title and stype in {"watched_video", "video_watch"} and " · " in str(src.get("text") or ""):
            title = str(src.get("text") or "").splitlines()[0].split(" · ", 1)[0].strip()
        orig = src.get("original_comment") or {}
        _, author = _source_author(src)
        quote = str(orig.get("text") or src.get("text") or "").strip()
        incident_texts = [
            src.get("headline") or "",
            src.get("anecdote") or "",
            *(str(p.get("quote") or "") for p in (src.get("public_sources") or ()) if isinstance(p, dict)),
        ]
        explicit_hit = (
            (not discussion and bvid and bvid.casefold() in lowered)
            or any(re.search(re.escape(link) + r"(?![0-9A-Za-z_/#])", content) for link in links)
            or (author and f"@{author}" in content)
                or (not discussion and len(title) >= (2 if stype == "closeout_event" else 6)
                    and (f"《{title}》" in content or len(title) >= 6 and title.casefold() in lowered))
            or _has_distinctive_author_ref(content, author)
            or _has_fragment_match(content, quote)
            or _has_fragment_match(content, src.get("reply") or "")
            or any(_has_fragment_match(content, piece) for piece in incident_texts)
        )
        if explicit_hit:
            matched_ids.append(sid)
            if discussion:
                illustration = "comment_card"
            if set(links) - attached_links and len(link_ids) < 2:
                link_ids.append(sid)
                attached_links.update(links)

    return matched_ids, link_ids[:2], illustration


def _detect_dynamic_mentions(content: str, public_sources: list[dict[str, Any]], source_ids: list[str]) -> list[dict[str, Any]]:
    wanted = set(source_ids)
    names: dict[str, set[str]] = {}

    def add_candidate(raw_uid: Any, raw_name: Any) -> None:
        uid = str(raw_uid or "").strip()
        name = str(raw_name or "").strip()
        if uid and name:
            names.setdefault(name, set()).add(uid)

    for src in public_sources:
        if wanted and src.get("id") not in wanted:
            continue
        add_candidate(*_source_author(src))
        ref = src.get("reference") or {}
        add_candidate(ref.get("author_uid"), ref.get("author_name"))
        for person in src.get("participants") or ():
            if isinstance(person, dict):
                add_candidate(person.get("uid"), person.get("name"))
        video = src.get("video") or {}
        add_candidate(video.get("owner_uid"), video.get("owner"))
    candidates = [{"name": name, "uid": next(iter(uids)) if len(uids) == 1 else None} for name, uids in names.items()]
    return detect_plain_mentions(content, candidates)


def check_story_generation(store, sources):
    if any(
        source.get("type") == "fictional_life_event" or str(source.get("id", "")).startswith("fictional_life:")
        for source in sources
    ) and not fictional_life_enabled(store):
        raise ContinuationCheckpoint("角色虚构日常已关闭，依赖故事的生成可在重新开启后继续")


async def evaluate_native_dynamic(
    service: Any,
    *,
    char: dict[str, Any],
    evaluation_account: str,
    recent_posts: list[dict[str, Any]],
    related_posts: list[dict[str, Any]],
    public_sources: list[dict[str, Any]],
    unified_public: list[dict[str, Any]],
    current_time: str,
    topic: str = "",
    manual: bool = False,
    default_interval: int = 1800,
    guard=None,
    tool_guard=None,
    evaluation_id: str | None = None,
    task_context: dict | None = None,
    resume_binding: dict | None = None,
    history_allowed: bool = True,
    editorial_intent: str = "",
    source_binding: bool = True,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Run native multi-turn dynamic post drafting supporting grounded & standalone posts."""
    runtime = service.runtime
    snapshot = runtime_identity(runtime, char, evaluation_account or None)
    browsing = getattr(runtime, "browsing", None)
    tz_name = str(
        (browsing.policy().get("business_timezone") if browsing and callable(getattr(browsing, "policy", None)) else None)
        or "Asia/Taipei"
    )
    activity_summary = ""
    if not resume_binding and always_on_activity_enabled(service.store):
        activity_svc = getattr(runtime, "activity_state", None) or AlwaysOnActivityService(service.store)
        activity_summary = activity_svc.prompt_summary(
            char["id"],
            scope="public",
            account_id=str(evaluation_account or ""),
            tz_name=tz_name,
        )
    now = datetime.fromisoformat(current_time)
    local_clock = format_volatile_clock(tz_name=tz_name, now=now)
    base = ContextNode(
        node_id=f"base:dynamic_post:{uuid4().hex[:12]}",
        channel="dynamic_post",
        messages=tuple(resume_binding["packet"]),
    ) if resume_binding else build_base_node(
        char,
        channel="dynamic_post",
        self_actor=snapshot,
        operating_account=snapshot,
        memory_scope="public",
        activity_state=activity_summary,
    )
    tree = create_context_tree(base)
    del unified_public  # Dynamic generation uses the canonical, source-bound public material pool.
    parts = []
    if recent_posts:
        recent_lines: list[str] = []
        for idx, post in enumerate(recent_posts[:5]):
            age = format_relative_elapsed(post.get("published_at"), tz_name=tz_name, now=now) or "近期"
            summary = str(post.get("summary") or "").strip()
            sids = [str(item) for item in (post.get("source_ids") or ()) if str(item)]
            src_note = f" [来源: {', '.join(sids)}]" if sids else ""
            if summary:
                recent_lines.append(f"- {age}：{summary}{src_note}")
            elif idx == 0:
                recent_lines.append(f"- 上一条动态发布于{age}。")
        if recent_lines:
            parts.append("近期已发布动态（请勿重复同一素材或相似主题）：\n" + "\n".join(recent_lines))
    if related_posts:
        history = [
            {"状态": "已分享" if post["status"] == "shared" else "有待发稿",
             "距今": format_relative_elapsed(post.get("occurred_at"), tz_name=tz_name, now=now),
             "来源ID": post.get("source_ids", []),
             "来源链接": post.get("resources", [])}
            for post in related_posts
        ]
        parts.append("这些来源已有分享记录。看到新的变化再接着聊。\n" + json.dumps(history, ensure_ascii=False))
    if topic:
        parts.append(f"本次指定分享主题：{topic}")
    if editorial_intent:
        parts.append(editorial_intent)
    source_format = {"self_uid": str(evaluation_account or ""), "tz_name": tz_name}
    source_text = (
        "\n".join(f"[素材 ID {item['id']}] " + _format_dynamic_sources([item], **source_format) for item in public_sources)
        if source_binding and public_sources else _format_dynamic_sources(public_sources, **source_format)
    )
    parts.append("可用公开经历与互动参考：\n" + source_text)
    parts.append(
        "挑一件此刻想和关注你的人聊的事，直接写出 B 站动态正文。"
        "用自己的视角讲出触发感想的那一个细节和你的反应。"
        "也可以单独聊兴趣、日常发现、角色小故事或一个随想。"
        "提到别人的话时说明是谁在什么地方说的，链接由工坊关联。"
        "当下没有想说的事或暂时没有进展时，可以用 skip_reply 留到下次。"
    )
    if source_binding:
        parts.append(
            "采用公开互动作为正文素材时，在 submit_dynamic_draft 同时提交正文与实际用到的素材 ID，"
            "附上原素材和正文中的对应片段。没有使用任何候选时，sources 可填空列表。"
        )
    branch = tree.add_node(
        ContextNode(
            node_id=f"branch:dynamic_post:{uuid4().hex[:12]}",
            kind="branch",
            parent_id=base.node_id,
            scope="dynamic_post",
            channel="dynamic_post",
            title="公开动态分支",
        )
    )
    if not resume_binding:
        branch = append_branch_turn(tree, branch.node_id, {"role": "user", "content": "\n\n".join(parts)})
        if tail := build_volatile_tail(local_clock=local_clock, include_rule_anchor=False):
            branch = append_branch_turn(tree, branch.node_id, {"role": "user", "content": tail})

    recalled: dict[str, dict] = {}
    recalled_materials: dict[str, dict] = {}

    def story_guard():
        check_story_generation(service.store, public_sources)
        check_story_generation(service.store, recalled.values())
        if recalled and not service._valid_sources(
            {"character_id": char["id"], "character_version": char["version"], "sources": list(recalled.values())}
        ):
            raise ValueError("回查过的公开来源已变化")

    def checked_guard():
        story_guard()
        if guard:
            guard()

    def checked_tool_guard():
        story_guard()
        if tool_guard or guard:
            (tool_guard or guard)()

    def recall(args, previous):
        checked_tool_guard()
        try:
            request = RecallHistoryArgs.model_validate(args)
            query = RecallQuery(
                topic=request.query, resource=request.resource, root_id=request.root_id,
                start_day=(now - timedelta(days=request.days)).date(),
            )
        except ValidationError:
            return {"ok": False, "reason": "invalid_recall_query", "items": []}
        if previous is None:
            direct = search_public(service, query, timezone=tz_name)["items"]
            history = recall_history(
                service.store, query=request.query, scope="public", character_id=char["id"],
                account_id=str(evaluation_account or ""), days=request.days, limit=request.limit,
                resource=request.resource, root_id=request.root_id, include_chat=False, private_owner=False,
            )
            ids = [identifier for hit in history["items"] for identifier in recalled_source_ids(hit)]
            found = {}
            for source in service._sources(bound_ids=ids) if ids else ():
                found[source["id"]] = source
                found.setdefault(canonical_id(source), source)
            sources = list({
                canonical_id(source): source
                for source in [*direct, *(found[key] for key in ids if key in found)]
            }.values())[:request.limit]
        else:
            check_story_generation(service.store, previous["items"])
            ids = [item["id"] for item in previous["items"]]
            current = {item["id"]: item for item in service._sources(bound_ids=ids)}
            if any(item not in current for item in ids):
                raise ValueError("回查过的公开来源已失效")
            sources = [current[item] for item in ids]
        check_story_generation(service.store, sources)
        quotes = originals(sources)
        items = [dynamic_model_material(source, comment_texts=quotes) for source in sources]
        if previous is not None and items != previous["items"]:
            raise ValueError("回查过的公开来源已变化")
        recalled.update({source["id"]: source for source in sources})
        recalled_materials.update({item["id"]: item for item in items})
        return {"ok": True, "scope": "public", "items": items, "count": len(items)}

    tool_session = OperationToolSession(
        channel="dynamic_post",
        character=char,
        account_id=str(evaluation_account or ""),
        store=service.store,
        unified_memory=getattr(runtime, "unified_memory", None),
        settings=service.settings,
        self_uid=str(evaluation_account or "") or None,
        web_search_allowed=True,
        recall_fn=recall if history_allowed else None,
    )

    maximum = service.settings.data["omni"].get("operations_max_tokens", 8192)
    rendered = render_openai_messages(tree, branch.node_id)
    binding = resume_binding or {
        "task": "generation.dynamics",
        "character": {"id": char["id"], "version": char["version"]},
        "source_sha256": content_hash(public_sources),
        "self_identity": snapshot,
        "topic": topic,
        "manual": manual,
        "packet": rendered,
        "context": task_context or {},
        "evaluation_id": evaluation_id or uuid4().hex,
    }
    identity = binding["evaluation_id"]
    coordinator = coordinator_for(runtime, runtime.store, runtime.operations)

    async def invoke(_packet, *, web_fetch=None):
        row = coordinator.find("generation.dynamics", identity)
        res = await run_tool_session(
            runtime,
            tree,
            branch.node_id,
            tool_session,
            tool_names=DYNAMIC_TOOL_NAMES if history_allowed else ("search_web", "skip_reply"),
            spoken_kind="dynamic",
            max_output_tokens=maximum,
            checkpoint=coordinator.native_checkpoint(row["id"]),
            save_checkpoint=lambda value: coordinator.save_native_checkpoint(row["id"], value),
            guard=checked_tool_guard,
            terminal_tool=DYNAMIC_DRAFT_TOOL if source_binding else None,
            require_tool=lambda: any(
                _is_public_interaction(source) for source in (*public_sources, *recalled_materials.values())
            ) if source_binding else None,
        )
        return {
            "action": res.action,
            "text": res.text,
            "skip_reason": res.skip_reason,
            "skip_explanation": res.skip_explanation,
            "tool_calls": res.tool_calls,
            "terminal_arguments": res.terminal_arguments,
            "terminal_issue": res.terminal_issue,
            "read_sources": list(recalled.values()),
            "read_materials": list(recalled_materials.values()),
        }

    def validate(payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("action") in {"post", "wait"} and "content" in payload and "source_ids" in payload:
            return payload
        if payload.get("action") == "skip":
            return {
                "action": "wait",
                "reason": payload.get("skip_explanation") or payload.get("skip_reason") or "当下暂不发动态",
                "content": "",
                "source_ids": [],
                "points": [],
                "link_source_ids": [],
                "mentions": [],
                "illustration": "none",
                "next_evaluation_seconds": default_interval,
                "search_queries": [],
            }
        text = validate_operation_text(sanitize_spoken_text(payload.get("text") or ""), label="动态正文")
        candidates = {item["id"]: item for item in public_sources}
        candidates.update({item["id"]: item for item in payload.get("read_materials", ())})
        review = payload.get("terminal_issue") or ""
        evidence = []
        if (arguments := payload.get("terminal_arguments")) is not None:
            if not review:
                try:
                    evidence = _verify_draft_sources(arguments, text, candidates)
                except ValueError:
                    review = "动态素材的原文或正文片段未能核对，保留原文待审"
            source_ids = list(dict.fromkeys(item.source_id for item in evidence))
            if topic:
                source_ids.extend(key for key in candidates if key.startswith("operator-topic:") and key not in source_ids)
            link_ids = []
            links = set()
            for key in source_ids:
                if (new_links := set(source_links(candidates[key]))) - links and len(link_ids) < 2:
                    link_ids.append(key)
                    links.update(new_links)
            illustration = "comment_card" if any(_is_public_interaction(candidates[key]) for key in source_ids) else "none"
            mention_sources = [candidates[key] for key in source_ids]
        else:
            source_ids, link_ids, illustration = _match_grounded_sources(text, list(candidates.values()), topic=topic)
            if source_binding and any(_is_public_interaction(source) for source in candidates.values()):
                review = "动态原稿没有结构化素材回执，保留原文待审"
            mention_sources = list(candidates.values())
        mentions = _detect_dynamic_mentions(text, mention_sources, source_ids)
        return {
            "action": "post",
            "reason": "分享近期经历与互动" if source_ids else "分享当下随想与观察",
            "content": text,
            "source_ids": source_ids,
            "points": [{"text": item.caption_excerpt, "source_ids": [item.source_id]} for item in evidence],
            "link_source_ids": link_ids,
            "mentions": mentions,
            "illustration": illustration,
            "next_evaluation_seconds": default_interval,
            "search_queries": [],
            "read_sources": payload.get("read_sources", []),
            "source_review": review,
        }

    def diagnose(decision: dict[str, Any]) -> str | None:
        content = str(decision.get("content") or "")
        if decision.get("action") == "post" and content:
            if leak := detect_reasoning_leak(content):
                return leak
            if review := decision.get("source_review"):
                return review
            if operation_output_diagnostics(content)["needs_review"]:
                return "正文包含大量重复内容，保留原文待审"
        return None

    return await generate_with_recovery(
        runtime,
        channel="generation.dynamics",
        identity=identity,
        binding=binding,
        character=char,
        messages=rendered,
        generate=invoke,
        validate=validate,
        diagnose=diagnose,
        max_tokens=maximum,
        guard=checked_guard,
        context_data={"public_sources": public_sources},
        reuse_completed=True,
        allow_web_fetch=False,
    )


async def revise_native_dynamic_caption(
    service: Any,
    row: dict[str, Any],
    original: dict[str, Any],
    instruction: str,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    """Revise an already-published dynamic caption via direct plain text (no JSON speech wrapper)."""
    runtime = service.runtime
    char = service._character()
    snapshot = runtime_identity(runtime, char, row.get("account_id"))
    base = build_base_node(
        char,
        channel="dynamic_post",
        self_actor=snapshot,
        operating_account=snapshot,
        memory_scope="public",
    )
    tree = create_context_tree(base)
    sources = row.get("sources") or []
    check_story_generation(service.store, sources)
    source_block = _format_dynamic_sources(sources, self_uid=str(row.get("account_id") or "")) if sources else ""
    if not source_block:
        card = row.get("source_comment_card") or row.get("comment_card") or {}
        card_quotes = [
            f"- @{item.get('author') or '路人'}：{item.get('quote')}"
            for item in (card.get("comments") or ())
            if isinstance(item, dict) and item.get("quote")
        ]
        if card_quotes:
            source_block = "\n".join(card_quotes)
    prompt = (
        f"需要修改已发布的动态正文。\n"
        f"原正文：{original.get('text') or ''}\n"
        + (f"原动态关联的公开来源（注意区分本人与第三方发言）：\n{source_block}\n" if source_block else "")
        + f"修改要求：{instruction}\n\n"
        "请直接输出修改后的完整动态正文（自然中文，不用 JSON 包裹）。原本有用的 @ 昵称请保留，讲清起因与来龙去脉。"
    )
    branch = tree.add_node(
        ContextNode(
            node_id=f"branch:dynamic_revise:{uuid4().hex[:12]}",
            kind="branch",
            parent_id=base.node_id,
            scope="dynamic_post",
            channel="dynamic_post",
            title="修改动态分支",
        )
    )
    branch = append_branch_turn(tree, branch.node_id, {"role": "user", "content": prompt})
    tool_session = OperationToolSession(
        channel="dynamic_post",
        character=char,
        account_id=str(row.get("account_id") or ""),
        store=service.store,
        unified_memory=getattr(runtime, "unified_memory", None),
        settings=service.settings,
    )
    res = await run_tool_session(
        runtime,
        tree,
        branch.node_id,
        tool_session,
        tool_names=("search_web", "save_memory", "recall_history"),
        spoken_kind="dynamic",
        max_output_tokens=1024,
        guard=lambda: check_story_generation(service.store, sources),
    )
    check_story_generation(service.store, sources)
    caption = validate_operation_text(sanitize_spoken_text(res.text), label="动态正文")
    participants = original.get("mentions") or []
    mentioned = detect_plain_mentions(caption, participants)
    mentions, pending = await bind_mentions(service.account.adapter, caption, mentioned, participants)
    return caption, mentions, pending
