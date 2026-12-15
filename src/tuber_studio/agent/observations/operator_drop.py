"""Operator-dropped material ingestion and observation source plugin."""

from __future__ import annotations

import ipaddress
import time
from collections.abc import Sequence
from typing import Any, Literal

import httpx

from ...core.models import content_hash
from ...core.observations import ObservationContext, ObservationItem, SurfacePolicy
from ...core.plugins import PluginHealth, PluginMeta
from ...persona.memory.observations import ObservationLedger, observation_policy

_MAX_URL = 2048
_TAILNET_IPV4 = ipaddress.ip_network("100.64.0.0/10")


def _validate_public_https_url(raw_url: str) -> str:
    value = str(raw_url or "").strip()
    if not value or len(value) > _MAX_URL or any(c.isspace() or c == "\\" for c in value):
        raise ValueError("投喂链接必须为有效的公开 HTTPS 地址")
    try:
        parsed = httpx.URL(value)
    except httpx.InvalidURL as exc:
        raise ValueError("投喂链接格式无效") from exc
    host = (parsed.host or "").rstrip(".").lower()
    if (
        parsed.scheme != "https"
        or not host
        or parsed.userinfo
        or parsed.port is not None
        or host.endswith((".localhost", ".local", ".internal", ".ts.net"))
        or ("." not in host and ":" not in host)
    ):
        raise ValueError("投喂链接仅支持标准公开 HTTPS 域名")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return str(parsed.copy_with(fragment=None))
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or not ip.is_global
        or ip in _TAILNET_IPV4
    ):
        raise ValueError("投喂链接不能指向私网或回环地址")
    return str(parsed.copy_with(fragment=None))


def ingest_drop(
    ledger: ObservationLedger,
    *,
    title: str,
    plain_fact: str,
    url: str | None = None,
    scope: Literal["owner", "public"] = "owner",
    character_id: str = "",
    account_id: str = "",
    tags: Sequence[str] = (),
    self_relevance: float = 0.85,
    surface_policy: SurfacePolicy = "digest_only",
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Validate and record an operator-dropped observation into ObservationLedger."""
    clean_title = " ".join(str(title or "").split())[:120]
    clean_fact = " ".join(str(plain_fact or "").split())[:600]
    if not clean_title or not clean_fact:
        raise ValueError("投喂材料的标题和事实内容不能为空")
    clean_url = _validate_public_https_url(url) if url is not None and str(url).strip() else None
    ts = time.time() if now_ts is None else float(now_ts)
    dedup_key = f"operator_drop:{content_hash([clean_title, clean_fact, clean_url or ''])[:24]}"
    evidence: dict[str, Any] = {"url": clean_url} if clean_url else {}
    item = ObservationItem(
        id=f"op_drop:{content_hash([character_id, account_id, dedup_key])[:24]}",
        source_plugin_id="operator_drop",
        kind="operator_drop",
        scope=scope,
        fictional=False,
        title=clean_title,
        plain_fact=clean_fact,
        evidence=evidence,
        self_relevance=float(self_relevance),
        novelty=0.90,
        surface_policy=surface_policy,
        dedup_key=dedup_key,
        occurred_at=ts,
        observed_at=ts,
        character_id=str(character_id or ""),
        account_id=str(account_id or ""),
        tags=[str(t).strip() for t in tags if str(t).strip()][:8],
    )
    return ledger.record(item)


class OperatorDropPlugin:
    """Observation plugin exposing operator drop ingestion and incremental cursor collection."""

    meta = PluginMeta(
        id="operator_drop",
        domain="observation",
        name="号主手动投喂材料",
        description="记录号主主动分享的文章、链接与手记，供日报摘要与主动素材参考。",
        default_enabled=True,
        capabilities=["operator_drop"],
        origin="builtin",
    )

    def __init__(self, *, ledger: ObservationLedger | None = None, store: Any = None) -> None:
        self._store = store if store is not None else getattr(ledger, "store", None)
        self._ledger = (
            ledger
            if ledger is not None
            else (ObservationLedger(self._store) if self._store is not None else None)
        )
        self._last_error: str | None = None

    ingest_drop = staticmethod(ingest_drop)

    async def collect(self, ctx: ObservationContext) -> list[ObservationItem]:
        policy = observation_policy(self._store)
        if not policy.enabled or self._ledger is None:
            return []
        scope_key = (
            f"{ctx.character_id}:{ctx.account_id}" if (ctx.character_id or ctx.account_id) else "global"
        )
        cursor = self._ledger.get_cursor(self.meta.id, scope_key)
        last_seen_ts = float(cursor.get("last_observed_at") or 0.0)
        rows = self._ledger.query_owner(
            character_id=ctx.character_id,
            account_id=ctx.account_id,
            since=last_seen_ts if last_seen_ts > 0 else ctx.since_ts,
            kinds=["operator_drop"],
            limit=50,
        )
        new_items: list[ObservationItem] = []
        max_ts = last_seen_ts
        for row in rows:
            obs_ts = float(row.get("observed_at") or 0.0)
            if last_seen_ts > 0 and obs_ts <= last_seen_ts:
                continue
            max_ts = max(max_ts, obs_ts)
            payload = {k: v for k, v in row.items() if k != "archived"}
            new_items.append(ObservationItem.model_validate(payload))
        if new_items:
            self._ledger.set_cursor(
                self.meta.id,
                scope_key,
                {"last_observed_at": max_ts},
                updated_at=ctx.now_ts,
            )
        self._last_error = None
        return new_items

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
