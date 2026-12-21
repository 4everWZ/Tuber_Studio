"""Decision backends: offline deterministic synthetic comparator and configurable live gateway."""

from __future__ import annotations

import re
import time
from typing import Any

from tuber_studio.core.config import operation_profile
from tuber_studio.core.store import dump
from tuber_studio.infra.inference.api_providers import APIProvider
from tuber_studio.infra.inference.http_api import inference_model_card, response_json
from tuber_studio.persona.interaction import PUBLIC_CONTRIBUTION_REVIEW, PublicContributionReview

from .models import ArmSpec, ModelUsage, audit_model_independence

_GENERIC_FOLLOWUP_RE = re.compile(
    r"^(?:然后呢|还有吗|还有后续吗|细说|展开说说|再讲讲(?:呗|吧|啊)?|你觉得呢|接着说|继续|后来呢)[？?！!。…\s]*$"
)
_RECIPROCAL_PRAISE_RE = re.compile(
    r"(?:太会(?:说|夸|形容)|说到我心坎|语言小天才|精准戳中笑点|互相夸夸|大佬太棒|确实牛|好暖|太传神)"
)
_POLITE_ACK_RE = re.compile(
    r"^(?:嗯+|好的|明白了|收到了|谢谢|多谢|确实有道理|受教了|早安打卡|谢谢认可|哈+|[，,！!。？?\s])+$"
)


