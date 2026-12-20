"""L4 observation & dual-track digest routes (`/api/v1/agent/observations*`, `/api/v1/agent/digest*`)."""

from __future__ import annotations

import re
from typing import Any, Literal

from fastapi import Depends, HTTPException, Query, Response
from pydantic import Field

from ...agent.heartbeat.digest import get_daily_digest, list_daily_digest_history
from ...agent.heartbeat.observation_hook import collect_and_record_observations
from ...agent.observations.operator_drop import OperatorDropPlugin
from ...agent.skills.remotion_assets import PublicSourceKind, PublicSourceRef
from ...agent.skills.remotion_video import PlanVideoScriptArgs
from ...core.image_plugins import IMAGE_REVIEW_CRITERIA, ImageTrialReview
from ...core.models import StrictModel
from ...core.observations import (
    DESKTOP_PERCEPTION,
    ObservationContext,
    ObservationKind,
    is_desktop_observation,
)
from ...operations.facade import promote_observation_to_dynamic_draft
from ...persona.memory.observations import ObservationLedger, observation_policy
from .desktop_perception import current_desktop_scope, register_desktop_perception_route
from .system import ERROR_RESPONSES

__all__ = ["register_observation_routes"]

_DAY_KEY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_BVID_RE = re.compile(r"^BV[0-9A-Za-z]{10}$")


class ImageTrialVerdict(ImageTrialReview):
    matches: bool
    observed_at: float


class ImageTrialItem(StrictModel):
    artifact_id: str
    created_at: float
    preview_url: str
    prior_artifact_id: str | None
    review: ImageTrialVerdict | None


class ImageTrialList(StrictModel):
    criteria: list[dict[str, str]]
    items: list[ImageTrialItem]


class ObservationDropBody(StrictModel):
    """Payload for dropping an operator note or public URL into ObservationLedger."""

    title: str = Field(min_length=1, max_length=120)
    plain_fact: str = Field(min_length=1, max_length=600)
    url: str | None = Field(default=None, max_length=2048)
    scope: Literal["owner", "public"] = "owner"
    tags: list[str] = Field(default_factory=list, max_length=8)
    self_relevance: float = Field(default=0.85, ge=0.0, le=1.0)
    surface_policy: Literal["silent_store", "digest_only", "proactive_eligible"] = "digest_only"


class PromoteObservationBody(StrictModel):
    """Payload selecting a public observation item to promote into dynamic/video draft."""

    observation_id: str = Field(min_length=1, max_length=160)
    source_kind: Literal["auto", "observation"] = "auto"


def _resolve_scope(runtime: Any, store: Any, browsing: Any) -> tuple[str, str]:
    char_obj = getattr(runtime, "character", None) or store.character()
    char_id = str(char_obj.get("id") or "")
    acct_id = str(getattr(getattr(runtime, "account", None), "display_account_id", lambda: "")() or "")
    if not acct_id and browsing is not None and getattr(browsing, "discovery", None) is not None:
        try:
            acct_id = str(browsing.discovery.history_scope()[0] or "")
        except Exception:
            acct_id = ""
    if not acct_id:
        hb = getattr(runtime, "heartbeat", None)
        snap = getattr(hb, "_last_snapshot", None) if hb is not None else None
        if isinstance(snap, dict):
            acct_id = str(snap.get("account_id") or "")
    return char_id, acct_id


def _resolve_ledger(runtime: Any, store: Any) -> ObservationLedger:
    ledger = getattr(runtime, "observation_ledger", None)
    if ledger is not None:
        return ledger
    ledger = ObservationLedger(store)
    runtime.observation_ledger = ledger
    return ledger


def _validate_day_key(day_key: str) -> str:
    cleaned = str(day_key or "").strip()
    if not _DAY_KEY_RE.fullmatch(cleaned):
        raise HTTPException(400, "day_key 格式须为 YYYY-MM-DD")
    return cleaned


