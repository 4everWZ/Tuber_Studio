"""L4 operations control, dual-pipeline (Discovery/Inbox), quotas, claims, intents, and recovery routes."""

from __future__ import annotations

import inspect
import time
from typing import Literal

from fastapi import Body, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import Field

from ...core.models import StrictModel
from ...operations import facade as ops_facade
from ...operations.activity import acknowledge_issues, activity, clear_issues, history
from ...operations.channels.mentions import bind_mentions
from ...operations.facade import (
    OperationScheduleCreate,
    OperationScheduleUpdate,
    OperationsFacade,
    approve_follow_draft,
    illustration_for_row,
    list_follow_drafts,
    messages_center_view,
    reject_follow_draft,
)
from ...operations.kernel.draft_governance import (
    DraftChannel,
    DraftDisposition,
    DraftDispositionPage,
    dispositions,
    draft_disposition,
    scoped_draft,
)
from .control_sync import control_dependencies
from .system import ERROR_RESPONSES

DISCOVERY_SETTING_FIELDS = frozenset(
    {
        "sources",
        "keywords",
        "watch_videos",
        "autonomous_topics",
        "discovery_enabled",
        "top_level_enabled",
        "top_level_auto_publish",
        "reply_enabled",
        "reply_auto_publish",
        "comment_like_enabled",
        "comment_like_auto_publish",
        "comment_dislike_enabled",
        "comment_dislike_auto_publish",
        "video_like_enabled",
        "video_like_auto_publish",
        "dynamic_like_enabled",
        "dynamic_like_auto_publish",
        "video_fav_enabled",
        "video_fav_auto_publish",
        "video_coin_enabled",
        "video_coin_auto_publish",
        "daily_coin_limit",
        "follow_draft_enabled",
        "follow_feed_enabled",
        "max_replies_per_video",
        "daily_watch_limit",
        "business_timezone",
        "auto_downgrade_on_error",
        "frame_sampling",
        "workers",
        "candidate_limit",
        "max_search_terms",
        "max_pages",
        "max_reads",
        "max_model_calls",
        "max_input_tokens",
        "max_output_tokens",
        "decision_max_tokens",
        "deadline_seconds",
        "interval_seconds",
        "read_retries",
        "max_takeovers",
        "max_per_hour",
        "max_per_day",
        "top_level_limit",
        "recent_sample_limit",
        "exclude_words",
        "allowed_author_uids",
        "excluded_author_uids",
        "allowed_categories",
        "min_duration_seconds",
        "max_duration_seconds",
        "published_after",
        "published_before",
        "languages",
        "report_enabled",
        "trusted_uids",
        "social_graph_sync_enabled",
        "follow_draft_enabled",
        "like_feed_enabled",
        "system_notice_enabled",
        "follower_feed_enabled",
        "follow_feed_enabled",
        "work_milestone_enabled",
        "activity_routing",
        "audience_self_forget_enabled",
    }
)

INBOX_SETTING_FIELDS = frozenset(
    {
        "inbox_enabled",
        "mentions_enabled",
        "replies_enabled",
        "mention_reply_enabled",
        "owner_mention_auto_publish",
        "notification_interval_seconds",
        "max_per_hour",
        "max_per_day",
        "recipient_cooldown_seconds",
        "min_comment_interval_seconds",
        "min_reaction_interval_seconds",
        "direct_quota_reserve",
        "trusted_uids",
        "social_graph_sync_enabled",
        "follow_draft_enabled",
        "like_feed_enabled",
        "system_notice_enabled",
        "follower_feed_enabled",
        "follow_feed_enabled",
        "work_milestone_enabled",
        "activity_routing",
        "audience_self_forget_enabled",
    }
)

class IssueObservation(StrictModel):
    id: str = Field(min_length=1, max_length=200)
    updated_at: float = Field(ge=0, allow_inf_nan=False)
    occurrences: int = Field(ge=1, strict=True)


