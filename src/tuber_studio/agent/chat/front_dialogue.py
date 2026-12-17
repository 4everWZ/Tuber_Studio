"""Thin foreground Omni dialogue: streaming chat, delegation ack and DeliveryPacket paraphrasing (L2a)."""

import asyncio
import json
import re
import time

import httpx
from fastapi import HTTPException

from ...core.errors import ContextWindowExceeded
from ...core.identity import operating_account_facts, owner_address_label, without_model_identity
from ...core.store import dump
from ...core.turns import model_request_guard
from ...persona.characters.embodiment import visual_self_anchor_enabled
from ...persona.context.temporal import format_volatile_clock
from ...persona.control_specs import always_on_activity_enabled, effective_scene_mode
from ...persona.memory.activity_state import AlwaysOnActivityService
from ...persona.runtime import PersonaPromptCompiler, match_active_lore, normalize_scene_mode
from ..tasks.history import build_shared_task_summary as build_shared_task_summary
from ..tasks.history import history_preference
from .assistant_output import AssistantTextStream, assistant_markdown, clock_readout, workbench_fields
from .context import ChatContext
from .lookup import operator_facts, workshop_lookup
from .lookup.personal_agent import object_scope
from .models import ChatIntent, DeliveryPacket, chat_model_provider, text_generation_slot

_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL)
_FRONT_JSON_SCHEMA = {
    "type": "object",
    "title": "FrontDialogueReply",
    "required": ["reply_markdown"],
    "additionalProperties": False,
    "properties": {
        "reply_markdown": {"type": "string", "minLength": 1, "maxLength": 4000},
    },
}


def _clean_front_reply(raw: str) -> str:
    text = _THINK_BLOCK.sub("", raw or "").strip()
    if text.startswith("{"):
        try:
            payload = json.loads(text)
            if isinstance(payload, dict):
                for key in ("reply_markdown", "reply", "text", "content"):
                    if isinstance(payload.get(key), str) and payload[key].strip():
                        text = payload[key].strip()
                        break
        except ValueError:
            pass
    cleaned = assistant_markdown(text).strip()
    if not cleaned:
        raise ValueError("前台对话未返回有效可见文本")
    return cleaned



async def _generate_plain_text(provider, messages, *, max_tokens, on_content=None, on_stage=None,
                               char=None, request_id="", source_text=""):
    if callable(getattr(provider, "generate_text_stream", None)):
        raw = await provider.generate_text_stream(
            messages, max_tokens=max_tokens, on_content=on_content, on_stage=on_stage,
        )
        return _clean_front_reply(raw)
    if callable(getattr(provider, "generate_text", None)):
        raw = await provider.generate_text(messages, max_tokens=max_tokens)
        if on_content:
            on_content(raw)
        return _clean_front_reply(raw)
    if callable(getattr(provider, "generate_assistant_json", None)):
        payload = await provider.generate_assistant_json(
            messages, _FRONT_JSON_SCHEMA, max_tokens=max_tokens, on_content=on_content, on_stage=on_stage,
        )
        if isinstance(payload, dict) and isinstance(payload.get("reply_markdown"), str):
            return _clean_front_reply(payload["reply_markdown"])
        raise ValueError("前台对话未返回有效的 reply_markdown")
    generated = await provider.generate(messages, char, request_id, source_text=source_text)
    return generated.spoken_text.strip()


def _append_owner_binding_to_directive(directive: str, char: dict) -> str:
    owner_info = char.get("bilibili_owner") if isinstance(char, dict) else None
    if isinstance(owner_info, dict) and str(owner_info.get("uid") or "").strip():
        owner_line = f"绑定账号所有者：{owner_info.get('name') or ''} (UID:{owner_info['uid']})".strip()
    else:
        owner_line = "绑定账号所有者：未绑定"
    if "</runtime_directive>" in directive:
        return directive.replace("</runtime_directive>", f"{owner_line}\n</runtime_directive>", 1)
    return f"{directive}\n{owner_line}"