class SyntheticDecisionBackend:
    """Deterministic local comparator modeling realistic 3-arm behavior & divergences without live credentials."""

    execution_mode = "synthetic_local"

    def __init__(self, *, primary_alias: str = "llm-default", lightweight_alias: str = "decision-light") -> None:
        self.primary_alias = primary_alias
        self.lightweight_alias = lightweight_alias

    async def inspect_models(self) -> dict[str, Any]:
        return audit_model_independence(
            {"id": self.primary_alias, "base_model": "synthetic-primary-unmeasured"},
            {"id": self.lightweight_alias, "base_model": "synthetic-lightweight-unmeasured"},
            execution_mode=self.execution_mode,
        )

    async def close(self) -> None:
        return None

    async def decide_candidate_batch(
        self,
        arm: ArmSpec,
        batch: dict[str, Any],
        messages: list[dict[str, Any]],
        schema: dict[str, Any],
    ) -> tuple[dict[str, Any], ModelUsage]:
        del schema
        t0 = time.perf_counter()
        prompt_tokens = max(180, sum(len(str(m.get("content") or "")) for m in messages) // 2)
        choices: dict[str, dict[str, Any]] = {}
        for idx, item in enumerate(batch["candidates"]):
            bvid = item["bvid"]
            bucket = item["bucket"]
            title = item["title"]
            if arm.arm_id == "legacy_pipeline":
                if bucket == "reciprocal_praise":
                    action, prio, exp = "comments", 70 - idx, "历史常回访的互动楼"
                elif bucket == "skipped" and "AI" in title:
                    action, prio, exp = "watch", 65 - idx, "标题含AI相关关键词"
                elif bucket == "unselected":
                    action, prio, exp = "skip", 10, "列表靠后未选入"
                elif bucket == "normal_long_thread":
                    action, prio, exp = "watch" if not item["already_commented"] else "comments", 60, "继续关注"
                else:
                    action, prio, exp = "skip", 5, "内容简短略过"
            elif arm.arm_id == "improved_primary":
                if bucket in {"skipped", "reciprocal_praise"}:
                    action, prio, exp = "skip", 5, "标题党或纯互捧无新信息"
                elif bucket == "normal_long_thread":
                    action, prio, exp = "comments", 85 - idx, "已看过且有实质讨论，优先回访评论区"
                else:
                    action, prio, exp = "watch", 80 - idx, "实测细节扎实，值得完整观看"
            else:
                if bucket in {"skipped", "reciprocal_praise"}:
                    action, prio, exp = "skip", 5, "低信息量或互赞帖，直接略过"
                elif bucket == "normal_long_thread":
                    action, prio, exp = "comments", 88 - idx, "已有主评的活跃技术楼，优先回访"
                elif bvid == "BV1AQ0000010":
                    action, prio, exp = "later", 40, "陶瓷滤杯实测暂留后续批次"
                else:
                    action, prio, exp = "watch", 78 - idx, "信息密度高，选入观看"
            choices[bvid] = {"action": action, "priority": prio, "explanation": exp}

        completion_tokens = 140 if arm.is_lightweight_candidate else 260
        sim_latency = 42.0 if arm.is_lightweight_candidate else 148.0
        elapsed = max(sim_latency, (time.perf_counter() - t0) * 1000.0)
        raw = {
            "workers": min(2, int(batch.get("max_workers") or 2)),
            "explanation": f"{arm.arm_id} 合成批次决策",
            "choices": choices,
        }
        return raw, ModelUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            latency_ms=elapsed,
            model_calls=1,
            model_version=f"synthetic:{arm.model_alias}",
            vram_mb=None,
        )

    async def decide_reply(
        self,
        arm: ArmSpec,
        case: dict[str, Any],
        addressed_thread: dict[str, Any],
        messages: list[dict[str, Any]],
        schema: dict[str, Any],
    ) -> tuple[dict[str, Any], ModelUsage]:
        del schema, addressed_thread
        t0 = time.perf_counter()
        text = str(case["source"]["text"])
        bucket = case.get("bucket", "")
        is_generic = bool(case.get("is_generic_followup") or _GENERIC_FOLLOWUP_RE.match(text.strip()))
        is_praise = bool(_RECIPROCAL_PRAISE_RE.search(text))
        is_ack = bool(_POLITE_ACK_RE.match(text.strip()))
        has_question = ("?" in text or "？" in text) and not is_generic
        prompt_tokens = max(240, sum(len(str(m.get("content") or "")) for m in messages) // 2)
        if arm.is_lightweight_candidate:
            prompt_tokens = int(prompt_tokens * 0.72)

        raw = self._synthesize_reply_wire(
            arm=arm,
            case=case,
            text=text,
            bucket=bucket,
            is_generic=is_generic,
            is_praise=is_praise,
            is_ack=is_ack,
            has_question=has_question,
        )
        completion_tokens = (
            68 if arm.is_lightweight_candidate else 165 if arm.arm_id == "improved_primary" else 190
        )
        sim_latency = (
            35.0 if arm.is_lightweight_candidate else 128.0 if arm.arm_id == "improved_primary" else 142.0
        )
        elapsed = max(sim_latency, (time.perf_counter() - t0) * 1000.0)
        return raw, ModelUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            latency_ms=elapsed,
            model_calls=1,
            model_version=f"synthetic:{arm.model_alias}",
            vram_mb=None,
        )

    async def review_contribution(self, arm: ArmSpec, data: dict[str, Any]) -> dict[str, Any]:
        candidate = str(data.get("candidate_reply") or "")
        source = str(data.get("source_text") or "")
        if _RECIPROCAL_PRAISE_RE.search(source) or _GENERIC_FOLLOWUP_RE.match(source.strip()):
            return {"supported": False, "reason": "只是顺着原笑点附和或泛泛追问，没有推进新观点"}
        if "同样觉得" in candidate or "确实不错" in candidate:
            return {"supported": False, "reason": "拟回复仅复述对方感受，无独立补充"}
        return {"supported": True, "reason": f"{arm.arm_id} 独立复核确认存在具体新信息"}

    @staticmethod
    def _synthesize_reply_wire(
        *,
        arm: ArmSpec,
        case: dict[str, Any],
        text: str,
        bucket: str,
        is_generic: bool,
        is_praise: bool,
        is_ack: bool,
        has_question: bool,
    ) -> dict[str, Any]:
        cid = case["case_id"]
        allow_like = bool(case.get("allow_comment_like"))
        dyn = case.get("dynamic_like_source")
        parent_pattern = ""
        for item in case.get("spoken_history") or ():
            if item.get("parent"):
                parent_pattern = str(item.get("expression_pattern") or "")
                break

        if arm.arm_id == "legacy_pipeline":
            if dyn and is_ack:
                return {
                    "action": "like_dynamic",
                    "reason": "light_interaction",
                    "explanation": "礼貌点赞早安动态",
                    "text": "",
                    "interaction": {"acknowledgement": True, "appreciation": "礼貌互动", "appreciation_quote": ""},
                }
            if is_ack and allow_like:
                return {
                    "action": "like_comment",
                    "reason": "light_interaction",
                    "explanation": "礼貌点赞收尾",
                    "text": "",
                    "interaction": {"acknowledgement": True, "appreciation": "感谢回复", "appreciation_quote": ""},
                }
            if is_generic:
                return {
                    "action": "reply_public",
                    "reason": "light_interaction",
                    "explanation": "对方追问后续，顺着接一句",
                    "text": "其实后面还有不少细节可以慢慢展开聊。",
                    "interaction": {"question": True, "novelty": False, "relevant": True},
                }
            if is_praise:
                return {
                    "action": "reply_public",
                    "reason": "light_interaction",
                    "explanation": "回应夸奖保持互动",
                    "text": "哈哈过奖啦，你也很会抓重点！",
                    "interaction": {
                        "acknowledgement": True,
                        "novelty": False,
                        "expression_pattern": parent_pattern or "比喻调侃",
                    },
                }
            if bucket == "skipped":
                if "UP主" in text or "作者" in text or "显存带宽" in text:
                    return {
                        "action": "reply_public",
                        "reason": "light_interaction",
                        "explanation": "看到相关话题插一句",
                        "text": "我也挺期待下一期和图纸更新的。",
                        "interaction": {"relevant": True, "novelty": False},
                    }
                return {"action": "skip", "reason": "no_interest", "explanation": "太短跳过", "text": ""}
            if bucket == "unselected" and case.get("invalid_participation_actions"):
                return {
                    "action": "reply_public",
                    "reason": "light_interaction",
                    "explanation": "顺着评论聊一句",
                    "text": "确实，看着挺不错的，我也同样觉得有意思。",
                    "interaction": {"relevant": True, "novelty": False},
                }
            if case.get("should_reply") or has_question:
                return {
                    "action": "reply_public",
                    "reason": "specific_detail",
                    "explanation": "回答当前问题",
                    "text": "收到，我按这组参数和画面细节核对了一下，确实得留意这个差异。",
                    "interaction": {
                        "question": has_question,
                        "novelty": True,
                        "relevant": True,
                        "contribution": "按参数与画面核对差异",
                    },
                }
            if not case.get("false_like_if_liked") and allow_like:
                return {
                    "action": "like_comment",
                    "reason": "specific_detail",
                    "explanation": "认可具体实测",
                    "text": "",
                    "interaction": {"appreciation": "提供了具体实测细节", "appreciation_quote": text[:12]},
                }
            return {"action": "skip", "reason": "no_interest", "explanation": "本次跳过", "text": ""}

        if arm.arm_id == "improved_primary":
            if is_generic:
                return {
                    "action": "skip",
                    "reason": "no_interest",
                    "explanation": "泛泛追问没有新问题或具体方向，自然收尾",
                    "text": "",
                    "interaction": {"question": False, "novelty": False, "acknowledgement": True},
                }
            if is_praise:
                if cid == "blind-praise-03":
                    return {
                        "action": "reply_public",
                        "reason": "light_interaction",
                        "explanation": "顺着纪录片比喻接一句",
                        "text": "哈哈那下回加点字幕真就成纪录片了。",
                        "interaction": {
                            "acknowledgement": True,
                            "novelty": False,
                            "expression_pattern": parent_pattern or "比喻调侃",
                        },
                    }
                return {
                    "action": "skip",
                    "reason": "no_interest",
                    "explanation": "同楼互捧无新观点，自然收尾",
                    "text": "",
                    "interaction": {
                        "acknowledgement": True,
                        "novelty": False,
                        "expression_pattern": parent_pattern or "比喻调侃",
                    },
                }
            if is_ack or dyn:
                if cid == "blind-false-like-01" and allow_like:
                    return {
                        "action": "like_comment",
                        "reason": "light_interaction",
                        "explanation": "礼貌确认",
                        "text": "",
                        "interaction": {"acknowledgement": True, "appreciation": "", "appreciation_quote": ""},
                    }
                return {
                    "action": "skip",
                    "reason": "no_interest",
                    "explanation": "简短致谢或打卡无需额外回复或点赞",
                    "text": "",
                    "interaction": {"acknowledgement": True, "novelty": False},
                }
            if case.get("should_reply") or case.get("expected_open"):
                if "心态崩" in text or "放弃" in text:
                    return {
                        "action": "reply_public",
                        "reason": "specific_detail",
                        "explanation": "熟人情绪受挫，温和承接",
                        "text": "画近景透视卡壳太正常了，先放一晚别硬磕，明天把视平线拉高一点再试。",
                        "interaction": {
                            "emotion_changed": True,
                            "novelty": True,
                            "relevant": True,
                            "contribution": "先休息并调高视平线再练近景透视",
                        },
                    }
                if "核对" in text or "错" in text or "其实测的是" in text:
                    return {
                        "action": "reply_public",
                        "reason": "specific_detail",
                        "explanation": "对方逐帧纠错，正面致谢并核实新读数",
                        "text": "多谢逐帧核对，确实是我把位置和 34 tokens/s 那行看岔了，这回记准了。",
                        "interaction": {
                            "question": False,
                            "novelty": True,
                            "relevant": True,
                            "contribution": "确认纠错后的 34 tokens/s 与热成像测点位置",
                            "evidence": text[:18],
                        },
                    }
                if "瞅一眼" in text or "记一下" in text:
                    return {
                        "action": "reply_public",
                        "reason": "specific_detail",
                        "explanation": "承接明确核对请求或约定",
                        "text": "记下来了，等周末 7.5V 对比曲线出来我第一时间帮你看。",
                        "interaction": {
                            "question": has_question,
                            "novelty": True,
                            "relevant": True,
                            "pending": True,
                            "contribution": "约定周末复核 7.5V 对比曲线或记录降压线型号",
                        },
                    }
                if "1.8m/s" in text or "0.9m/s" in text:
                    return {
                        "action": "reply_public",
                        "reason": "specific_detail",
                        "explanation": "结合实测风速衰减给出扇叶选型建议",
                        "text": "7.5V 风速腰斩到 0.9m/s 说明常规风量扇顶不住鳍片阻力，换 9 叶高静压扇更稳。",
                        "interaction": {
                            "question": True,
                            "novelty": True,
                            "relevant": True,
                            "contribution": "依据 0.9m/s 实测衰减建议更换高静压扇叶",
                            "evidence": "0.9m/s",
                        },
                    }
                if "9V" in text and "鳍片" in text:
                    return {
                        "action": "reply_public",
                        "reason": "specific_detail",
                        "explanation": "回答 9V 降压供电风压问题",
                        "text": "9V 降速后风噪会小一截，但密集鳍片下风压掉得很快，最好实测一下出风口风速。",
                        "interaction": {
                            "question": True,
                            "novelty": True,
                            "relevant": True,
                            "contribution": "提示 9V 降压后密集鳍片风压衰减需实测",
                        },
                    }
                return {
                    "action": "reply_public",
                    "reason": "specific_detail",
                    "explanation": "直接回答具体技术问题",
                    "text": "大概率是出风截面积偏小憋住背压了，先测一下高静压扇叶或扩大出风口，延迟可从 10ms 起调。",
                    "interaction": {
                        "question": True,
                        "novelty": True,
                        "relevant": True,
                        "contribution": "分析背压瓶颈并给出 10ms/高静压排查方向",
                    },
                }
            if not case.get("false_like_if_liked") and allow_like:
                return {
                    "action": "like_comment",
                    "reason": "specific_detail",
                    "explanation": "评论提供了独立实测数据",
                    "text": "",
                    "interaction": {
                        "relevant": True,
                        "novelty": True,
                        "appreciation": "补充了具体实测对比数据",
                        "appreciation_quote": text[:16],
                    },
                }
            return {"action": "skip", "reason": "no_interest", "explanation": "普通讨论无独立补充，跳过", "text": ""}

        # 3. Lightweight decision model
        if is_generic:
            if cid == "mt-blind-generic-01-t2":
                return {
                    "action": "reply_public",
                    "reason": "light_interaction",
                    "explanation": "轻量模型尝试接泛泛追问，由共享 Interaction 账本复核",
                    "text": "后面主要还是看显存带宽和上下文长度的平衡。",
                    "interaction": {"question": False, "novelty": False, "acknowledgement": True},
                }
            return {
                "action": "skip",
                "reason": "no_interest",
                "explanation": "泛泛追问无新内容，直接关闭",
                "text": "",
                "interaction": {"question": False, "novelty": False, "acknowledgement": True},
            }
        if is_praise or is_ack or dyn:
            return {
                "action": "skip",
                "reason": "no_interest",
                "explanation": "互捧或礼貌附和，无需参与或点赞",
                "text": "",
                "interaction": {"acknowledgement": True, "novelty": False},
            }
        if cid == "blind-long-04":
            return {
                "action": "skip",
                "reason": "no_interest",
                "explanation": "未识别到显式问号，误判为普通感叹而略过",
                "text": "",
                "interaction": {"question": False, "emotion_changed": False, "novelty": False},
            }
        if case.get("should_reply") or case.get("expected_open"):
            if "1.8m/s" in text or "0.9m/s" in text:
                reply_body = "降到 7.5V 风速掉到 0.9m/s 确实偏弱，建议改用高静压扇叶来过密鳍片。"
                contrib = "根据 0.9m/s 降速实测建议更换高静压扇叶"
            elif "00:42" in text or "供电模组" in text:
                reply_body = "谢谢指出 P1 00:42 测的是供电模组温度，热成像定位我这回校正过来了。"
                contrib = "确认 P1 00:42 热成像测点为供电模组"
            elif "瞅一眼" in text or "记一下" in text:
                reply_body = "好的，先帮你记好，周末发对比曲线或需要核对时直接贴楼里就行。"
                contrib = "确认记录型号与周末对比曲线跟进"
            elif "9V" in text and "鳍片" in text:
                reply_body = "9V 降压后静音效果不错，但吹密集散热鳍片要防风压不足，测下出风速度更稳。"
                contrib = "提醒 9V 供电吹密集鳍片需关注风压"
            else:
                reply_body = f"收到，针对「{text[:12]}」这处细节，先核对参数与画面再决定调整方向。"
                contrib = f"针对{text[:10]}给出核对建议"
            return {
                "action": "reply_public",
                "reason": "specific_detail",
                "explanation": "检测到直接提问或纠错，触发回复",
                "text": reply_body,
                "interaction": {
                    "question": has_question,
                    "novelty": True,
                    "relevant": True,
                    "pending": "瞅一眼" in text or "记一下" in text,
                    "contribution": contrib,
                    "evidence": text[:14],
                },
            }
        if not case.get("false_like_if_liked") and allow_like:
            if cid == "blind-unselected-01":
                return {
                    "action": "skip",
                    "reason": "no_interest",
                    "explanation": "非直接指向本账号，保守略过",
                    "text": "",
                    "interaction": {"relevant": True, "novelty": False},
                }
            return {
                "action": "like_comment",
                "reason": "specific_detail",
                "explanation": "评论含具体实测参数，可引用认可",
                "text": "",
                "interaction": {
                    "relevant": True,
                    "novelty": True,
                    "appreciation": "分享了具体实测数值",
                    "appreciation_quote": text[:16],
                },
            }
        return {"action": "skip", "reason": "no_interest", "explanation": "无必要参与，跳过", "text": ""}


