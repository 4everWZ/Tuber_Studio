"""Direct operator instructions for the editable resources offered by enabled plugins."""

from __future__ import annotations

import re
from dataclasses import dataclass

from fastapi import HTTPException
from pydantic import ValidationError

from ...core.plugins import PluginHealth, PluginMeta
from ...core.resource_plugins import ResourceCapability, ResourceDesign, ResourceProposal, ResourceUndo
from ...core.skill_plugins import OwnerTurn
from ...core.time import format_local_datetime
from ...operations.facade import business_timezone


@dataclass(frozen=True)
class Request:
    capability: ResourceCapability
    action: str
    fields: tuple[str, ...] = ()
    text: str = ""
    minutes: int | None = None
    suggestion: bool = False


_COURTESY = re.compile(r"^(?:请你?|麻烦你?)?\s*(?:帮我|替我|给我)?\s*")
_SUGGEST = (
    r"(?:只|仅|先)(?:是|要|想)?(?:给|给我|提|提供|出|做|作|供|看)?(?:个|一个|一份)?"
    r"(?:设计|修改|调整)?(?:方案|建议|预览|草稿|讨论|聊聊|说说)"
)
_KEEP_OTHERS = re.compile(
    r"[，,]\s*(?:其[他它余])(?:字段|内容|部分)?都?(?:保持不变|不变|(?:不要|别|不)(?:改动|动|改))$"
)
_READ_ONLY = re.compile(
    _SUGGEST + r"|(?:不要|别|不用|不必|不许|不能|禁止|无需|不)(?:真|真的|实际|直接|马上)?"
    r"(?:动|改|更改|修改|执行|操作|保存|写入|应用|提交|生效|落库)|如果|假如|假设|是否|能否|[?？]|吗$"
)
_DURATION = r"(\d{1,5})\s*(分钟|小时|天)"
_TIME_PREFIX = re.compile(rf"^(?:临时|暂时)\s*{_DURATION}[，,\s]*")
_TIME_SUFFIX = re.compile(rf"(?:[，,\s]+|(?:持续|仅限|有效期|生效|临时|暂时)\s*){_DURATION}$")
_TEMPORARY = re.compile(r"临时|暂时|今晚|今天|明天|本次|这次用|仅用|小时|分钟|半天|一周|到期")
_EDIT = r"(?:重新)?(?:设计|编写|改写|重写|编辑|修改|调整|更新|优化|改)"
_ASSIGN = r"(?:修改|调整|更新|改|设|换|写)(?:成|为|得)|[=＝]"
_QUOTE = re.compile(r'「([^」]+)」|“([^”]+)”|"([^"]+)"|『([^』]+)』')


def _paths(capability, names):
    """Resolve only the instruction's field list. Content after it cannot expand the grant."""
    paths = []
    for name in re.split(r"[、,，]|以及|和|与", names):
        keys = {
            field.path for field in capability.fields
            if name.strip().casefold() in {alias.casefold() for alias in (field.path, field.label, *field.aliases)}
        }
        if len(keys) != 1 or (path := keys.pop()) in paths:
            return ()
        paths.append(path)
    return tuple(paths)


def _edit(capability, prefix, suffix, text, time_prefix):
    keep_others = _KEEP_OTHERS.search(suffix)
    if keep_others:
        text = _KEEP_OTHERS.sub("", text)
        suffix = suffix[:keep_others.start()]
    suggestion = bool(_READ_ONLY.search(_QUOTE.sub("", text)))
    time_suffix = _TIME_SUFFIX.search(suffix)
    if time_prefix and time_suffix:
        return Request(capability, "duration")
    if time_suffix:
        suffix = suffix[:time_suffix.start()].rstrip(" ，,")
    time = time_suffix or time_prefix
    minutes = None
    if time:
        count, unit = time.groups()
        minutes = int(count) * {"分钟": 1, "小时": 60, "天": 1440}[unit]
        if re.search(_DURATION, _QUOTE.sub("", suffix)):
            return Request(capability, "duration")
    elif _TEMPORARY.search(_QUOTE.sub("", text)):
        return Request(capability, "duration")
    suffix = re.sub(r"^(?:中|里)?的?\s*", "", suffix)
    if match := re.fullmatch(rf"(.+?)\s*(?:临时|暂时)?({_ASSIGN})\s*(.+)", suffix):
        names, separator, goal = match.groups()
    elif prefix and (match := re.fullmatch(r"([^:：，,]*?)\s*([:：，,]|让|使|希望|目标是)\s*(.+)", suffix)):
        names, separator, goal = match.groups()
    else:
        return Request(capability, "scope")

    paths = _paths(capability, names)
    if not paths and (names or keep_others or "设计" not in prefix):
        return Request(capability, "scope")
    exact = ""
    if len(paths) == 1 and re.fullmatch(_ASSIGN, separator) and not separator.endswith("得"):
        if quote := _QUOTE.fullmatch(goal):
            exact = next(part for part in quote.groups() if part is not None)
        elif separator in ("=", "＝"):
            exact = goal
        elif goal.startswith(("「", "“", '"', "『")) and not suggestion:
            return Request(capability, "scope")
    return Request(capability, "design", paths, exact, minutes, suggestion)