def _thin_system_messages(
    char,
    request_id,
    user_text,
    *,
    notes=(),
    unified_memories=(),
    task_summaries=(),
    account_facts=None,
    temporary=False,
    history_enabled=True,
    clock_hint="",
    activity_state="",
    local_clock="",
    visual_anchor_blocks=(),
    scene_mode=None,
    tier="FAMILIAR",
    affect_projection=None,
    actor_identity=None,
    history=(),
    compiler=None,
    include_directive=True,
):
    del request_id, user_text
    owner = owner_address_label(char)
    ref = owner if owner != "你" else "对方"
    active_compiler = compiler or PersonaPromptCompiler()
    resolved_scene = normalize_scene_mode(scene_mode, default="chat") if scene_mode else "chat"
    layer0 = active_compiler.compile_core_identity(char)
    layer1 = active_compiler.compile_mounted_skills(
        char,
        scene_key=resolved_scene,
        tier=tier,
        channel="owner_chat",
    )
    instruction = (
        f"你是{char['name']}。只负责自然接话与角色语气陪伴，直接用第一人称纯文字回复（禁止输出 JSON 或内部标签）。"
        "只用中文自然口吻回复，不要附带英文说明或元注释。"
        "闲聊、感想、玩笑和假设直接接话。"
        "你当前没有直接执行后台操作的权限；需要查记录、写材料或后台处理的事会交给后台异步回交，切勿口头虚构已完成发送、查库或操作回执。"
    )
    if not temporary and not history_enabled:
        instruction += f"本轮只提供当前对话；若{ref}问及早先私聊记录而未附带上下文，请直接请{ref}点名或复述相关内容。"
    sys_blocks = [block for block in (layer0, layer1, instruction) if block]
    messages = [{"role": "system", "content": "\n\n".join(sys_blocks)}]
    if not temporary and visual_anchor_blocks:
        anchor_parts = [dict(part) for part in visual_anchor_blocks if isinstance(part, dict)]
        if anchor_parts:
            messages.append({"role": "user", "content": anchor_parts})
    if unified_memories:
        messages.append({
            "role": "user",
            "content": "已记住的长期记忆（自然记在心里作为背景即可，不必刻意背诵或逐字复述）：\n"
            + "\n".join(f"- {item['content']}" for item in unified_memories),
        })
    if notes:
        messages.append({
            "role": "user",
            "content": "与本轮相关的记忆资料，只作为自然语气背景：" + dump([
                {
                    "note": entry["anecdote"],
                    **(
                        {"original": entry["exact_source"]["quote"]}
                        if entry.get("exact_source") and entry["exact_source"]["quote"] != entry["anecdote"]
                        else {}
                    ),
                }
                for entry in notes
            ]),
        })
    if task_summaries:
        messages.append({
            "role": "user",
            "content": "当前活跃或近期交办摘要（仅供参考，禁止虚构未交付成果）：" + dump(task_summaries[:3]),
        })
    if history:
        messages.extend(PersonaPromptCompiler.strip_runtime_directives(history))
    if include_directive:
        resolved_ident = actor_identity or {"tier": "bound_owner", "owner_address": owner, "is_owner": True}
        trigger_text = ""
        for item in reversed(history or ()):
            if isinstance(item, dict) and item.get("role") == "user":
                c = item.get("content")
                trigger_text = c if isinstance(c, str) else dump(c)
                break
        directive = _append_owner_binding_to_directive(
            active_compiler.compile_ephemeral_directive(
                tier=tier,
                affect_projection=affect_projection,
                speaker={"name": owner},
                actor_identity=resolved_ident,
                operating_account=account_facts,
                local_clock=clock_hint or local_clock or None,
                activity_state=activity_state or None,
                active_lore=match_active_lore(char, trigger_text, limit=2),
            ),
            char,
        )
        messages.append({"role": "system", "content": directive})
    return messages