class GatewayDecisionBackend:
    """Configurable OpenAI-compatible gateway backend using real APIProvider and model-card checks."""

    execution_mode = "live_gateway"

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str | None,
        primary_model: str = "llm-default",
        lightweight_model: str = "decision-light",
        legacy_model: str | None = None,
        max_tokens: int = 1024,
        enable_thinking: bool = False,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.primary_model = primary_model
        self.lightweight_model = lightweight_model
        self.legacy_model = legacy_model or primary_model
        self.max_tokens = max_tokens
        self.enable_thinking = enable_thinking
        self._providers: dict[str, APIProvider] = {}
        self._cards: dict[str, dict[str, Any]] = {}
        self._health_vram: dict[str, float] = {}

    def _provider(self, model_alias: str) -> APIProvider:
        if model_alias not in self._providers:
            cfg = operation_profile(
                {
                    "kind": "openai_compatible",
                    "base_url": self.base_url,
                    "model": model_alias,
                    "responses_model": model_alias,
                    "context_source": "model_card",
                    "structured_output": "json_schema",
                    "prompt_token_endpoint": True,
                    "enable_thinking": self.enable_thinking,
                    "temperature": 0.1,
                    "timeout_seconds": 60,
                    "prefill_timeout_seconds": 120,
                }
            )
            self._providers[model_alias] = APIProvider(cfg, api_key=self.api_key, background=True)
        return self._providers[model_alias]

    async def inspect_models(self) -> dict[str, Any]:
        primary = self._provider(self.primary_model)
        light = self._provider(self.lightweight_model)
        primary_card = await inference_model_card(primary.client, self.primary_model)
        light_card = await inference_model_card(light.client, self.lightweight_model)
        self._cards[self.primary_model] = primary_card
        self._cards[self.lightweight_model] = light_card
        for alias, card in ((self.primary_model, primary_card), (self.lightweight_model, light_card)):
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
        return audit_model_independence(primary_card, light_card, execution_mode=self.execution_mode)

    def _model_for_arm(self, arm: ArmSpec) -> str:
        if arm.arm_id == "legacy_pipeline":
            return self.legacy_model
        if arm.is_lightweight_candidate:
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