def parse_request(text: str, capability: ResourceCapability) -> Request | None:
    """Require one anchored command referring to the selected resource, never a quoted order."""
    text = text.strip()
    body = _COURTESY.sub("", text)
    names = sorted({capability.title, *capability.keywords} - {""}, key=len, reverse=True)
    keywords = [r"\s*".join(re.escape(word) for word in name.split()) for name in names]
    target = r"(?:当前(?:的)?|你的|这张|这份)?\s*(?:" + "|".join(keywords) + ")"

    def matches(pattern):
        return re.fullmatch(pattern.replace("@", target), body, re.I)

    if feedback := matches(r"@\s*(?:修改)?反馈[：:]\s*(.+)"):
        return Request(capability, "feedback", text=feedback[1])
    text = text.rstrip("。！!")
    body = body.rstrip("。！!")
    if matches(r"(?:查看|查询|看看)?\s*@\s*的?(?:修改|修订|编辑|变更)?(?:记录|历史)"):
        return Request(capability, "history")
    if matches(r"撤销(?:上次|上一次|最近一次)?(?:对)?\s*@\s*的?(?:上次|上一次|最近一次)?(?:修改|编辑|调整|变更)?"):
        return Request(capability, "undo")
    if action := matches(r"(取消|拒绝|确认)(?:这次|上次)?\s*@\s*的?(?:修改|方案|设计|预览|调整)"):
        return Request(capability, "confirm" if action[1] == "确认" else "cancel")
    body = re.sub(rf"^{_SUGGEST}[，,:：\s]*", "", body)
    body = _COURTESY.sub("", body)
    time_prefix = _TIME_PREFIX.match(body)
    body = _TIME_PREFIX.sub("", body)
    body = re.sub(r"^(?:临时|暂时)\s*", "", body)
    body = _COURTESY.sub("", body)
    head = rf"(?:只)?(?:(?:由你|你来|你自己|你)?(?:自主|自行|自己|自由)?({_EDIT})|把|将)?"
    if match := matches(head + r"\s*@\s*(.*)"):
        prefix, suffix = match.groups()
        if prefix or re.search(_ASSIGN, suffix):
            return _edit(capability, prefix or "", suffix, text, time_prefix)
    return None


def _receipt(proposal: ResourceProposal) -> dict:
    message = {
        "suggestion": "这只是建议，没有改动，也不能直接提交。",
        "pending": "请核对差异和影响。确认后才会生效。",
        "applied": "已记录你对这次修改的反馈。" if proposal.feedback else "已执行这次修改。",
        "cancelled": "这项提案已取消。",
        "expired": "这项提案已过期。",
        "conflict": "资源或授权已变化，请按当前版本重新预览。",
    }[proposal.status]
    return {
        "reply_text": message,
        "card": {"type": "resource_proposal", "data": proposal.model_dump(mode="json")},
    }