async def generate_chat_reply(context: ChatContext, char, account, request_id, data, *, notes=(), audit=None,
                              history=(), emit=None, clock_fields=(), local=None, discussed=None,
                              discussed_facts=None, validate_history=None, report=None,
                              generation_slot=None) -> tuple[ChatIntent, dict | None]:
    """Generate a thin-Omni conversational turn without tool/workflow planning schemas."""
    runtime = context.runtime
    prepared_provider = chat_model_provider(runtime)
    uses_model_card = getattr(prepared_provider, "uses_model_card", False)
    history_use = history_preference(runtime) if history and not data.temporary else None
    fictional_life = None
    if not data.temporary and discussed_facts is None:
        fictional_life, fictional_binding = runtime.fictional_context(char["id"], account)
        if fictional_binding:
            audit = (audit or {}) | {"fictional_life": fictional_binding}
    streamable = (
        emit is not None
        and not (audit and ("organized_memory" in audit or "fictional_life" in audit))
        and not history_use
        and not clock_fields
        and (not discussed or not discussed.get("artifact"))
    )
    local = local or operator_facts.now(context.browsing)
    service = getattr(runtime, "account", None)
    account_facts = operating_account_facts(service.status()) if service else None
    task_summaries = ([] if data.temporary else
                      build_shared_task_summary(runtime, context, char, account, limit=3))

    clock_hint = ""
    if clock_fields:
        rendered_clock = workbench_fields(" ".join("{{" + field + "}}" for field in clock_fields), local)
        clock_hint = f"本轮参考的当前本地时间：{rendered_clock}。用角色口吻自然简短接一句，精确数值会在末尾附带。"

    unified_memories = (
        []
        if data.temporary
        else runtime.unified_memory.for_prompt("owner", character_id=char["id"], limit=15)
    )
    if isinstance(local, dict):
        tz_name = str(local.get("timezone") or "Asia/Taipei")
    else:
        tz_info = getattr(local, "tzinfo", None)
        tz_name = str(getattr(tz_info, "key", None) or tz_info or "Asia/Taipei")
    activity_summary = ""
    store = getattr(runtime, "store", None)
    if not data.temporary and always_on_activity_enabled(store) and store is not None:
        activity_svc = getattr(runtime, "activity_state", None) or AlwaysOnActivityService(store)
        activity_summary = activity_svc.prompt_summary(
            char["id"],
            scope="owner",
            account_id=str((account_facts or {}).get("uid") or ""),
            tz_name=tz_name,
        )
    local_clock = "" if data.temporary else format_volatile_clock(tz_name=tz_name)
    visual_anchor_blocks: list[dict] = []
    embodiment = getattr(runtime, "embodiment", None)
    if (
        not data.temporary
        and store is not None
        and visual_self_anchor_enabled(store)
        and embodiment is not None
        and callable(getattr(embodiment, "build_visual_anchor_block", None))
    ):
        visual_anchor_blocks = embodiment.build_visual_anchor_block(char["id"])
    persona_rt = getattr(runtime, "persona_runtime", None)
    compiler = getattr(persona_rt, "compiler", None) or PersonaPromptCompiler()
    affect_buf = getattr(persona_rt, "affect", None)
    scene_mode = normalize_scene_mode(effective_scene_mode(store), default="chat") if store is not None else "chat"
    owner_addr = owner_address_label(char)
    actor_identity = {"tier": "bound_owner", "owner_address": owner_addr, "is_owner": True}
    tier = "FAMILIAR"
    relationships = getattr(runtime, "relationships", None)
    if not data.temporary and relationships is not None:
        owner_uid = str((char.get("bilibili_owner") or {}).get("uid") or "").strip()
        rel_platform = "bilibili" if owner_uid else "studio"
        rel_uid = owner_uid or "owner"
        acct_uid = str((account_facts or {}).get("uid") or account or "")
        rel_dir = relationships.prompt_directive_view(char["id"], rel_platform, rel_uid, account_id=acct_uid)
        rel_tier = str(rel_dir.get("tier") or "")
        if rel_tier and rel_tier != "STRANGER":
            tier = rel_tier
    affect_key = f"owner_chat:{char['id']}:{account or ''}"
    affect_projection = affect_buf.project_directive(affect_key) if affect_buf is not None else None

    prefix = _thin_system_messages(
        char,
        request_id,
        data.message,
        notes=notes,
        unified_memories=unified_memories,
        task_summaries=task_summaries,
        account_facts=account_facts,
        temporary=data.temporary,
        history_enabled=history_preference(runtime)["history_enabled"],
        clock_hint=clock_hint,
        activity_state=activity_summary,
        local_clock=local_clock,
        visual_anchor_blocks=visual_anchor_blocks,
        scene_mode=scene_mode,
        tier=tier,
        affect_projection=affect_projection,
        actor_identity=actor_identity,
        compiler=compiler,
        include_directive=False,
    )
    if fictional_life:
        prefix.append({"role": "user", "content": "【角色故事里的虚构日常】\n" + dump(fictional_life)})
    if discussed_facts is not None:
        prefix.append({
            "role": "user",
            "content": (
                "这是只读交谈，本轮没有新交办或修改，请严格按下面附带版本回答。"
                "选材理由只引用记录中的真实理由，区分对方原话与补充说明；记录没写时坦诚说明。"
            ),
        })
        current_content = dump({"task": discussed_facts, "message": data.message})
    else:
        current_content = data.message
    directive_msg = {
        "role": "system",
        "content": _append_owner_binding_to_directive(
            compiler.compile_ephemeral_directive(
                tier=tier,
                affect_projection=affect_projection,
                speaker={"name": owner_addr},
                actor_identity=actor_identity,
                operating_account=account_facts,
                local_clock=clock_hint or local_clock or None,
                activity_state=activity_summary or None,
                active_lore=match_active_lore(char, str(data.message or ""), limit=2),
            ),
            char,
        ),
    }
    current = {"role": "user", "content": current_content}

    first_text = None
    sent = ""
    decoder = None

    def check_delivery_scope():
        context.check_scope(char, account)
        if service and account_facts != operating_account_facts(service.status()):
            raise HTTPException(409, "运营登录账号资料已变化，请重新发送")
        if discussed is not None and not context.task_history.read(discussed["task_id"], discussed["artifact"]):
            raise HTTPException(409, "任务权限已变化，请重新查看")

    def check_transcript_scope():
        check_delivery_scope()
        runtime.validate_memory_delivery(audit)
        if validate_history:
            validate_history()

    def deliver(text):
        nonlocal first_text, sent
        check_delivery_scope()
        rendered = workbench_fields(decoder.emitted + text, local, partial=True)
        if not rendered.startswith(sent) or rendered == sent:
            return
        if first_text is None:
            first_text = time.monotonic()
        emit("delta", rendered[len(sent):])
        sent = rendered

    def read_chunk(text):
        if decoder:
            decoder.feed(text)

    if callable(getattr(prepared_provider, "generate_text_stream", None)) or callable(getattr(prepared_provider, "generate_text", None)):
        use_plain_decoder = True
    else:
        use_plain_decoder = False

    if report:
        report("preflight")
    if prepare := getattr(prepared_provider, "prepare_assistant_capacity", None):
        await prepare()
    if report:
        report("queued")

    slot = generation_slot() if generation_slot else text_generation_slot(runtime)
    try:
        async with slot:
            context.check_scope(char, account)
            runtime.validate_memory_delivery(audit)
            provider = chat_model_provider(runtime)
            if provider is not prepared_provider:
                raise HTTPException(409, "推理模型已切换，可重新发送")
            maximum = max(512, min(2048, getattr(provider, "config", {}).get("max_tokens", 1024)))
            stripped_history = PersonaPromptCompiler.strip_runtime_directives(history)
            if discussed_facts is not None:
                wire = [*prefix, directive_msg, current]
            elif uses_model_card:
                if data.temporary:
                    wire = await ChatContext.fit_assistant_history(provider, prefix, stripped_history, current, None, maximum)
                    wire.insert(-1, directive_msg)
                else:
                    turns = [stripped_history[index:index + 2] for index in range(0, len(stripped_history), 2)]
                    wire = await runtime.context.prepare_transcript(
                        context.scope(char), char, prefix, turns, [directive_msg, current], provider=provider,
                        output_tokens=maximum, validate=check_transcript_scope,
                    )
            else:
                wire = [*prefix, *stripped_history, directive_msg, current]
            if streamable and (not discussed or not discussed.get("artifact")):
                decoder = AssistantTextStream(deliver, plain=use_plain_decoder, allow_reply_only=not use_plain_decoder)
            check_transcript_scope()
            with model_request_guard(check_transcript_scope):
                raw_text = await _generate_plain_text(
                    provider,
                    wire,
                    max_tokens=maximum,
                    on_content=read_chunk if (emit and streamable) else None,
                    on_stage=report,
                    char=char,
                    request_id="operator:" + request_id,
                    source_text=data.message,
                )
            check_delivery_scope()
            runtime.validate_memory_delivery(audit)
            if validate_history:
                validate_history()
            reply = workbench_fields(raw_text, local)
            if clock_fields:
                reply = clock_readout(reply, clock_fields, local)
            decision = ChatIntent(
                action="chat",
                reference=discussed["task_id"] if discussed else None,
            )
            decision._reply_markdown = reply
            decision._clock_fields = tuple(dict.fromkeys(clock_fields))
            return decision, audit
    except ContextWindowExceeded as error:
        raise HTTPException(422, str(error)) from error
    except (ValueError, TimeoutError, httpx.HTTPError) as error:
        raise HTTPException(503, "这轮回复未完成，可以重试。") from error