def register_observation_routes(app, runtime, store, browsing, dynamics, require_admin) -> None:
    """Register `/api/v1/agent/observations*` and `/api/v1/agent/digest*` routes onto FastAPI."""
    deps = [Depends(require_admin)]
    prefix = "/api/v1/agent"
    register_desktop_perception_route(app, runtime, store, require_admin)

    @app.post(prefix + "/observations/campaigns/{identity}/reconcile", dependencies=deps,
              responses=ERROR_RESPONSES, tags=["agent"])
    async def reconcile_campaign(identity: str):
        await runtime.campaigns.reconcile(identity)
        return {"items": runtime.campaigns.rows()}

    image_trials = prefix + "/observations/image-trials"

    def trial_context() -> ObservationContext | None:
        scope = current_desktop_scope(runtime, store)
        policy = observation_policy(store)
        registry = runtime.plugins.get_registry("observation")
        if (not scope or not policy.enabled or not policy.system_evolution_enabled
                or registry is None
                or not any("image_trials" in plugin.meta.capabilities for plugin in registry.enabled_plugins())):
            return None
        return ObservationContext(character_id=scope[0], account_id=scope[1])

    @app.get(image_trials, dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def list_image_trials(response: Response) -> ImageTrialList:
        response.headers["Cache-Control"] = "private, no-store"
        ctx = trial_context()
        items = runtime.operation_images.trials.items(ctx) if ctx else []
        return ImageTrialList(
            criteria=[{"id": key, "label": label} for key, label in IMAGE_REVIEW_CRITERIA.items()],
            items=[ImageTrialItem(
                **item, preview_url=f"{image_trials}/{item['artifact_id']}/preview",
            ) for item in items],
        )

    @app.get(
        image_trials + "/{artifact_id}/preview", dependencies=deps, tags=["agent"], response_class=Response,
        responses={**ERROR_RESPONSES, 200: {"content": {"image/png": {}}}},
    )
    async def preview_image_trial(artifact_id: str) -> Response:
        ctx = trial_context()
        png = runtime.operation_images.trials.preview(ctx, artifact_id) if ctx else None
        if png is None:
            raise HTTPException(404, "找不到可核验的配图")
        return Response(png, media_type="image/png", headers={"Cache-Control": "private, no-store"})

    @app.put(image_trials + "/{artifact_id}/review", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def review_image_trial(artifact_id: str, review: ImageTrialReview, response: Response) -> ImageTrialList:
        ctx = trial_context()
        if not ctx or not runtime.operation_images.trials.review(ctx, artifact_id, review):
            raise HTTPException(404, "找不到可核验的配图")
        return await list_image_trials(response)

    @app.get(prefix + "/observations", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def list_observations(
        scope: Literal["public", "owner"] | None = Query(default=None),
        kind: ObservationKind | None = Query(default=None),
        source_plugin_id: str | None = Query(default=None, max_length=48),
        limit: int = Query(default=50, ge=1, le=200),
    ):
        char_id, acct_id = _resolve_scope(runtime, store, browsing)
        ledger = _resolve_ledger(runtime, store)
        desktop_selected = kind == DESKTOP_PERCEPTION or source_plugin_id == DESKTOP_PERCEPTION
        selected_kind = kind or (DESKTOP_PERCEPTION if desktop_selected else None)
        fetch_limit = 500 if source_plugin_id and not desktop_selected else limit
        rows = ledger.query_owner(
            character_id=char_id,
            account_id=acct_id,
            include_fictional=False,
            kinds=[selected_kind] if selected_kind is not None else None,
            scope=scope,
            include_desktop=(
                desktop_selected
                and scope != "public"
                and kind in {None, DESKTOP_PERCEPTION}
                and source_plugin_id in {None, DESKTOP_PERCEPTION}
                and current_desktop_scope(runtime, store) == (char_id, acct_id)
            ),
            limit=fetch_limit,
        )
        if source_plugin_id:
            rows = [row for row in rows if row.get("source_plugin_id") == source_plugin_id][:limit]
        return {
            "items": rows,
            "count": len(rows),
            "policy": observation_policy(store).model_dump(),
        }

    @app.post(prefix + "/observations/drop", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def drop_observation(body: ObservationDropBody):
        char_id, acct_id = _resolve_scope(runtime, store, browsing)
        ledger = _resolve_ledger(runtime, store)
        try:
            outcome = OperatorDropPlugin.ingest_drop(
                ledger,
                title=body.title,
                plain_fact=body.plain_fact,
                url=body.url,
                scope=body.scope,
                character_id=char_id,
                account_id=acct_id,
                tags=body.tags,
                self_relevance=body.self_relevance,
                surface_policy=body.surface_policy,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return outcome

    @app.post(prefix + "/observations/collect", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def collect_observations_now():
        char_id, acct_id = _resolve_scope(runtime, store, browsing)
        ledger = _resolve_ledger(runtime, store)
        result = await collect_and_record_observations(
            runtime,
            ledger,
            account_id=acct_id,
            character_id=char_id,
        )
        proactive_items = [
            item.model_dump() if hasattr(item, "model_dump") else dict(item)
            for item in (result.get("proactive") or ())
        ]
        recorded = result.get("recorded") or []
        return {
            "ok": True,
            "enabled": bool(result.get("enabled", True)),
            "collected_count": len(result.get("items") or ()),
            "inserted_count": sum(1 for entry in recorded if isinstance(entry, dict) and entry.get("inserted")),
            "proactive_count": len(proactive_items),
            "items": result.get("items") or [],
            "proactive": proactive_items,
            "errors": result.get("errors") or {},
        }

    @app.get(prefix + "/digest/today", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def get_today_digest():
        return runtime.heartbeat.digest()

    @app.get(prefix + "/digest/history", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def get_digest_history(limit: int = Query(default=30, ge=1, le=100)):
        char_id, acct_id = _resolve_scope(runtime, store, browsing)
        items = list_daily_digest_history(
            store,
            account_id=acct_id,
            character_id=char_id,
            limit=limit,
        )
        return {"items": items, "count": len(items)}

    @app.post(
        prefix + "/digest/{day_key}/promote-dynamic",
        dependencies=deps,
        responses=ERROR_RESPONSES,
        tags=["agent"],
    )
    async def promote_digest_observation_to_dynamic(day_key: str, body: PromoteObservationBody):
        validated_day = _validate_day_key(day_key)
        char_id, acct_id = _resolve_scope(runtime, store, browsing)
        _resolve_ledger(runtime, store)
        item = ObservationLedger.lookup(store, body.observation_id)
        if item is None or item.get("archived"):
            raise HTTPException(404, "找不到指定的观察记录")
        if (is_desktop_observation(item) or item.get("scope") != "public"
                or item.get("fictional") or item.get("kind") == "fictional_story"):
            raise HTTPException(403, "仅公开非虚构观察记录可转为动态草稿")
        try:
            draft = promote_observation_to_dynamic_draft(
                dynamics,
                store,
                observation_id=body.observation_id,
                character_id=char_id,
                account_id=acct_id,
            )
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from None
        except ValueError as exc:
            code = 404 if "找不到" in str(exc) else 400
            raise HTTPException(code, str(exc)) from None
        persisted = get_daily_digest(store, account_id=acct_id, character_id=char_id, day_key=validated_day)
        return {
            "ok": True,
            "day_key": validated_day,
            "digest_recorded": persisted is not None,
            **draft,
        }

    @app.post(
        prefix + "/digest/{day_key}/promote-video",
        dependencies=deps,
        responses=ERROR_RESPONSES,
        tags=["agent"],
    )
    async def promote_digest_observation_to_video(day_key: str, body: PromoteObservationBody):
        validated_day = _validate_day_key(day_key)
        char_id, acct_id = _resolve_scope(runtime, store, browsing)
        _resolve_ledger(runtime, store)
        item = ObservationLedger.lookup(store, body.observation_id)
        if item is None or item.get("archived"):
            raise HTTPException(404, "找不到指定的观察记录")
        if (is_desktop_observation(item) or item.get("scope") != "public"
                or item.get("fictional") or item.get("kind") == "fictional_story"):
            raise HTTPException(403, "仅公开非虚构观察记录可转为视频选题")
        if item.get("character_id") and char_id and item["character_id"] != char_id:
            raise HTTPException(400, "观察记录不属于当前角色")
        if item.get("account_id") and acct_id and item["account_id"] != acct_id:
            raise HTTPException(400, "观察记录不属于当前账号")

        ev = dict(item.get("evidence") or {})
        raw_url = str(ev.get("source_url") or ev.get("url") or "").strip()
        clean_url = raw_url if raw_url.startswith("https://") and not any(ch.isspace() for ch in raw_url) else None
        raw_bvid = str(ev.get("bvid") or "").strip()
        clean_bvid = raw_bvid if _BVID_RE.fullmatch(raw_bvid) else None
        kind = str(item.get("kind") or "")
        ref_kind: PublicSourceKind
        if body.source_kind == "observation":
            ref_kind = "observation"
        elif kind == "watched_video_highlight":
            ref_kind = "watched_video"
        elif kind in {"own_post_followup", "system_evolution"}:
            ref_kind = "public_incident"
        else:
            ref_kind = "web_research" if clean_url else "operator_topic"

        source_ref = PublicSourceRef(
            source_id=f"obs:{item['id']}"[:120],
            kind=ref_kind,
            scope="public",
            title=str(item["title"])[:160],
            url=clean_url,
            bvid=clean_bvid,
            excerpt=str(item["plain_fact"])[:500],
            fetch_status="fetched" if clean_url else "manual",
        )
        video_brief = PlanVideoScriptArgs(
            topic=str(item["title"])[:400],
            brief_text=str(item["plain_fact"])[:30000],
            reference_urls=[clean_url] if clean_url else [],
            video_mode="commentary",
            candidate_bvids=[clean_bvid] if clean_bvid else [],
        )
        persisted = get_daily_digest(store, account_id=acct_id, character_id=char_id, day_key=validated_day)
        return {
            "ok": True,
            "day_key": validated_day,
            "digest_recorded": persisted is not None,
            "observation_id": item["id"],
            "source_id": source_ref.source_id,
            "source_ref": source_ref.model_dump(mode="json"),
            "video_brief": video_brief.model_dump(mode="json"),
        }