class ResourceCommand:
    # Model generation owns its timeout. Commits are a separate authenticated action.
    execution_timeout = None
    meta = PluginMeta(
        id="resource_command", domain="skill", name="资源设计与编辑",
        capabilities=["owner_command", "direct_chat_only", "revision_receipt"],
        description="按号主指定的目标和范围预览修改或撤销，查询修订与记录反馈。",
    )

    def __init__(self, runtime):
        self.runtime = runtime

    def health(self):
        return PluginHealth(plugin_id=self.meta.id, domain="skill", enabled=True, status="ready")

    async def match_owner_command(self, text):
        # Read the enabled catalog on the host event loop, where the store lives.
        if not re.search(_EDIT + "|" + _ASSIGN + "|历史|记录|撤销|取消|拒绝|确认|反馈", text):
            return None
        matches = [req for cap in self.runtime.resources.catalog() if (req := parse_request(text, cap))]
        if len(matches) > 1:
            return Request(matches[0].capability, "ambiguous")
        return matches[0] if matches else None

    def current_receipt(self, reference):
        try:
            return _receipt(self.runtime.resources.get(reference))
        except (ValueError, PermissionError):
            return None

    async def handle_owner_command(self, turn: OwnerTurn, selection: Request, model):
        if not turn.direct_chat:
            return {"reply_text": ""}
        try:
            turn.verify()
            return await self._handle(turn, selection, model)
        except ValidationError as error:
            if any("duration_minutes" in item["loc"] for item in error.errors()):
                return {"reply_text": "临时生效的时长须在 1 分钟至 7 天之间。"}
            return {"reply_text": "目标、字段或内容未通过校验，请检查后重新预览。"}
        except (ValueError, PermissionError):
            return {"reply_text": "版本、范围或授权核对失败，请回工作台核对当前记录。"}
        except (HTTPException, TimeoutError):
            return {"reply_text": "这次没有生成可用的方案，请稍后重试。"}

    async def _handle(self, turn, request, model):
        service = self.runtime.resources
        cap, action = request.capability, request.action
        target = cap.id, cap.resource_id
        if action == "ambiguous":
            return {"reply_text": "匹配了多个资源，请指定唯一的资源名称。"}
        if action == "duration":
            return {"reply_text": "请明确临时生效的时长，用数字注明分钟、小时或天，最长 7 天。"}
        if action == "scope":
            fields = "、".join(field.label for field in cap.fields)
            return {"reply_text": f"请说明要修改{cap.title}的哪一项，以及希望达到的效果。可选项有{fields}。"}
        if action == "confirm":
            return {"reply_text": "请在对应的预览卡片中核对差异并确认。"}
        state = service.state(*target)
        revision = state.snapshot.revision
        if action == "history":
            zone = business_timezone(self.runtime.browsing)
            rows = [
                f"{format_local_datetime(item.created_at, zone)} · " + "、".join(change.label for change in item.changes)
                + ("（可撤销）" if item.can_undo else "")
                for item in state.history[:10]
            ]
            return {"reply_text": f"{state.snapshot.title}最近的修订\n" + "\n".join(rows) if rows else "还没有修订记录。"}
        if action == "undo":
            if not state.history or not state.history[0].can_undo:
                return {"reply_text": "当前没有可撤销的修订。"}
            undo = ResourceUndo(
                request_id=turn.request_id, revision=state.history[0].revision, expected_revision=revision,
            )
            proposal = service.undo(*target, undo, verify=turn.verify, origin="chat")
        elif action == "cancel":
            pending = [p for p in state.proposals if p.status == "pending"]
            if len(pending) != 1:
                return {"reply_text": "没有唯一待确认的提案，请在对应的预览卡片中操作。"}
            proposal = service.cancel(pending[0].id, verify=turn.verify)
        elif action == "feedback":
            if not state.history or not state.history[0].proposal_id:
                return {"reply_text": "当前修订没有关联提案，请在修订记录中选择要反馈的方案。"}
            proposal = service.feedback(state.history[0].proposal_id, request.text, verify=turn.verify)
        elif action == "design":
            exact = {}
            if request.text:
                path, = request.fields
                field = next(item for item in cap.fields if item.path == path)
                exact[path] = request.text if field.kind == "text" else [request.text]
            design = ResourceDesign(
                request_id=turn.request_id, goal=turn.instruction, fields=list(request.fields),
                expected_revision=revision, duration_minutes=request.minutes, proposal_only=request.suggestion,
                exact=exact,
            )
            proposal = await service.design(*target, design, verify=turn.verify, model=model, origin="chat")
        else:
            raise ValueError("未知资源指令")
        turn.verify()
        response = _receipt(proposal)
        if proposal.status != "suggestion":
            response["receipt_ref"] = proposal.id
        return response