async def acknowledge_delegation(context: ChatContext, char, request_id, user_message, packet: DeliveryPacket, *,
                                 generation_slot=None) -> str:
    """Voice a brief natural foreground ack after background task creation; deterministic fallback."""
    if packet.kind != "task_accepted" or "已预约" in packet.summary:
        return packet.summary
    provider = chat_model_provider(context.runtime)
    if not getattr(provider, "uses_model_card", False) or not (
        callable(getattr(provider, "generate_text_stream", None)) or callable(getattr(provider, "generate_text", None))
    ):
        return packet.summary
    messages = _thin_system_messages(char, request_id, user_message)
    messages.extend([
        {
            "role": "system",
            "content": (
                f"后台已正式立项并开始处理{owner_address_label(char)}交办的这件事（受理信息：{packet.summary}）。"
                f"请你用角色口吻说一两句简短、自然的承接语，明确告诉{owner_address_label(char)}已经交给后台去做、做好后会在当前对话回交，不要编造进度或提前给结论。"
            ),
        },
        {"role": "user", "content": user_message},
    ])
    slot = generation_slot() if generation_slot else text_generation_slot(context.runtime)
    try:
        async with asyncio.timeout(10), slot:
            context.check_scope(char, context.account())
            text = await _generate_plain_text(provider, messages, max_tokens=160, char=char, request_id=request_id)
            return text or packet.summary
    except (ValueError, TimeoutError, httpx.HTTPError, HTTPException):
        return packet.summary


