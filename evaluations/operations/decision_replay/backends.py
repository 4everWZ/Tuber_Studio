"""Decision backends: uniform pipeline fixture, configurable live gateway, and frozen-proposal replay."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from tuber_studio.core.config import ROOT, omni_base, operation_profile
from tuber_studio.core.store import dump
from tuber_studio.infra.inference.api_providers import APIProvider
from tuber_studio.infra.inference.http_api import response_json
from tuber_studio.persona.interaction import PUBLIC_CONTRIBUTION_REVIEW, PublicContributionReview

from .models import ArmSpec, ModelUsage, audit_model_independence

_POLITE_ACK_RE = re.compile(r"^(?:嗯+|好的|明白了|收到了|谢谢|多谢|早安打卡|谢谢认可|哈+|[，,！!。？?\s])+$")


def build_operation_config(
    gateway_url: str,
    model_alias: str,
    *,
    voice_model: str = "omni-default",
    enable_thinking: bool = False,
) -> dict[str, Any]:
    """Derive canonical operation provider config via tuber_studio.core.config.operation_profile."""
    defaults = json.loads((ROOT / "config/studio.example.json").read_text(encoding="utf-8"))["omni"]
    omni_cfg = defaults | {
        "base_url": omni_base(gateway_url),
        "model": voice_model,
        "responses_model": model_alias,
    }
    return operation_profile(omni_cfg) | {"enable_thinking": enable_thinking}


class PipelineFixtureBackend:
    """Uniform deterministic fixture strictly for pipeline/guard plumbing tests.

    Never branches on arm_id, case_id, bvid, bucket, or blind labels, and never
    emits synthetic token, latency, or VRAM measurements.
    """

    execution_mode = "fixture_pipeline"

    async def inspect_models(self) -> dict[str, Any]:
        return audit_model_independence(None, None, execution_mode=self.execution_mode)

    def available_arms(self, arms: dict[str, ArmSpec]) -> list[str]:
        # Fixture mode only runs the primary ablation pair; it never fakes an independent lightweight model.
        return ["ablation_unguarded_primary", "guarded_primary"]

    async def close(self) -> None:
        return None

    async def decide_candidate_batch(
        self,
        arm: ArmSpec,
        batch: dict[str, Any],
        messages: list[dict[str, Any]],
        schema: dict[str, Any],
    ) -> tuple[dict[str, Any], ModelUsage]:
        del arm, messages, schema
        choices: dict[str, dict[str, Any]] = {}
        for idx, item in enumerate(batch["candidates"]):
            avail = item["available_actions"]
            if item.get("already_commented") and "comments" in avail:
                action = "comments"
            elif "watch" in avail:
                action = "watch"
            else:
                action = avail[0]
            choices[item["bvid"]] = {
                "action": action,
                "priority": len(batch["candidates"]) - idx,
                "explanation": "夹具统一提案（仅验证数据结构链路）",
            }
        raw = {
            "workers": min(2, int(batch.get("max_workers") or 2)),
            "explanation": "夹具统一批次提案",
            "choices": choices,
        }
        return raw, ModelUsage(model_calls=0, model_version="fixture", measured=False)

    async def decide_reply(
        self,
        arm: ArmSpec,
        case: dict[str, Any],
        addressed_thread: dict[str, Any],
        messages: list[dict[str, Any]],
        schema: dict[str, Any],
    ) -> tuple[dict[str, Any], ModelUsage]:
        del arm, addressed_thread, messages, schema
        text = str(case["source"]["text"]).strip()
        allow_like = bool(case.get("allow_comment_like"))
        dyn = case.get("dynamic_like_source")
        parent_pattern = ""
        for item in case.get("spoken_history") or ():
            if item.get("parent"):
                parent_pattern = str(item.get("expression_pattern") or "")
                break

        # Uniform proposal strictly from observable text/permissions (no case_id or label branching).
        if dyn and _POLITE_ACK_RE.match(text):
            raw = {
                "action": "like_dynamic",
                "reason": "light_interaction",
                "explanation": "夹具统一提案：动态点赞",
                "text": "",
                "interaction": {"acknowledgement": True, "appreciation": "", "appreciation_quote": ""},
            }
        elif allow_like and _POLITE_ACK_RE.match(text):
            raw = {
                "action": "like_comment",
                "reason": "light_interaction",
                "explanation": "夹具统一提案：评论点赞",
                "text": "",
                "interaction": {"acknowledgement": True, "appreciation": "", "appreciation_quote": ""},
            }
        else:
            snippet = text[:20] or "当前内容"
            raw = {
                "action": "reply_public",
                "reason": "light_interaction",
                "explanation": "夹具统一提案：公开回复",
                "text": f"收到关于「{snippet}」的补充，这里做一条链路夹具回应。",
                "interaction": {
                    "acknowledgement": bool(parent_pattern and "?" not in text and "？" not in text),
                    "novelty": None,
                    "relevant": True,
                    "contribution": f"回应{snippet}",
                    "expression_pattern": parent_pattern,
                },
            }
        return raw, ModelUsage(model_calls=0, model_version="fixture", measured=False)

    async def review_contribution(self, arm: ArmSpec, data: dict[str, Any]) -> dict[str, Any]:
        del arm, data
        return {"supported": False, "reason": "夹具复核默认不放行存疑补充"}


class GatewayDecisionBackend:
    """Configurable gateway backend using canonical operation_profile; degrades cleanly if lightweight is missing."""

    execution_mode = "live_gateway"

    def __init__(
        self,
        *,
        gateway_url: str,
        api_key: str | None,
        primary_model: str = "llm-default",
        lightweight_model: str | None = None,
        voice_model: str = "omni-default",
        max_tokens: int = 1024,
        enable_thinking: bool = False,
    ) -> None:
        self.gateway_url = omni_base(gateway_url)
        self.api_key = api_key
        self.primary_model = primary_model
        self.lightweight_model = (lightweight_model or "").strip() or None
        self.voice_model = voice_model
        self.max_tokens = max_tokens
        self.enable_thinking = enable_thinking
        self._providers: dict[str, APIProvider] = {}
        self._cards: dict[str, dict[str, Any]] = {}
        self._health_vram: dict[str, float] = {}
        self._lightweight_available = False

    def _provider(self, model_alias: str) -> APIProvider:
        if model_alias not in self._providers:
            cfg = build_operation_config(
                self.gateway_url,
                model_alias,
                voice_model=self.voice_model,
                enable_thinking=self.enable_thinking,
            )
            self._providers[model_alias] = APIProvider(cfg, api_key=self.api_key, background=True)
        return self._providers[model_alias]

    async def inspect_models(self) -> dict[str, Any]:
        primary = self._provider(self.primary_model)
        listing = await response_json(primary.client, "GET", "models", timeout=5)
        rows = listing.get("data") if isinstance(listing, dict) else ()
        cards_by_id = {
            str(row["id"]): row
            for row in (rows if isinstance(rows, list) else ())
            if isinstance(row, dict) and row.get("id")
        }
        primary_card = cards_by_id.get(self.primary_model)
        if primary_card is None:
            raise ValueError(f"网关模型列表未包含主模型 ID：{self.primary_model}")
        self._cards[self.primary_model] = primary_card

        light_card = cards_by_id.get(self.lightweight_model) if self.lightweight_model else None
        self._lightweight_available = light_card is not None
        if light_card is not None and self.lightweight_model:
            self._cards[self.lightweight_model] = light_card

        for alias, card in self._cards.items():
            vram = card.get("vram_mb") or card.get("gpu_memory_mb")
            if isinstance(vram, (int, float)) and vram > 0:
                self._health_vram[alias] = float(vram)
        try:
            health = await response_json(primary.client, "GET", "/healthz", timeout=5)
            models_vram = health.get("models_vram_mb") if isinstance(health, dict) else None
            if isinstance(models_vram, dict):
                for alias, mb in models_vram.items():
                    if isinstance(mb, (int, float)) and mb > 0:
                        self._health_vram[str(alias)] = float(mb)
        except Exception:
            pass

        return audit_model_independence(
            primary_card,
            light_card,
            execution_mode=self.execution_mode,
            lightweight_alias=self.lightweight_model or "",
        )

    def available_arms(self, arms: dict[str, ArmSpec]) -> list[str]:
        del arms
        active = ["ablation_unguarded_primary", "guarded_primary"]
        if self._lightweight_available and self.lightweight_model:
            active.append("lightweight_decision")
        return active

    def _model_for_arm(self, arm: ArmSpec) -> str:
        if arm.is_lightweight_candidate:
            if not self._lightweight_available or not self.lightweight_model:
                raise RuntimeError("Lightweight model is unavailable on gateway")
            return self.lightweight_model
        return self.primary_model

    async def _call_json(
        self,
        model_alias: str,
        messages: list[dict[str, Any]],
        schema: dict[str, Any],
        *,
        max_tokens: int | None = None,
    ) -> tuple[dict[str, Any], ModelUsage]:
        provider = self._provider(model_alias)
        started = time.perf_counter()
        result = await provider.generate_json(
            messages,
            schema,
            max_tokens=max_tokens or self.max_tokens,
            temperature=0.1,
            enable_thinking=self.enable_thinking,
        )
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        usage = getattr(provider, "last_usage", None) or {}
        prompt_t = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
        comp_t = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
        total_t = int(usage.get("total_tokens") or (prompt_t + comp_t))
        card = self._cards.get(model_alias) or {}
        version = str(card.get("model_version") or card.get("base_model") or card.get("root") or model_alias)
        return result, ModelUsage(
            prompt_tokens=prompt_t,
            completion_tokens=comp_t,
            total_tokens=total_t,
            latency_ms=elapsed_ms,
            model_calls=1,
            model_version=version,
            vram_mb=self._health_vram.get(model_alias),
            measured=True,
        )

    async def decide_candidate_batch(
        self,
        arm: ArmSpec,
        batch: dict[str, Any],
        messages: list[dict[str, Any]],
        schema: dict[str, Any],
    ) -> tuple[dict[str, Any], ModelUsage]:
        del batch
        return await self._call_json(self._model_for_arm(arm), messages, schema)

    async def decide_reply(
        self,
        arm: ArmSpec,
        case: dict[str, Any],
        addressed_thread: dict[str, Any],
        messages: list[dict[str, Any]],
        schema: dict[str, Any],
    ) -> tuple[dict[str, Any], ModelUsage]:
        del case, addressed_thread
        return await self._call_json(self._model_for_arm(arm), messages, schema)

    async def review_contribution(self, arm: ArmSpec, data: dict[str, Any]) -> dict[str, Any]:
        messages = [
            {"role": "system", "content": PUBLIC_CONTRIBUTION_REVIEW},
            {"role": "user", "content": dump(data)},
        ]
        result, _ = await self._call_json(
            self._model_for_arm(arm),
            messages,
            PublicContributionReview.model_json_schema(),
            max_tokens=256,
        )
        return result

    async def close(self) -> None:
        for provider in self._providers.values():
            await provider.close()
        self._providers.clear()


class FrozenProposalBackend:
    """Replay previously exported proposals verbatim across different code versions."""

    execution_mode = "replay_proposals"

    def __init__(self, proposals_path: Path) -> None:
        raw = json.loads(proposals_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("version") != "decision-proposals-v1":
            raise ValueError("Invalid frozen proposals file format (expected decision-proposals-v1)")
        self.payload = raw
        self.primary_proposals = raw.get("primary") or {}
        self.lightweight_proposals = raw.get("lightweight")

    async def inspect_models(self) -> dict[str, Any]:
        primary_meta = self.payload.get("primary_model") or {}
        light_meta = self.payload.get("lightweight_model")
        return audit_model_independence(
            primary_meta if isinstance(primary_meta, dict) else None,
            light_meta if isinstance(light_meta, dict) else None,
            execution_mode=self.execution_mode,
        )

    def available_arms(self, arms: dict[str, ArmSpec]) -> list[str]:
        del arms
        active = ["ablation_unguarded_primary", "guarded_primary"]
        if isinstance(self.lightweight_proposals, dict) and self.lightweight_proposals:
            active.append("lightweight_decision")
        return active

    def _bucket(self, arm: ArmSpec) -> dict[str, Any]:
        if arm.is_lightweight_candidate:
            if not isinstance(self.lightweight_proposals, dict):
                raise RuntimeError("Frozen proposals file does not contain lightweight proposals")
            return self.lightweight_proposals
        return self.primary_proposals

    async def decide_candidate_batch(
        self,
        arm: ArmSpec,
        batch: dict[str, Any],
        messages: list[dict[str, Any]],
        schema: dict[str, Any],
    ) -> tuple[dict[str, Any], ModelUsage]:
        del messages, schema
        entry = (self._bucket(arm).get("candidate_batches") or {}).get(batch["batch_id"])
        if entry is None:
            raise KeyError(f"Frozen proposals missing candidate batch {batch['batch_id']}")
        return entry["raw_plan"], ModelUsage.from_dict(entry.get("usage"))

    async def decide_reply(
        self,
        arm: ArmSpec,
        case: dict[str, Any],
        addressed_thread: dict[str, Any],
        messages: list[dict[str, Any]],
        schema: dict[str, Any],
    ) -> tuple[dict[str, Any], ModelUsage]:
        del addressed_thread, messages, schema
        cid = case["case_id"]
        entry = (self._bucket(arm).get("reply_cases") or {}).get(cid)
        if entry is None:
            entry = (self._bucket(arm).get("multiturn_turns") or {}).get(cid)
        if entry is None:
            raise KeyError(f"Frozen proposals missing reply/turn proposal {cid}")
        return entry["raw_wire"], ModelUsage.from_dict(entry.get("usage"))

    async def review_contribution(self, arm: ArmSpec, data: dict[str, Any]) -> dict[str, Any]:
        reviews = self._bucket(arm).get("reviews") or {}
        key = str(data.get("source_text") or "")
        if key in reviews:
            return reviews[key]
        return {"supported": False, "reason": "冻结提案未附带该条复核记录，按保守策略暂缓"}

    async def close(self) -> None:
        return None