class PipelineToggle(StrictModel):
    enabled: bool = Field(strict=True)


class QuotaControlPatch(StrictModel):
    direct_quota_reserve: int | None = Field(default=None, ge=0, strict=True)
    max_per_hour: int | None = Field(default=None, ge=0, strict=True)
    max_per_day: int | None = Field(default=None, ge=0, strict=True)
    recipient_cooldown_seconds: int | None = Field(default=None, ge=0, le=86400, strict=True)
    min_comment_interval_seconds: int | None = Field(default=None, ge=0, le=3600, strict=True)
    min_reaction_interval_seconds: int | None = Field(default=None, ge=0, le=600, strict=True)


def _quota_status_snapshot(browsing) -> dict:
    control = browsing.operations.policy()
    account_id = browsing.account or control["account_id"]
    limits = browsing.operations.account_limits()
    max_hour = limits.get("max_per_hour", control["max_per_hour"])
    max_day = limits.get("max_per_day", control["max_per_day"])
    reserve = int(control.get("direct_quota_reserve", 2) or 0)
    now = time.time()
    writes = browsing.sends._account_non_reaction_writes(account_id, now) if account_id else []
    in_flight_older_hour = sum(
        w["resolved_status"] == "sending" and w["started_at"] <= now - 3600 for w in writes
    )
    in_flight_older_day = sum(
        w["resolved_status"] == "sending" and w["started_at"] <= now - 86400 for w in writes
    )
    used_hour = sum(w["started_at"] > now - 3600 for w in writes) + in_flight_older_hour
    used_day = sum(w["started_at"] > now - 86400 for w in writes) + in_flight_older_day
    remaining_hour = max(0, max_hour - used_hour) if max_hour else None
    remaining_day = max(0, max_day - used_day) if max_day else None
    deferral = browsing.sends.direct_reserve_block(account_id, now=now, writes=writes) if account_id else None
    return {
        "account_id": account_id,
        "direct_quota_reserve": reserve,
        "max_per_hour": max_hour,
        "max_per_day": max_day,
        "recipient_cooldown_seconds": control["recipient_cooldown_seconds"],
        "min_comment_interval_seconds": control["min_comment_interval_seconds"],
        "min_reaction_interval_seconds": control["min_reaction_interval_seconds"],
        "used_per_hour": used_hour,
        "used_per_day": used_day,
        "remaining_per_hour": remaining_hour,
        "remaining_per_day": remaining_day,
        "discovery_deferred": deferral is not None,
        "discovery_deferral_reason": str(deferral) if deferral is not None else None,
        "discovery_retry_at": deferral.next_at if deferral is not None else None,
    }


def _operations_facade_for(browsing, *, messages=None) -> OperationsFacade:
    factory = getattr(ops_facade, "operations_facade", None)
    if callable(factory) and getattr(browsing, "runtime", None) is not None:
        return factory(browsing.runtime)
    return OperationsFacade(browsing.store, browsing, messages=messages)


def _overrides_payload(browsing, *, messages=None) -> dict:
    facade = _operations_facade_for(browsing, messages=messages)
    fn = getattr(facade, "active_overrides", None)
    if callable(fn):
        return fn()
    return {
        "active": False,
        "scope": None,
        "schedule_id": None,
        "overrides": {},
        "flat_overrides": {},
        "count": 0,
        "updated_at": None,
    }


def _enrich_automation_status(browsing, data: dict, *, messages=None) -> dict:
    account_id = data.get("account_id")
    data["visibility_risk"] = browsing.sends.visibility_risk_status(account_id)
    data["active_overrides"] = _overrides_payload(browsing, messages=messages)
    return data


async def _call_with_optional_scope(fn, payload, *, scope: str | None = None):
    if scope is not None and "scope" in inspect.signature(fn).parameters:
        return await fn(payload, scope=scope)
    if "scope" in inspect.signature(fn).parameters:
        return await fn(payload, scope=scope)
    return await fn(payload)


