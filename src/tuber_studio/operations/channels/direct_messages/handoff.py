"""Atomic draft disposition and queue transfer. No recovery scans of historical reviews."""

import asyncio
import json
import sqlite3
import time

from ....core.time import day_window
from ...kernel.control import canonical_intent
from ...kernel.draft_governance import refresh_draft
from ..attachments import image_scope
from ..attachments.usage import message_scope
from .sources import require_reply_sources


def _route(service, draft, check, automatic, epoch, selection_failed):
    if selection_failed:
        return "review", "表情选择失败，正文已保存"
    if check.get("output", {}).get("needs_review"):
        return "review", "输出检查要求人工审核"
    if not automatic:
        return "review", "此次生成未授权自动发送"
    if not service.policy()["auto_send"] or not service.policy()["enabled"]:
        return "revoked", "私信自动发送已停用"
    try:
        service._origin_round(draft, active=True)
        service.operations.assert_authorized(
            automatic=True, channel="messages", account_id=draft["account_id"],
            character={"id": draft["character_id"], "version": draft["character_version"]}, epoch=epoch,
        )
    except ValueError:
        return "revoked", "原任务、账号或授权已变化"
    return "queue", "已交给发送队列"


def save_generated(service, draft, check, *, automatic, epoch, selected, selection_failed,
                   preserve_attachments, reply, ref, character, decide=None):
    identity = draft["id"]
    state, reason = _route(service, draft, check, automatic, epoch, selection_failed)
    browsing = getattr(service.runtime, "browsing", None)
    queue = browsing.sends if browsing else None
    if state == "queue" and not queue:
        state, reason = "direct", "等待当前会话提交"
    owner = f"dm-draft:{identity}"
    meme = selected["asset_id"] if selected else draft["meme_id"] if preserve_attachments else None
    kind = "image" if selected else draft["message_kind"] if preserve_attachments else "text"
    if selected:
        service.memes.pin(meme, character, owner, audience=message_scope(draft))
    letter = None
    version = time.time()
    try:
        with service.store.db as db:
            db.execute("BEGIN IMMEDIATE")
            if decide:
                outcome = decide()
                check["interaction"] = outcome.model_dump()
                if outcome.action == "silence":
                    state, reason = "review", "原会话已处理或判断已变化"
            if state == "queue":
                scope = (draft["account_id"], draft["character_id"], draft["character_version"])
                db.execute("SAVEPOINT dm_transfer")
                try:
                    if epoch is None or db.execute(
                        "SELECT 1 FROM operation_send_queue WHERE channel='messages' AND source_id=?",
                        (str(identity),),
                    ).fetchone() or not queue.stage(
                        db, "messages", identity, scope, epoch, direct=draft["source_kind"] == "message",
                    ):
                        raise ValueError("未确认唯一交接")
                except (ValueError, sqlite3.Error, RuntimeError):
                    db.execute("ROLLBACK TO dm_transfer")
                    state, reason = "blocked", "自动交接中断，未发送"
                    letter = queue.faults.handoff(db, draft)
                    if draft["source_kind"] == "message":
                        db.execute("INSERT OR REPLACE INTO dm_pending_transfer VALUES(?,?)", (identity, version))
                finally:
                    db.execute("RELEASE dm_transfer")
            check["dm_delivery_route"] = {"state": state, "reason": reason, "version": version, "epoch": epoch}
            updated = db.execute(
                "UPDATE dm_drafts SET status='pending_review',resume_pending=0,next_attempt_at=0,text=?,"
                "answer_check=?,model=?,image_ref=?,message_kind=?,meme_id=?,error=?,updated_at=? "
                "WHERE id=? AND status='generating' AND source_id=? AND receipt IS NULL",
                ("" if selected and automatic else reply.spoken_text, json.dumps(check, ensure_ascii=False),
                 service.settings.data["omni"]["responses_model"], json.dumps(ref) if ref else None, kind, meme,
                 reason if selection_failed or state == "blocked" else None, version, identity, draft["source_id"]),
            )
            if updated.rowcount != 1:
                raise ValueError("私信已改变，未安装过期回复")
            refresh_draft(db, "messages", identity)
    except BaseException:
        if selected:
            service.memes.release(owner, keep_asset_id=draft.get("meme_id"))
        raise
    if queue and state == "queue":
        queue.wake()
    if letter is not None:
        queue.faults.notify_committed(letter)
        asyncio.get_running_loop().call_soon(recover_transfer, service, identity, version)
    if selected:
        service.memes.release(owner, keep_asset_id=meme)
    return state == "direct"


