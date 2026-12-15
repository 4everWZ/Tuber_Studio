"""Bilibili sightings observation plugin consuming narrow read-only operations.facade helpers."""

from __future__ import annotations

import time
from typing import Any

from ...core.models import content_hash
from ...core.observations import ObservationContext, ObservationItem
from ...core.plugins import PluginHealth, PluginMeta
from ...operations.facade import (
    observation_own_post_followups,
    observation_watched_highlights,
)
from ...persona.memory.observations import ObservationLedger, observation_policy


class BilibiliSightingsPlugin:
    """Collects watched-video highlights and receipt-backed own-post comment followups."""

    meta = PluginMeta(
        id="bilibili_sightings",
        domain="observation",
        name="B 站观看与互动跟进",
        description="从真实观看进度与已核实回执动态/视频评论中提取日报素材与待跟进观众互动。",
        default_enabled=True,
        capabilities=["watched_video_highlight", "own_post_followup"],
        origin="builtin",
    )

    def __init__(
        self,
        *,
        ledger: ObservationLedger | None = None,
        store: Any = None,
        browsing_provider: Any = None,
    ) -> None:
        self._store = store if store is not None else getattr(ledger, "store", None)
        self._ledger = ledger
        self._browsing_provider = browsing_provider
        self._last_error: str | None = None

    def _resolve_browsing(self) -> Any:
        return self._browsing_provider() if callable(self._browsing_provider) else self._browsing_provider

    async def collect(self, ctx: ObservationContext) -> list[ObservationItem]:
        policy = observation_policy(self._store)
        if not policy.enabled:
            return []
        browsing = self._resolve_browsing()
        db_store = self._store or getattr(getattr(browsing, "browsing", browsing), "store", None)
        if db_store is None and browsing is None:
            return []

        items: list[ObservationItem] = []
        watched = observation_watched_highlights(
            browsing,
            db_store,
            account_id=ctx.account_id,
            character_id=ctx.character_id,
            limit=int(ctx.config.get("watched_limit", 8)),
        )
        for row in watched:
            bvid = str(row["bvid"])
            title_raw = str(row.get("title") or bvid).strip()
            owner = str(row.get("owner") or "").strip()
            summary = str(row.get("summary") or title_raw).strip()
            owner_part = f"（UP 主：{owner}）" if owner else ""
            plain_fact = f"看完了 B 站视频《{title_raw}》{owner_part}：{summary}"[:600]
            dedup_key = f"watched_video_highlight:{bvid}"
            occurred_at = float(row.get("updated_at") or ctx.now_ts)
            items.append(
                ObservationItem(
                    id=f"bili_watch:{content_hash([ctx.character_id, ctx.account_id, bvid])[:24]}",
                    source_plugin_id=self.meta.id,
                    kind="watched_video_highlight",
                    scope="public",
                    fictional=False,
                    title=f"看过《{title_raw}》"[:120],
                    plain_fact=plain_fact,
                    evidence={
                        "bvid": bvid,
                        "url": str(row.get("url") or f"https://www.bilibili.com/video/{bvid}"),
                        "owner": owner,
                        "read_state": str(row.get("read_state") or "watched"),
                    },
                    self_relevance=0.76 if row.get("read_state") == "complete" else 0.68,
                    novelty=0.70,
                    surface_policy="digest_only",
                    dedup_key=dedup_key,
                    occurred_at=occurred_at,
                    observed_at=ctx.now_ts,
                    character_id=ctx.character_id,
                    account_id=ctx.account_id,
                    tags=list(row.get("tags") or [])[:8],
                )
            )

        if policy.own_post_followup_enabled:
            followups = observation_own_post_followups(
                browsing,
                db_store,
                account_id=ctx.account_id,
                character_id=ctx.character_id,
                limit=int(ctx.config.get("followup_limit", 12)),
            )
            for row in followups:
                comment_id = str(row["comment_id"])
                author_name = str(row.get("author_name") or "观众").strip()
                verbatim = str(row.get("text") or "").strip()
                source_url = str(row.get("source_url") or "").strip()
                dynamic_id = row.get("dynamic_id")
                bvid = row.get("bvid")
                target_label = "动态" if dynamic_id else "视频"
                excerpt_for_fact = verbatim[:220] or "（图片/表情评论）"
                plain_fact = (
                    f"观众「{author_name}」在我的{target_label}下评论：「{excerpt_for_fact}」（{source_url}）"
                )[:600]
                evidence: dict[str, Any] = {
                    "comment_id": comment_id,
                    "source_url": source_url,
                    "author_name": author_name,
                    "verbatim_excerpt": verbatim[:300],
                    "preferred_visual_hint": "chibi_reaction",
                }
                if dynamic_id:
                    evidence["dynamic_id"] = str(dynamic_id)
                elif bvid:
                    evidence["bvid"] = str(bvid)
                target_id = str(dynamic_id or bvid or row.get("resource") or "")
                dedup_key = f"own_post_followup:{target_id}:{comment_id}"
                occurred_at = float(row.get("created_at") or ctx.now_ts)
                items.append(
                    ObservationItem(
                        id=f"bili_followup:{content_hash([ctx.character_id, ctx.account_id, dedup_key])[:24]}",
                        source_plugin_id=self.meta.id,
                        kind="own_post_followup",
                        scope="public",
                        fictional=False,
                        title=f"收到「{author_name}」在{target_label}下的新评论"[:120],
                        plain_fact=plain_fact,
                        evidence=evidence,
                        self_relevance=0.84,
                        novelty=0.85,
                        surface_policy="proactive_eligible",
                        dedup_key=dedup_key,
                        occurred_at=occurred_at,
                        observed_at=ctx.now_ts,
                        character_id=ctx.character_id,
                        account_id=ctx.account_id,
                        tags=["own_post_followup", target_label],
                    )
                )

        self._last_error = None
        return items

    def health(self) -> PluginHealth:
        return PluginHealth(
            plugin_id=self.meta.id,
            domain="observation",
            enabled=True,
            status="degraded" if self._last_error else "ready",
            reason="collect_warning" if self._last_error else "",
            last_error=self._last_error,
            checked_at=time.time(),
        )
