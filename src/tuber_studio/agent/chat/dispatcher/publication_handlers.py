"""Outgoing queue and dynamic publication dispatch handlers."""

from ....operations.facade import (
    attach_operator_draft_image,
    create_operator_dynamic_draft,
    propose_dynamic_edit,
)
from ..lookup import outgoing_queue
from ..lookup.dynamic_publication import PUBLICATION_TOOL, requested_draft_ids
from ..lookup.personal_agent import object_scope
from ..models import _DYNAMIC_ID, _DYNAMIC_URL


async def dispatch_publication_action(dispatcher, intent, char, request_id, data, kind, topic, request, *, persist_turn=None):
    ctx = dispatcher.ctx
    runtime = ctx.runtime
    if kind == "attach_image_to_draft":
        from fastapi import HTTPException

        if not intent.publication_channel:
            raise HTTPException(422, "请指定稿件所属渠道")
        refs = [row for row in data._owner_images if row["asset_id"] == intent.image_asset_id]
        if len(refs) != 1 or refs[0]["visibility"] != "gallery":
            raise HTTPException(409, "请明确选择本轮允许公开用途的附件")
        # Natural-language routing must ground its write in a current owner directive,
        # not in text embedded in a picture or a hypothetical question.
        if data.intent is None:
            import re
            if (not re.search(r"把|将|使用|换成|替换|绑定|配上|设为|用作", data.message)
                    or re.search(r"假如|如果|要不要|好不好|怎么样|能否考虑", data.message)):
                raise HTTPException(409, "请明确要求把哪张图用于指定草稿")
        named = requested_draft_ids(data.message)
        if not intent.reference or not intent.reference.isdecimal() or named != {int(intent.reference)}:
            raise HTTPException(409, "请明确指定一个待审草稿编号")
        ctx.media.resolve(data.image_attachments, char, ctx.account(), ctx.conversation(char), data._owner_authorized)
        try:
            row, origin = attach_operator_draft_image(
                ctx.browsing, intent.publication_channel, int(intent.reference), refs[0]["asset_id"], account_id=ctx.account(),
                character_id=char["id"], character_version=char["version"], sha256=refs[0]["sha256"],
            )
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        return {
            "reply_text": f"已将这张附件绑定到草稿 {intent.reference}，等待审核。",
            "publication_scope": ctx.binding(char), "card": None,
            "tool_receipt": {"action": "attach_image_to_draft", "channel": intent.publication_channel,
                             "draft_id": int(intent.reference), "asset_id": refs[0]["asset_id"],
                             "sha256": refs[0]["sha256"], "status": row["status"], **origin},
        }
    if kind in {"outgoing_queue", "prepare_publication"}:
        scope = ctx.binding(char)
        if not scope[0]:
            if kind == "prepare_publication":
                return {
                    "reply_text": "还没有核验 B 站运营账号，这次没发。",
                    "card": {"type": "action_interaction", "data": {
                        "kind": "login", "href": "#accounts", "target": "B 站运营登录账号",
                    }},
                }
            return {"reply_text": "请先连接 B 站运营登录账号。", "card": None}
        channel = intent.publication_channel or outgoing_queue.named_channel(request)
        if channel is None and intent._subject and intent._subject.kind == "outgoing":
            channel = intent._subject.identity
        snapshot = outgoing_queue.queue_snapshot(ctx.store, scope, channel, prepare=kind == "prepare_publication")
        if kind == "prepare_publication" and channel == "dynamics":
            post_ids = outgoing_queue.pending_dynamic_ids(ctx.store, scope)
            if named := requested_draft_ids(request):
                post_ids = [key for key in post_ids if key in named]
            tasks_rt = runtime.tasks
            client = getattr(ctx.dynamics.account.adapter, "client", None)
            if (PUBLICATION_TOOL not in tasks_rt.tools or not callable(getattr(client, "post", None))
                    or getattr(client, "is_closed", False)):
                return {
                    "reply_text": "动态发布工具当前不可用，这次没发。可以先查看草稿。",
                    "assistant_read_scope": object_scope(runtime),
                    "publication_scope": scope,
                    "card": {"type": "publication_queue", "data": snapshot},
                }
            if not post_ids:
                return {
                    "reply_text": "当前没有可送审的待发动态，这次没发。",
                    "assistant_read_scope": object_scope(runtime),
                    "publication_scope": scope,
                    "card": {"type": "publication_queue", "data": snapshot},
                }
            result = {
                "reply_text": "已接下核对待发动态。核对后会在这里请你确认。",
                "card": {"type": "agent_task", "data": {"id": request_id}},
            }
            tasks_rt.create(
                request_id,
                request,
                source_key=request_id,
                prepared_step={"tool": PUBLICATION_TOOL, "arguments": {"post_ids": post_ids}},
                on_create=(lambda database: persist_turn(database, result)) if persist_turn else None,
            )
            return result
        return {
            "reply_text": outgoing_queue.queue_answer(snapshot),
            "publication_scope": scope,
            "card": {"type": "publication_queue", "data": snapshot},
            "tool_receipt": {"action": "read", "group": "outgoing", "values": {
                group["channel"]: group["counts"] for group in snapshot["groups"]
            }},
        }
    if kind == "dynamic":
        account = ctx.account()
        if intent.source == "discussion":
            history = ctx.assistant_history(char, account, discussion=True)
            if not history and not topic:
                return {"reply_text": "想写哪段讨论？", "card": None}
            material = history + ([{"topic": topic}] if topic else [])
            try:
                topic = await dispatcher.public_text(data.message, material, purpose="动态")
            except ValueError:
                return {"reply_text": "这段内容暂时提取不出可公开的主题，可以告诉我想分享哪一点。", "card": None}
            ctx.check_scope(char, account)
        row = await create_operator_dynamic_draft(ctx.dynamics, char, request_id, topic, account=account)
        return {"reply_text": "草稿已保存。", "card": {"type": "dynamic_draft", "data": ctx.draft_view(row)}}
    if kind == "edit_dynamic":
        identifiers = set(_DYNAMIC_URL.findall(data.message) or _DYNAMIC_ID.findall(data.message))
        if len(identifiers) != 1:
            return {"reply_text": "请给我一条要修改的动态链接或动态 ID。", "card": None}
        identifier = identifiers.pop()
        replacement = None
        if data._owner_images:
            import re

            from fastapi import HTTPException
            refs = [row for row in data._owner_images if row["asset_id"] == intent.image_asset_id]
            if (len(refs) != 1 or refs[0]["visibility"] != "gallery" or
                    not re.search(r"替换|换成|换图|更换|配图", data.message)
                    or re.search(r"假如|如果|要不要|好不好|怎么样|能否考虑", data.message)):
                raise HTTPException(409, "请明确指定原动态及本轮要替换的公开配图")
            ctx.media.resolve(data.image_attachments, char, ctx.account(), ctx.conversation(char), data._owner_authorized)
            replacement = {key: refs[0][key] for key in ("asset_id", "sha256")}
        edit = await propose_dynamic_edit(ctx.dynamics, char, request_id, identifier, data.message,
                                          replacement_image=replacement)
        result = {"reply_text": "已准备好原动态的修订。", "card": {"type": "dynamic_edit", "data": {"request_id": edit["request_id"]}}}
        if replacement:
            result["tool_receipt"] = {"action": "edit_dynamic", "platform_id": identifier, "request_id": edit["request_id"],
                                      "status": edit["status"], **replacement}
        return result
    return None