def recover_transfer(service, identity, version):
    """A single completion/startup signal. Never scan drafts or replay a submission."""
    draft = service.store.one(
        "SELECT * FROM dm_drafts WHERE id=? AND updated_at=? AND status='pending_review' AND receipt IS NULL",
        (identity, version),
    )
    if not draft or service.closed:
        return
    audit = json.loads(draft["answer_check"] or "{}")
    route = audit.get("dm_delivery_route", {})
    if route.get("state") != "blocked" or route.get("version") != version or route.get("recovery_seen"):
        return
    epoch = route["epoch"]
    if _route(service, draft, audit, True, epoch, False)[0] != "queue":
        return
    if not may_reconsider(service, draft, explicit=False):
        return
    queue = service.runtime.browsing.sends
    scope = (draft["account_id"], draft["character_id"], draft["character_version"])
    timezone = service.runtime.browsing.policy().get("business_timezone", "Asia/Taipei")
    if version < day_window(timezone)["start_at"]:
        try:
            reconsider(service, identity, version)
        except ValueError:
            return
        return
    try:
        with service.store.db as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute(
                "DELETE FROM dm_pending_transfer WHERE draft_id=? AND version=? AND EXISTS "
                "(SELECT 1 FROM dm_drafts WHERE id=? AND status='pending_review' AND updated_at=? AND answer_check=?)",
                (identity, version, identity, version, draft["answer_check"]),
            ).rowcount:
                return
            if not queue.stage(db, "messages", identity, scope, epoch, direct=True):
                raise ValueError("交接冲突")
            route.update(state="queue", reason="已恢复到原发送队列", recovery_seen=True)
            db.execute("UPDATE dm_drafts SET answer_check=? WHERE id=?", (json.dumps(audit, ensure_ascii=False), identity))
    except (ValueError, sqlite3.Error, RuntimeError):
        # The original durable fault remains actionable. No self-rescheduling.
        return
    queue.faults.withdraw(identity, reason="交接已恢复，等待提交回执")
    queue.wake()


def restore_interrupted(service):
    account = service.operations.policy()["account_id"]
    character = service.runtime.character["id"]
    for row in service.store.all(
        "SELECT d.id,d.updated_at FROM dm_pending_transfer t JOIN dm_drafts d ON d.id=t.draft_id "
        "WHERE d.updated_at=t.version AND d.status='pending_review' AND d.account_id=? AND d.character_id=?",
        (account, character),
    ):
        recover_transfer(service, row["id"], row["updated_at"])


def _object(raw):
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def handoff_status(store, row):
    if row["status"] != "pending_review":
        return None
    transfer = _object(row.get("answer_check")).get("dm_delivery_route")
    if (not isinstance(transfer, dict) or transfer.get("version") != row["updated_at"]
            or not transfer.get("state") or not transfer.get("reason")):
        return None
    if transfer["state"] == "queue" and not store.one(
        "SELECT 1 FROM operation_send_queue WHERE channel='messages' AND source_id=? "
        "AND account_id=? AND character_id=? AND character_version=?",
        (str(row["id"]), row["account_id"], row["character_id"], row["character_version"]),
    ):
        return {"state": "withdrawn", "reason": "原发送任务已撤下，未确认送达"}
    return {"state": transfer["state"], "reason": transfer["reason"]}