async def _sync_quota_limits(facade, payload: dict, *, scope: str | None = None) -> None:
    quota_patch = {k: payload[k] for k in ("max_per_hour", "max_per_day") if k in payload}
    if not quota_patch:
        return
    if "scope" in inspect.signature(facade.configure_control).parameters:
        await facade.configure_control(quota_patch, scope=scope)
    else:
        await facade.configure_control(quota_patch)


def _open_browsing_adapter(browsing, account=None):
    adapter = getattr(browsing, "adapter", None)
    if adapter is not None and not bool(getattr(getattr(adapter, "client", None), "is_closed", False)):
        return adapter
    acct = (
        account
        if account is not None
        else getattr(browsing, "bilibili_account", None)
        or getattr(getattr(browsing, "runtime", None), "account", None)
    )
    acct_adapter = getattr(acct, "adapter", None) if acct is not None else None
    if acct_adapter is not None and not bool(getattr(getattr(acct_adapter, "client", None), "is_closed", False)):
        return acct_adapter
    return adapter if adapter is not None else acct_adapter


def register_browsing_routes(app, browsing, require_admin, *, messages=None, account=None) -> None:
    """Register `/api/v1/operations/*` autonomous control, Discovery, Inbox, quotas, claims, and activity routes."""
    deps = [Depends(require_admin)]
    prefix = "/api/v1/operations"
    message_service = messages if messages is not None else getattr(browsing, "messages", None)

    @app.get(prefix + "/automation", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_status():
        return _enrich_automation_status(browsing, browsing.status(), messages=message_service)

    @app.put(prefix + "/automation/settings", dependencies=control_dependencies(deps, getattr(browsing, 'runtime', None), "operations"), responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_settings(
        data: dict = Body(...),
        scope: Literal["persistent", "session"] | None = Query(default=None),
    ):
        payload = dict(data)
        payload.pop("active_overrides", None)
        if set(payload) == {"discovery_source"}:
            res = await browsing.discovery.configure_source(payload["discovery_source"])
            return _enrich_automation_status(browsing, res, messages=message_service)
        if "mode" in payload:
            res = await browsing.discovery.configure_source(payload)
            return _enrich_automation_status(browsing, res, messages=message_service)
        facade = _operations_facade_for(browsing, messages=message_service)
        res = await _call_with_optional_scope(facade.configure_discovery, payload, scope=scope)
        await _sync_quota_limits(facade, payload, scope=scope)
        if {"max_per_hour", "max_per_day"} & payload.keys():
            res = browsing.status()
        return _enrich_automation_status(browsing, res, messages=message_service)

    @app.post(prefix + "/automation/preflight", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_preflight(data: dict = Body(default={})):
        return await browsing.preflight(for_automation=bool(data.get("for_automation", True)))

    @app.post(prefix + "/automation/enable", dependencies=control_dependencies(deps, getattr(browsing, 'runtime', None), "operations"), responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_enable(data: dict = Body(...)):
        if set(data) != {"enabled"}:
            raise ValueError("只接受enabled字段")
        return await browsing.set_enabled(data["enabled"])

    @app.post(prefix + "/automation/review", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_review(data: dict = Body(default={})):
        if set(data) - {"resume_session_id"}:
            raise ValueError("未知review字段")
        if "resume_session_id" in data and (
            not isinstance(data["resume_session_id"], str) or not 1 <= len(data["resume_session_id"]) <= 100
        ):
            raise ValueError("需要原review会话ID")
        return await browsing.start_review_session(**data)

    @app.post(prefix + "/automation/round", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_round(data: dict = Body(default={})):
        if set(data) - {"preview", "video"} or data.get("preview", True) is not True:
            raise ValueError("手工入口只允许只读预览")
        return await browsing.run(preview=True, video=data.get("video"))

    @app.post(prefix + "/automation/stop", dependencies=control_dependencies(deps, getattr(browsing, 'runtime', None), "operations"), responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_stop(data: dict = Body(default={})):
        if set(data) - {"emergency"} or type(data.get("emergency", False)) is not bool:
            raise ValueError("emergency须为布尔值")
        res = await browsing.stop(emergency=data.get("emergency", False))
        return _enrich_automation_status(browsing, res, messages=message_service)

    @app.post(prefix + "/automation/reset-stop", dependencies=control_dependencies(deps, getattr(browsing, 'runtime', None), "operations"), responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_reset_stop():
        if browsing.operations.draining:
            raise ValueError("当前停运尚未收齐任务")
        browsing.operations.configure({"emergency": False})
        return _enrich_automation_status(browsing, browsing.status(), messages=message_service)

    @app.get(prefix + "/automation/schedules", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_schedules():
        return {
            "items": browsing.schedules.list(),
            "active_schedule": browsing.schedules.active(),
        }

    @app.post(prefix + "/automation/schedules", dependencies=control_dependencies(deps, getattr(browsing, 'runtime', None), "operations", scope="schedule"), responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_schedule_create(body: OperationScheduleCreate):
        schedule = await browsing.schedules.create(body)
        return {
            "schedule": schedule,
            "status": _enrich_automation_status(browsing, browsing.status(), messages=message_service),
        }

    @app.patch(
        prefix + "/automation/schedules/{schedule_id}",
        dependencies=control_dependencies(deps, getattr(browsing, 'runtime', None), "operations", scope="schedule"),
        responses=ERROR_RESPONSES,
        tags=["operations"],
    )
    async def automation_schedule_update(schedule_id: str, body: OperationScheduleUpdate):
        schedule = await browsing.schedules.update(schedule_id, body)
        return {
            "schedule": schedule,
            "status": _enrich_automation_status(browsing, browsing.status(), messages=message_service),
        }

    @app.post(
        prefix + "/automation/schedules/{schedule_id}/closeouts/{run_id}/prepare-video",
        dependencies=deps,
        responses=ERROR_RESPONSES,
        tags=["operations"],
    )
    async def automation_schedule_prepare_video(schedule_id: str, run_id: str, automatic: bool = False):
        return {"run": browsing.schedules.closeouts.request_video(schedule_id, run_id, automatic=automatic)}

    @app.delete(
        prefix + "/automation/schedules/{schedule_id}",
        dependencies=control_dependencies(deps, getattr(browsing, 'runtime', None), "operations", scope="schedule"),
        responses=ERROR_RESPONSES,
        tags=["operations"],
    )
    async def automation_schedule_delete(schedule_id: str):
        deleted = await browsing.schedules.delete(schedule_id)
        return {
            "deleted": deleted["id"],
            "status": _enrich_automation_status(browsing, browsing.status(), messages=message_service),
        }

    @app.get(prefix + "/discovery", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_discovery():
        await browsing.discovery.restore_history_scope()
        return browsing.discovery.status() | {"active_overrides": _overrides_payload(browsing, messages=message_service)}

    @app.get(prefix + "/discovery/records", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_discovery_records(recent: bool = False):
        return browsing.discovery.records(recent=recent)

    @app.get(prefix + "/discovery/history", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_discovery_history(
        day: str | None = None,
        page: int = Query(1, ge=1),
        page_size: int = Query(10, ge=1, le=50),
    ):
        await browsing.discovery.restore_history_scope()
        return history(
            browsing,
            day=day,
            page=page,
            page_size=page_size,
            visible_since=browsing.store.get("browsing_history_visible_since", 0),
        )

    @app.post(prefix + "/discovery/enable", dependencies=control_dependencies(deps, getattr(browsing, 'runtime', None), "operations"), responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_discovery_enable(data: dict = Body(...)):
        if "enabled" not in data or set(data) - {"enabled"} or type(data["enabled"]) is not bool:
            raise ValueError("enabled须为布尔值且不允许额外字段")
        return await browsing.set_discovery_enabled(data["enabled"])

    @app.put(prefix + "/discovery/settings", dependencies=control_dependencies(deps, getattr(browsing, 'runtime', None), "operations"), responses=ERROR_RESPONSES, tags=["operations"])
    async def configure_discovery_settings(
        data: dict = Body(...),
        scope: Literal["persistent", "session"] | None = Query(default=None),
    ):
        if not data:
            raise ValueError("请提供至少一项探索管道设置")
        payload = dict(data)
        payload.pop("active_overrides", None)
        if set(payload) == {"discovery_source"}:
            res = await browsing.discovery.configure_source(payload["discovery_source"])
            return res | {"active_overrides": _overrides_payload(browsing, messages=message_service)}
        if "mode" in payload:
            res = await browsing.discovery.configure_source(payload)
            return res | {"active_overrides": _overrides_payload(browsing, messages=message_service)}
        if unknown := set(payload) - DISCOVERY_SETTING_FIELDS:
            raise ValueError("未知探索管道设置字段: " + ", ".join(sorted(unknown)))
        facade = _operations_facade_for(browsing, messages=message_service)
        await _call_with_optional_scope(facade.configure_discovery, payload, scope=scope)
        await _sync_quota_limits(facade, payload, scope=scope)
        return browsing.discovery.status() | {"active_overrides": _overrides_payload(browsing, messages=message_service)}

    @app.get(prefix + "/inbox", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_inbox():
        return browsing.inbox() | {"active_overrides": _overrides_payload(browsing, messages=message_service)}

    @app.post(prefix + "/inbox/enable", dependencies=control_dependencies(deps, getattr(browsing, 'runtime', None), "operations"), responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_inbox_enable(data: dict = Body(...)):
        if "enabled" not in data or set(data) - {"enabled"} or type(data["enabled"]) is not bool:
            raise ValueError("enabled须为布尔值且不允许额外字段")
        return await browsing.set_inbox_enabled(data["enabled"])

    @app.put(prefix + "/inbox/settings", dependencies=control_dependencies(deps, getattr(browsing, 'runtime', None), "operations"), responses=ERROR_RESPONSES, tags=["operations"])
    async def configure_inbox_settings(
        data: dict = Body(...),
        scope: Literal["persistent", "session"] | None = Query(default=None),
    ):
        if not data:
            raise ValueError("请提供至少一项私信与互动设置")
        if unknown := set(data) - INBOX_SETTING_FIELDS - {"messages", "active_overrides"}:
            raise ValueError("未知私信与互动设置字段: " + ", ".join(sorted(unknown)))
        patch = dict(data)
        patch.pop("active_overrides", None)
        dm_patch = patch.pop("messages", None)
        facade = _operations_facade_for(browsing, messages=message_service)
        if patch:
            await _call_with_optional_scope(facade.configure_inbox, patch, scope=scope)
            await _sync_quota_limits(facade, patch, scope=scope)
        if dm_patch is not None:
            if message_service is None:
                raise ValueError("当前未挂载私信通道")
            if not isinstance(dm_patch, dict):
                raise ValueError("messages 设置必须为对象")
            if hasattr(facade, "configure_messages") and "scope" in inspect.signature(facade.configure_messages).parameters:
                await facade.configure_messages(dm_patch, scope=scope)
            else:
                await message_service.configure(dm_patch)
        return (
            browsing.inbox_status()
            | ({"messages": message_service.policy()} if message_service else {})
            | {"active_overrides": _overrides_payload(browsing, messages=message_service)}
        )

    @app.get(prefix + "/control/quotas", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def get_control_quotas():
        return _quota_status_snapshot(browsing) | {"active_overrides": _overrides_payload(browsing, messages=message_service)}

    @app.put(prefix + "/control/quotas", dependencies=control_dependencies(deps, getattr(browsing, 'runtime', None), "operations"), responses=ERROR_RESPONSES, tags=["operations"])
    async def update_control_quotas(
        body: QuotaControlPatch,
        scope: Literal["persistent", "session"] | None = Query(default=None),
    ):
        patch = body.model_dump(exclude_none=True)
        if not patch:
            raise ValueError("请提供至少一项配额控制字段")
        facade = _operations_facade_for(browsing, messages=message_service)
        if "scope" in inspect.signature(facade.configure_control).parameters:
            await facade.configure_control(patch, scope=scope)
        else:
            browsing.operations.configure(
                patch,
                account_id=browsing.account,
                character=browsing.runtime.character,
            )
            browsing.changed.set()
            browsing.interactions_changed.set()
            browsing.sends.changed.set()
        return _quota_status_snapshot(browsing) | {"active_overrides": _overrides_payload(browsing, messages=message_service)}

    @app.get(prefix + "/claims", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_claims():
        return {"items": browsing.operations.claims.list_claims()}

    @app.get(prefix + "/activity", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_activity(
        day: str | None = None,
        kind: str = "all",
        comment_filter: Literal["all", "read", "replied", "pending_review"] = "all",
        source: Literal["all", "discovery", "inbox", "manual"] = "all",
        page: int = Query(1, ge=1),
        page_size: int = Query(10, ge=1, le=50),
        round_id: str | None = Query(None, max_length=128),
    ):
        await browsing.discovery.restore_history_scope()
        return activity(
            browsing,
            day=day,
            kind=kind,
            comment_filter=comment_filter,
            source=source,
            page=page,
            page_size=page_size,
            round_id=round_id,
            visible_since=browsing.store.get("browsing_history_visible_since", 0),
        )

    @app.post(prefix + "/issues/clear", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_issues_clear():
        return clear_issues(browsing)

    @app.post(prefix + "/issues/acknowledge", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_issues_acknowledge(observations: list[IssueObservation] = Body(min_length=1, max_length=100)):
        return acknowledge_issues(browsing, [item.model_dump() for item in observations])

    @app.get(prefix + "/tasks", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_tasks(
        status: str | None = None,
        round_id: str | None = None,
        task_id: str | None = None,
    ):
        return browsing.tasks(status, round_id=round_id, task_id=task_id)

    @app.post(prefix + "/tasks/{identity}/reread", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_task_reread(identity: str):
        return await browsing.reread(identity)

    @app.get(prefix + "/rounds", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_rounds():
        return browsing.rounds()

    @app.get(prefix + "/intents", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_intents():
        return browsing.intents()

    @app.post(prefix + "/intents/batch-reject", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_intents_batch_reject(data: dict = Body(default={})):
        if set(data) - {"ids", "errored_only"}:
            raise ValueError("未知意图批量拒绝字段")
        ids = data.get("ids")
        errored_only = bool(data.get("errored_only"))
        if ids is None:
            if not errored_only:
                raise ValueError("请指定要拒绝的意图 ID 或勾选 errored_only")
            from ...operations.discovery.history import errored_review_intent_ids

            ids = errored_review_intent_ids(browsing)
        elif not isinstance(ids, list) or any(not isinstance(item, str) or not item for item in ids):
            raise ValueError("意图 ID 须为非空字符串列表")
        results = []
        for identity in dict.fromkeys(ids):
            try:
                browsing.review(identity, "reject")
                results.append({"id": identity, "status": "rejected"})
            except Exception as exc:
                results.append({"id": identity, "status": "failed", "error": str(exc)})
        return {"items": results}

    @app.post(prefix + "/intents/{identity}/review", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_intent_review(identity: str, data: dict = Body(...)):
        if set(data) - {"action", "text", "image_ref", "updated_at", "expected_image", "mentions"}:
            raise ValueError("未知审核字段")
        options = {key: data[key] for key in ("image_ref", "updated_at", "expected_image") if key in data}
        if "mentions" in data:
            row = browsing.repo.decode(browsing.store.one("SELECT * FROM browsing_intents WHERE id=?", (identity,)))
            if not row or data.get("updated_at") != row["updated_at"]:
                raise ValueError("候选已变化，请刷新正文和提及")
            target = row["target"]
            mentions, pending = await bind_mentions(
                _open_browsing_adapter(browsing, account),
                data.get("text", row["text"]),
                data["mentions"],
                [{"uid": target.get("recipient"), "name": target.get("recipient_name")}],
            )
            options["mention_selection"] = {"mentions": mentions, "pending_mentions": pending}
        return browsing.review(identity, data.get("action"), data.get("text"), **options)

    @app.post(prefix + "/intents/{identity}/publish", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def automation_intent_publish(identity: str):
        return await browsing.publish(identity)

    @app.post(
        prefix + "/intents/{identity}/verify-visibility",
        dependencies=deps,
        responses=ERROR_RESPONSES,
        tags=["operations"],
    )
    async def automation_intent_verify_visibility(identity: str):
        return await browsing.publication.verify_intent_visibility(identity)


def register_operations_routes(
    app, runtime, store, account, comments, browsing, dynamics, messages, require_admin
) -> None:
    """Register `/api/v1/operations/*` browsing controls, illustrations, and continuation recovery routes."""
    register_browsing_routes(app, browsing, require_admin, messages=messages, account=account)
    deps = [Depends(require_admin)]
    prefix = "/api/v1/operations"
    channels = {"comments": comments, "messages": messages, "dynamics": dynamics, "browsing": browsing}

    @app.get(prefix + "/draft-dispositions", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def draft_dispositions(before: int | None = Query(default=None, ge=1),
                                 limit: int = Query(default=50, ge=1, le=200)) -> DraftDispositionPage:
        return dispositions(store, account.display_account_id() or "", runtime.character["id"], before=before, limit=limit)

    @app.get(prefix + "/draft-dispositions/{channel}/{identity}", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def draft_disposition_detail(channel: DraftChannel, identity: str) -> DraftDisposition | None:
        return draft_disposition(store, account.display_account_id() or "", runtime.character["id"], channel, identity)

    @app.get(prefix + "/dynamics/posts/{post_id}", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def dynamic_draft_detail(post_id: int):
        row = scoped_draft(store, account.display_account_id(), runtime.character["id"], "dynamics", post_id)
        if not row:
            raise HTTPException(404)
        return dynamics._post_view(row)

    @app.get(prefix + "/messages/drafts/{identity}", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def message_draft_detail(identity: int):
        row = scoped_draft(store, account.display_account_id(), runtime.character["id"], "messages", identity)
        if not row:
            raise HTTPException(404)
        return messages._draft_view(row)

    @app.get(
        prefix + "/illustrations/{channel}/{identity}/{artifact_id}",
        dependencies=deps,
        responses=ERROR_RESPONSES,
        tags=["operations"],
    )
    async def illustration(
        channel: Literal["comments", "browsing", "dynamics", "messages"], identity: str, artifact_id: str
    ):
        if channel == "comments":
            row = comments._draft_source(identity)
        elif channel == "browsing":
            row = browsing.repo.decode(store.one("SELECT * FROM browsing_intents WHERE id=?", (identity,)))
        elif channel == "messages":
            row = store.one("SELECT * FROM dm_drafts WHERE id=?", (identity,))
        else:
            row = store.one("SELECT * FROM dynamic_posts WHERE id=?", (identity,))
        if not row or row["account_id"] != account.display_account_id():
            raise HTTPException(404)
        image = illustration_for_row(comments.runtime, comments.memes, channel, row, artifact_id=artifact_id)
        if not image:
            raise HTTPException(404)
        return Response(image["content"], media_type=image["mime_type"], headers={"Cache-Control": "private, no-store"})

    @app.get(prefix + "/recovery-policy", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def recovery_policy():
        return {"max_recoveries": runtime.operations.policy()["max_recoveries"]}

    @app.put(prefix + "/recovery-policy", dependencies=deps, responses=ERROR_RESPONSES, tags=["operations"])
    async def configure_recovery_policy(data: dict = Body(...)):
        if set(data) != {"max_recoveries"} or type(data["max_recoveries"]) is not int:
            raise ValueError("只接受整数max_recoveries")
        value = runtime.operations.configure(data)
        return {"max_recoveries": value["max_recoveries"]}

    @app.post(
        prefix + "/continuations/{channel}/{local_id}/resume",
        dependencies=deps,
        responses=ERROR_RESPONSES,
        tags=["operations"],
    )
    async def resume_continuation(
        channel: Literal["comments", "messages", "dynamics", "browsing"],
        local_id: str,
        data: dict = Body(...),
    ):
        if (
            set(data) != {"continuation_id"}
            or not isinstance(data["continuation_id"], str)
            or len(data["continuation_id"]) > 100
        ):
            raise ValueError("需要当前来源的continuation_id")
        service = channels[channel]
        handler = getattr(service, "resume_continuation", None)
        if handler is None:
            raise ValueError("该渠道尚无恢复任务入口")
        return await handler(local_id, data["continuation_id"])

    @app.get(
        prefix + "/messages-center",
        dependencies=deps,
        responses=ERROR_RESPONSES,
        tags=["operations"],
    )
    async def operations_messages_center(
        kind: str = "all",
        tier: str | None = None,
        page: int = Query(1, ge=1),
        page_size: int = Query(30, ge=1, le=100),
        sync: bool = False,
    ):
        if sync and hasattr(browsing, "inbox_runner"):
            await browsing.inbox_runner.activity_feed.sync_once()
        return messages_center_view(
            browsing,
            kind=kind,
            tier=tier,
            page=page,
            page_size=page_size,
        )

    @app.get(
        "/api/v1/account/stats",
        dependencies=deps,
        responses=ERROR_RESPONSES,
        tags=["account"],
    )
    async def account_stats_route(refresh: bool = False):
        return await runtime.account_stats.query(force_refresh=refresh)

    @app.get(
        prefix + "/follow-drafts",
        dependencies=deps,
        responses=ERROR_RESPONSES,
        tags=["operations"],
    )
    async def operations_follow_drafts(
        status: str | None = None,
        limit: int = Query(50, ge=1, le=200),
    ):
        acct = account.display_account_id() or None
        return {
            "account_id": acct or "",
            "items": list_follow_drafts(store, account_id=acct, status=status, limit=limit),
        }

    @app.post(
        prefix + "/follow-drafts/{draft_id}/approve",
        dependencies=deps,
        responses=ERROR_RESPONSES,
        tags=["operations"],
    )
    async def operations_approve_follow_draft(draft_id: int):
        acct = account.display_account_id() or None
        updated = await approve_follow_draft(
            store,
            draft_id,
            account_id=acct,
            adapter=_open_browsing_adapter(browsing, account),
            operations=runtime.operations,
            social_graph=getattr(runtime, "social_graph", None),
        )
        return {"draft": updated}

    @app.post(
        prefix + "/follow-drafts/{draft_id}/reject",
        dependencies=deps,
        responses=ERROR_RESPONSES,
        tags=["operations"],
    )
    async def operations_reject_follow_draft(draft_id: int, data: dict = Body(default={})):
        if set(data) - {"reason"}:
            raise ValueError("未知拒绝关注草稿字段")
        acct = account.display_account_id() or None
        updated = reject_follow_draft(
            store,
            draft_id,
            account_id=acct,
            reason=str(data.get("reason") or ""),
        )
        return {"draft": updated}
