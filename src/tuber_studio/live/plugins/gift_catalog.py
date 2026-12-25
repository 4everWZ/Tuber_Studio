"""Unified Gift Semantics Catalog resolving gift meanings and deterministic side effects."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any

from ...core.control_plane import merge_effective_dict
from ...core.live_plugins import (
    GiftCatalogConfig,
    GiftResolution,
    GiftSemanticRule,
    LiveSessionHost,
)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def extract_gift_fields(event: Any) -> tuple[str, int, int, str, str]:
    """Extract (gift_name, coins, count, sender_name, text) from an Event or mapping."""
    if isinstance(event, dict):
        meta = event.get("metadata") or {}
        text = str(event.get("text") or "")
        sender_name = str(event.get("display_name") or "观众")
    else:
        meta = getattr(event, "metadata", None) or {}
        text = str(getattr(event, "text", "") or "")
        sender_name = str(getattr(event, "display_name", "观众") or "观众")
    gift_name = str(meta.get("gift_name") or meta.get("name") or text or "").strip()
    coins = int(meta.get("price") or meta.get("coin") or meta.get("total_coin") or 0)
    count = int(meta.get("num") or meta.get("count") or 1)
    return gift_name, max(0, coins), max(1, count), sender_name, text


class GiftSemanticsService:
    """SQLite-backed Gift Catalog merging operator rules with enabled plugin defaults."""

    STORE_KEY = "live_gift_catalog"

    def __init__(
        self,
        store: Any,
        *,
        override_provider: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.store = store
        self._override_provider = override_provider

    @staticmethod
    def default_catalog() -> GiftCatalogConfig:
        """Return character-agnostic default catalog with zero hardcoded OC items."""
        return GiftCatalogConfig(
            rules=[],
            unmatched_default_meaning="感谢支持，收到了观众的礼物心意",
        )

    def base_catalog(self) -> GiftCatalogConfig:
        raw = self.store.get(self.STORE_KEY) if self.store is not None else None
        if not isinstance(raw, dict) or not raw:
            return self.default_catalog()
        try:
            return GiftCatalogConfig.model_validate(raw)
        except Exception:
            return self.default_catalog()

    def catalog(self) -> GiftCatalogConfig:
        base = self.base_catalog()
        ov_root = self._override_provider() if self._override_provider else {}
        gifts_ov = ov_root.get("gifts") if isinstance(ov_root, dict) else None
        if not isinstance(gifts_ov, dict) or not gifts_ov:
            return base
        merged = merge_effective_dict(base.model_dump(), gifts_ov)
        if "rules" in gifts_ov and isinstance(gifts_ov["rules"], list):
            merged["rules"] = list(gifts_ov["rules"])
        try:
            return GiftCatalogConfig.model_validate(merged)
        except Exception:
            return base

    def save_catalog(self, cfg: GiftCatalogConfig | dict[str, Any]) -> GiftCatalogConfig:
        model = (
            cfg
            if isinstance(cfg, GiftCatalogConfig)
            else GiftCatalogConfig.model_validate(cfg)
        )
        if self.store is not None:
            self.store.set(self.STORE_KEY, model.model_dump())
        return self.catalog()

    def effective_rules(self, registry: Any = None) -> list[tuple[bool, GiftSemanticRule]]:
        """Merge operator rules first with enabled plugins' default_gift_effects."""
        cfg = self.catalog()
        merged: list[tuple[bool, GiftSemanticRule]] = [
            (True, rule) for rule in cfg.rules if rule.enabled
        ]
        if registry is not None:
            plugin_cfg = registry.config()
            for pid in plugin_cfg.enabled_plugins:
                plugin = registry.get(pid)
                if plugin is None:
                    continue
                for rule in plugin.manifest.default_gift_effects:
                    if not rule.enabled:
                        continue
                    bound_rule = (
                        rule
                        if rule.target_plugin_id
                        else rule.model_copy(update={"target_plugin_id": pid})
                    )
                    merged.append((False, bound_rule))
        merged.sort(key=lambda item: (0 if item[0] else 1, item[1].priority))
        return merged

    @staticmethod
    def _matches_rule(rule: GiftSemanticRule, gift_name: str, coins: int, text: str) -> bool:
        if coins < rule.min_coin:
            return False
        if rule.max_coin is not None and coins > rule.max_coin:
            return False
        if not rule.gift_names:
            return True
        lowered_gift = gift_name.casefold()
        lowered_text = text.casefold()
        for candidate in rule.gift_names:
            needle = candidate.strip().casefold()
            if not needle:
                continue
            if needle == lowered_gift or needle in lowered_gift or needle in lowered_text:
                return True
        return False

    def match_rule(
        self,
        event: Any,
        *,
        registry: Any = None,
    ) -> tuple[GiftSemanticRule | None, bool]:
        """Find the highest-priority matching rule and whether it is an operator rule."""
        gift_name, coins, _, _, text = extract_gift_fields(event)
        for is_operator, rule in self.effective_rules(registry):
            if self._matches_rule(rule, gift_name, coins, text):
                return rule, is_operator
        return None, False

    async def resolve_and_execute(
        self,
        host: LiveSessionHost,
        event: Any,
        *,
        registry: Any = None,
        request_id: str | None = None,
        verify=None,
    ) -> GiftResolution:
        """Resolve gift semantics and execute deterministic side effects respecting gates."""
        gift_name, coins, count, sender_name, text = extract_gift_fields(event)
        cfg = self.catalog()
        rule, _ = self.match_rule(event, registry=registry)
        if rule is None:
            return GiftResolution(
                gift_name=gift_name,
                coins=coins,
                count=count,
                sender_name=sender_name,
                matched_rule_id=None,
                meaning=cfg.unmatched_default_meaning,
                effect_kind="sentiment",
                executed=False,
            )

        resolution = GiftResolution(
            gift_name=gift_name,
            coins=coins,
            count=count,
            sender_name=sender_name,
            matched_rule_id=rule.id or None,
            meaning=rule.meaning,
            effect_kind=rule.effect_kind,
            target_plugin_id=rule.target_plugin_id,
            action=rule.action,
            executed=False,
        )

        if rule.effect_kind in {"sentiment", "custom"}:
            return resolution

        # Gate 1: Winding down blocks new side effects
        if getattr(host, "state", None) == "winding_down":
            return resolution.model_copy(
                update={"blocked_reason": "直播正在收尾下播，不再触发新的礼物互动效果"}
            )

        if getattr(host, "state", "") != "live" or verify is not None and not verify():
            return resolution.model_copy(update={"blocked_reason": "当前直播状态或场次授权不允许触发新的礼物互动效果"})

        # Gate 2: Require target plugin enabled when configured
        enabled_plugins = set(registry.config().enabled_plugins) if registry is not None else set()
        if rule.effect_kind in {"overtime_extend", "overtime_energy"}:
            target_pid = rule.target_plugin_id or "overtime"
            if rule.require_plugin_enabled and registry is not None and target_pid not in enabled_plugins:
                return resolution.model_copy(
                    update={"blocked_reason": f"插件 {target_pid} 未启用"}
                )
            ot = getattr(host, "overtime_theater", None)
            if ot is None or not getattr(ot, "active", False):
                return resolution.model_copy(
                    update={"blocked_reason": "当前未开启加班能量条窗口"}
                )
            if rule.effect_kind == "overtime_extend":
                mins = int(rule.extend_minutes or getattr(ot, "extension_step_minutes", 15) or 15)
                if ot.overtime_minutes >= ot.max_overtime_minutes or ot.scheduled_end_at is None:
                    return resolution.model_copy(
                        update={"blocked_reason": "已达到最大加班时长上限"}
                    )
                added = min(mins, ot.max_overtime_minutes - ot.overtime_minutes)
                ot.overtime_minutes += added
                ot.extensions_count += 1
                ot.scheduled_end_at += added * 60
                ot.stage = "overtime"
                return resolution.model_copy(
                    update={
                        "executed": added > 0,
                        "target_plugin_id": target_pid,
                        "effect_result": {
                            "kind": "overtime_extended",
                            "extended": added > 0,
                            "added_minutes": added,
                            "overtime_minutes": ot.overtime_minutes,
                            "extensions_count": ot.extensions_count,
                        },
                    }
                )
            bonus = float(rule.energy_bonus or max(12.0, coins * ot.gift_coin_multiplier))
            ot_res = ot._apply_energy(
                bonus,
                source="gift",
                display_name=sender_name,
                gift_name=gift_name or "礼物",
                now_ts=ot._now(None),
            )
            return resolution.model_copy(
                update={
                    "executed": True,
                    "target_plugin_id": target_pid,
                    "effect_result": dict(ot_res or {}),
                }
            )

        if rule.effect_kind == "plugin_action":
            target_pid = rule.target_plugin_id
            action = rule.action
            if not target_pid or not action:
                return resolution.model_copy(
                    update={"blocked_reason": "礼物动作规则缺少 target_plugin_id 或 action"}
                )
            if registry is None:
                return resolution.model_copy(update={"blocked_reason": "插件注册表未就绪"})
            if rule.require_plugin_enabled and target_pid not in enabled_plugins:
                return resolution.model_copy(
                    update={"blocked_reason": f"插件 {target_pid} 未启用"}
                )
            try:
                params = dict(rule.action_params or {})
                params.setdefault("trigger_user", sender_name)
                params.setdefault("gift_name", gift_name)
                params.setdefault("text", text)
                res = await _maybe_await(registry.execute_plugin_action(
                    host, target_pid, action, params, request_id=request_id, verify=verify,
                ))
                result = dict(res or {})
                completed = (
                    bool(result) and result.get("changed") is not False and result.get("executed") is not False
                    and result.get("ok") is not False and not result.get("error")
                    and result.get("status") not in {"failed", "blocked", "rejected", "uncertain"}
                )
                return resolution.model_copy(update={"executed": completed, "effect_result": result,
                    "blocked_reason": None if completed else str(result.get("error") or result.get("reason") or "本次动作无确认的新变化")})
            except Exception as exc:
                return resolution.model_copy(
                    update={"blocked_reason": str(exc), "effect_result": {"status": "unconfirmed"}}
                )

        return resolution