async def paraphrase_delivery(context: ChatContext, char, account, request_id, data, result, packet: DeliveryPacket,
                              audit, *, generation_slot=None):
    """Voice a DeliveryPacket / tool read result with thin Omni plain text while preserving receipts."""
    if not context.recall_visible(result):
        raise HTTPException(409, "记忆来源或授权已变化，请重新读取")
    receipt = result.get("tool_receipt") or {}
    if receipt.get("state") in {"empty", "unavailable", "forbidden"}:
        return result
    if result.get("clarification_request") or not result.get("reply_text"):
        return result
    runtime = context.runtime
    provider = chat_model_provider(runtime)
    slot = generation_slot() if generation_slot else text_generation_slot(runtime)

    if "lookup_chosen" in result:
        chosen = result["lookup_chosen"]
        scope = (object_scope(runtime), history_preference(runtime))
        opening = ""
        if getattr(provider, "uses_model_card", False) and (
            callable(getattr(provider, "generate_text_stream", None)) or callable(getattr(provider, "generate_text", None))
        ):
            summary_items = [
                {"kind": item["kind"], "title": workshop_lookup.label(item), "state": item["state"]}
                for item in chosen[:3]
            ]
            messages = _thin_system_messages(char, request_id, data.message)
            messages.extend([
                {
                    "role": "system",
                    "content": (
                        "这次查询已经完成。请用角色口吻写一句简短自然的开场感想或接话（纯文字 1 句话，不超过 60 字）；"
                        "具体视频标题、评论原话、编号、时码与链接会在下方直接展示，禁止你自己拼链接或复读完整条目：\n"
                        + dump(summary_items)
                    ),
                },
                {"role": "user", "content": data.message},
            ])
            try:
                async with asyncio.timeout(12), slot:
                    opening = await _generate_plain_text(provider, messages, max_tokens=160, char=char, request_id=request_id)
            except (ValueError, TimeoutError, httpx.HTTPError):
                opening = ""
        context.check_scope(char, account)
        runtime.validate_memory_delivery(audit)
        if scope != (object_scope(runtime), history_preference(runtime)):
            raise HTTPException(409, "读取权限已变化，请重新查询")
        sections, sources = workshop_lookup.present(chosen, opening)
        return result | {
            "lookup_items": chosen,
            "reply_sections": sections,
            "sources": sources,
            "reply_text": "\n\n".join(sections),
            "reply_format": "plain",
            "card": None,
        }

    if result.get("reply_sections"):
        return result
    mirror_image_url = result.pop("_mirror_image_url", None)
    pending_mirrors = getattr(runtime, "_pending_mirror_images", None)
    if isinstance(pending_mirrors, dict):
        pooled = pending_mirrors.pop(str(request_id), None)
        if not mirror_image_url:
            mirror_image_url = pooled
    messages = _thin_system_messages(char, request_id, data.message)
    if mirror_image_url:
        user_content: str | list[dict] = [
            {"type": "text", "text": data.message},
            {"type": "text", "text": "[照镜子参考图：仅供核对当前外观与穿搭，勿复读设定]"},
            {"type": "image_url", "image_url": {"url": mirror_image_url}},
        ]
    else:
        user_content = data.message
    messages.extend([
        {
            "role": "system",
            "content": f"这次读取已经结束。只用中文自然口吻把查到的答案告诉{owner_address_label(char)}，严格以回执为准，不要附带英文注释或额外解释。以下是本轮已经取得的读取回执："
            + dump({"summary": packet.summary, "receipt": packet.tool_receipt, "sources": packet.sources[:4]}),
        },
        {"role": "user", "content": user_content},
    ])
    try:
        async with asyncio.timeout(24), slot:
            reply = await _generate_plain_text(provider, messages, max_tokens=1024, char=char, request_id=request_id)
    except (ValueError, TimeoutError, httpx.HTTPError):
        return result
    context.check_scope(char, account)
    runtime.validate_memory_delivery(audit)
    if not context.recall_visible(result):
        raise HTTPException(409, "记忆来源或授权已变化，请重新读取")
    return result | {"reply_text": reply, "reply_format": "markdown"}