def _verified_unclassified(service, draft, trigger, check):
    """Positive evidence for a single owner-requested recovery. Never classify a backlog."""
    identity = draft["id"]
    text = draft["text"]
    interaction = check.get("interaction")
    actor = check.get("generation_identity")
    if (not isinstance(interaction, dict) or interaction.get("action") != "reply" or interaction.get("duplicate")
            or not isinstance(actor, dict) or actor.get("character_id") != draft["character_id"]
            or actor.get("character_version") != draft["character_version"]
            or str(actor.get("account_uid") or "") != draft["account_id"]
            or check.get("output", {}).get("visible_utf8_bytes") != len(text.encode("utf-8"))
            or trigger.get("ids") != [draft["source_id"]] or check["reply_incoming_ids"] != trigger["ids"]
            or not check.get("conversation_sha256") or draft.get("proposed_text") or draft.get("proposal_identity")
            or draft.get("message_kind") != "text"):
        return False
    if service.store.one("SELECT 1 FROM operation_image_uploads WHERE channel='messages' AND draft_id=?",
                         (str(identity),)):
        return False
    if draft.get("image_ref"):
        ref = _object(draft["image_ref"])
        if set(ref) != {"job_id"} or not isinstance(ref["job_id"], str):
            return False
        try:
            job = service.runtime.operation_images.status(image_scope("messages", draft), ref["job_id"])
        except (LookupError, ValueError):
            return False
        if job.get("error") or job["status"] not in {"text_only", "gallery", "ready"}:
            return False
    rows = service.store.all(
        "SELECT state,current_output FROM operation_continuations WHERE channel='generation.direct_message' "
        "AND entity_id GLOB ? LIMIT 2", (f"dm:{identity}:*",),
    )
    return (len(rows) == 1 and rows[0]["state"] == "completed"
            and _object(rows[0]["current_output"]).get("spoken_text") == text)


def may_reconsider(service, draft, *, explicit=True):
    if (not draft or draft["status"] != "pending_review" or draft["receipt"]
            or draft["source_kind"] != "message" or not draft.get("account_id")):
        return False
    check = _object(draft["answer_check"])
    trigger = _object(draft["trigger_source"])
    handoff = check.get("dm_delivery_route") or {}
    if (not isinstance(handoff, dict) or not isinstance(check.get("output", {}), dict)
            or not isinstance(check.get("reply_incoming_ids"), list)):
        return False
    if (not trigger.get("automatic_epoch") or trigger.get("reconsidered_at")
            or check.get("output", {}).get("needs_review") or not check.get("reply_incoming_ids")
            or (handoff and handoff.get("state") != "blocked")
            or (not handoff and (not trigger.get("continuous") or draft.get("error")))):
        return False
    current = service.runtime.character
    if (current["id"] != draft["character_id"] or current["version"] < draft["character_version"]
            or service.display_account_id() != draft["account_id"] or not service.policy()["auto_send"]
            or not service._processing_authorized() or service._expired_sharing(draft)):
        return False
    try:
        service.operations.assert_authorized(
            automatic=True, channel="messages", account_id=draft["account_id"], character=current,
        )
    except ValueError:
        return False
    if not handoff and (check.get("private_sharing") or draft.get("meme_id")
            or not draft.get("text") or trigger.get("kind") != "message"
            or draft["source_id"] not in check["reply_incoming_ids"]):
        return False
    identity = draft["id"]
    original = service.store.one("SELECT message_id FROM dm_user_inbox WHERE id=?", (draft["source_id"],))
    if not original or trigger.get("message_id") != original["message_id"]:
        return False
    record = service.store.one(
        "SELECT protected,reason,updated_at FROM operation_draft_dispositions WHERE channel='messages' "
        "AND draft_id=? AND account_id=? AND character_id=? AND retired_at IS NULL",
        (str(identity), draft["account_id"], draft["character_id"]),
    )
    if not record:
        return False
    if record["protected"]:
        if (not explicit or handoff or record["reason"] != "legacy_unclassified"
                or record["updated_at"] != draft["updated_at"]
                or not _verified_unclassified(service, draft, trigger, check)):
            return False
    elif not handoff and draft.get("image_ref"):
        return False
    intent = canonical_intent(draft["platform"], "dm", original["message_id"], draft["character_id"])
    return bool(service.store.one(
        "SELECT 1 FROM dm_actionable_drafts d JOIN dm_user_inbox i ON i.id=d.source_id "
        "WHERE d.id=? AND i.sent_at>=? "
        "AND NOT EXISTS (SELECT 1 FROM dm_reassessment_audit WHERE draft_id=d.id) "
        "AND NOT EXISTS (SELECT 1 FROM dm_draft_coverage k WHERE k.draft_id<>d.id AND k.incoming_id=i.id) "
        "AND NOT EXISTS (SELECT 1 FROM dm_attempts WHERE draft_id=d.id) "
        "AND NOT EXISTS (SELECT 1 FROM account_writes w WHERE w.account_id=d.account_id AND w.intent=?) "
        "AND NOT EXISTS (SELECT 1 FROM operation_write_attempts w WHERE w.account_id=d.account_id "
        "AND w.recipient=d.platform_user_id AND w.channel='messages' AND w.resolved_status IN ('sending','uncertain')) "
        "AND NOT EXISTS (SELECT 1 FROM dm_operator_replies r WHERE r.account_id=d.account_id "
        "AND r.platform=d.platform AND r.platform_user_id=d.platform_user_id AND r.sent_at>=i.sent_at) "
        "AND NOT EXISTS (SELECT 1 FROM dm_drafts other WHERE other.id<>d.id AND other.account_id=d.account_id "
        "AND other.platform=d.platform AND other.platform_user_id=d.platform_user_id "
        "AND (other.status IN ('publishing','publish_uncertain') OR "
        "(other.status='published' AND other.updated_at>=i.sent_at))) "
        "AND NOT EXISTS (SELECT 1 FROM operation_send_queue WHERE channel='messages' AND source_id=?) "
        "AND NOT EXISTS (SELECT 1 FROM dm_incoming_settlements WHERE incoming_id IN "
        "(SELECT incoming_id FROM dm_draft_coverage WHERE draft_id=d.id))",
        (identity, service.store.get(f"message_inbox_cutoff:{draft['account_id']}:{draft['character_id']}", 1e30),
         intent, str(identity)),
    ))