async def paraphrase_task_delivery(runtime, char, packet: DeliveryPacket) -> str:
    """Role-voice an asynchronous background task delivery packet for Push Back."""
    if not packet.summary:
        return ""
    provider = chat_model_provider(runtime)
    if not getattr(provider, "uses_model_card", False) or not (
        callable(getattr(provider, "generate_text_stream", None)) or callable(getattr(provider, "generate_text", None))
    ):
        return packet.summary
    status_label = {
        "task_completed": "已完成并交回成果",
        "task_waiting_approval": "待确认下一步发布或操作",
        "task_failed": "未能顺利完成",
    }.get(packet.kind, "已有进展更新")
    messages = _thin_system_messages(char, "delivery", "同步后台任务交付")
    owner = owner_address_label(char)
    messages.extend([
        {
            "role": "system",
            "content": (
                f"后台任务当前{status_label}。请用角色口吻简短转述下面这份核验回执给{owner}，忠于原结论、状态与限制，不编造链接、文件或额外细节："
                + dump({"status": status_label, "summary": packet.summary, "facts": packet.facts})
            ),
        },
        {"role": "user", "content": "向我同步刚才任务的结果。"},
    ])
    try:
        async with asyncio.timeout(10), text_generation_slot(runtime):
            with without_model_identity():
                return await _generate_plain_text(provider, messages, max_tokens=220, char=char, request_id="delivery")
    except (ValueError, TimeoutError, httpx.HTTPError):
        return packet.summary