def reconsider(service, identity, updated_at):
    """One explicit recovery event for an audited legacy gap, never a replay of the old body."""
    draft = service.store.one("SELECT * FROM dm_drafts WHERE id=?", (identity,))
    if not may_reconsider(service, draft) or draft["updated_at"] != updated_at or service.queue.full():
        raise ValueError("该稿未获准自动重评")
    trigger = json.loads(draft["trigger_source"])
    policy = service.operations.assert_authorized(
        automatic=True, channel="messages", account_id=draft["account_id"], character=service.runtime.character,
    )
    if draft["character_id"] != policy["character_id"]:
        raise ValueError("原角色已变化")
    require_reply_sources(service.store, draft)
    now = time.time()
    trigger.update(reconsidered_at=now, reconsidered_source_id=draft["source_id"],
                   automatic_epoch=policy["epoch"], continuous=True)
    with service.store.db as db:
        db.execute("BEGIN IMMEDIATE")
        current = service.store.one("SELECT * FROM dm_drafts WHERE id=?", (identity,))
        if current != draft or not may_reconsider(service, current):
            raise ValueError("存在发送、接手或人工处理记录，禁止自动重评")
        db.execute(
            "INSERT INTO dm_reassessment_audit VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (identity, draft["source_id"], draft["character_version"], updated_at, draft["text"] or "",
             draft["trigger_source"], draft["answer_check"], draft["image_ref"], now, policy["character_version"], policy["epoch"]),
        )
        # Keep the original source claims until generation has atomically installed fresh coverage.
        coverage = {"reply_incoming_ids": json.loads(draft["answer_check"])["reply_incoming_ids"]}
        if not db.execute(
            "UPDATE dm_drafts SET status='queued',resume_pending=1,next_attempt_at=0,trigger_source=?,"
            "character_version=?,text='',answer_check=?,model=NULL,generation_continuation_id=NULL,"
            "message_kind='text',meme_id=NULL,image_ref=NULL,video_evidence=NULL,"
            "proposed_text='',proposal_identity=NULL,error=NULL,updated_at=? "
            "WHERE id=? AND status='pending_review' AND updated_at=? AND receipt IS NULL",
            (json.dumps(trigger, ensure_ascii=False), policy["character_version"], json.dumps(coverage),
             now, identity, updated_at),
        ).rowcount:
            raise ValueError("原稿版本已变化")
    service.runtime.browsing.sends.faults.withdraw(identity, reason="已转为重新判断，旧稿不会提交")
    service.authorizations[identity] = policy["epoch"]
    service._schedule(identity, True)
    return {"draft_id": identity}
