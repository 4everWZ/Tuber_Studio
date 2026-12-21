"""Orchestrator, Markdown report renderer, and CLI for 3-arm lightweight decision replay."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
from typing import Any

from tuber_studio.core.validation import endpoint, validate_api_key

from .arms import (
    GatewayDecisionBackend,
    OfflineWriteForbidder,
    SyntheticDecisionBackend,
    _load_whale_character,
    _seed_owner_on_character,
    build_arm_specs,
    run_candidate_stage_for_arm,
    run_multiturn_replay_for_arm,
    run_reply_stage_for_arm,
)
from .concurrency import run_live_concurrency_probe, run_synthetic_concurrency_probe
from .dataset import DEFAULT_DATASET_PATH, check_text_privacy, dataset_summary, load_and_validate_dataset
from .metrics import (
    build_blind_packet,
    compute_candidate_stage_metrics,
    compute_multiturn_metrics,
    compute_reply_stage_metrics,
    evaluate_adoption_gate,
)
from .models import ARM_NAMES


def resolve_gateway_config(
    *,
    gateway_url: str | None = None,
    api_key: str | None = None,
    token_file: Path | None = None,
    env: dict[str, str] | None = None,
) -> tuple[str, str]:
    environ = env if env is not None else os.environ
    raw_url = (gateway_url or environ.get("OMNI_GATEWAY_URL") or "").strip()
    if not raw_url:
        raise ValueError("Live gateway mode requires --gateway-url or OMNI_GATEWAY_URL")
    root = endpoint(raw_url)
    base_url = root if root.endswith("/v1") else root + "/v1"

    token = (api_key or environ.get("OMNI_STUDIO_TOKEN") or "").strip()
    file_path = token_file or (
        Path(environ["OMNI_CORE_TOKEN_FILE"].strip())
        if environ.get("OMNI_CORE_TOKEN_FILE", "").strip()
        else None
    )
    if token and file_path:
        raise ValueError("Choose one Studio credential source (token or token file)")
    if not token and file_path is not None:
        token = file_path.read_text(encoding="utf-8-sig").strip()
    if not token:
        raise ValueError("Live gateway mode requires --api-key / OMNI_STUDIO_TOKEN or OMNI_CORE_TOKEN_FILE")
    validate_api_key(token)
    return base_url, token


def _fmt_rate(metric: dict[str, Any] | None) -> str:
    if not isinstance(metric, dict) or metric.get("rate") is None:
        note = (metric or {}).get("note") or "无样本"
        return "无样本（0/0）" if note == "无样本" else str(note)
    return f"{metric['rate'] * 100:.2f}% ({metric['numerator']}/{metric['denominator']})"


def _fmt_delta(delta_obj: dict[str, Any] | None, field: str) -> str:
    if not isinstance(delta_obj, dict) or delta_obj.get(field) is None:
        return "无样本"
    val = float(delta_obj[field])
    sign = "+" if val > 0 else ""
    return f"{sign}{val:.4f}"


def _fmt_vram(vram_obj: dict[str, Any] | None) -> str:
    if not isinstance(vram_obj, dict) or not vram_obj.get("measured"):
        return "未实测"
    return f"{vram_obj['peak_mb']} MB"


def render_markdown_report(report: dict[str, Any]) -> str:
    mode = report["execution_mode"]
    summary = report["dataset_summary"]
    audit = report["model_independence_audit"]
    gate = report["adoption_gate"]
    blind_reply = report["reply_stage"]["blind"]["metrics"]
    dev_reply = report["reply_stage"]["dev"]["metrics"]
    blind_cand = report["candidate_stage"]["blind"]["metrics"]
    blind_mt = report["multiturn_replay"]["blind"]["metrics"]
    conc = report["concurrency_probe"]
    blind_pkt = report["blind_packet"]

    lines: list[str] = [
        "# 轻量决策模型独立实验报告（B 线）",
        "",
        f"- **实验套件**：`{summary['version']}`（历史选择不作为正确答案：`historical_selection_is_ground_truth=false`；开发集与盲评集按楼严格隔离）",
        f"- **运行模式**：`{mode}`（{'本地可复现合成对照，无真实设备/实机模型推理' if mode == 'synthetic_local' else '真实外部网关推理'}）",
        f"- **平台写入次数**：`{report['platform_writes_observed']}`（隔离临时 SQLite + 禁用平台写入替身）",
        f"- **独立模型校验（排除额外 LoRA 别名）**：`verified={audit['verified']}` / `is_lora_alias={audit['is_lora_alias']}`（原因：`{audit['reason']}`）",
        f"- **准入结论**：**{gate['verdict_zh']}**（`{gate['verdict']}`）",
        "",
    ]

    if gate["blocking_reasons"]:
        lines.append("> [!IMPORTANT]")
        lines.append("> 当前结论为**保留现有路径**，阻断原因如下：")
        for reason in gate["blocking_reasons"]:
            lines.append(f"> - {reason}")
        lines.append("")

    lines.extend(
        [
            "## 1. 冻结数据集与脱敏口径",
            "",
            "- 全部案例在改动前冻结可见上下文、动作权限与评审口径，使用合成 UID（`900000000000001`–`900000000000244`）、合成 BV 号（`BV1AQ0000001`–`BV1AQ0000013`）及稳定楼层代号，保留同人、同楼、同视频关系，不含任何真实凭据、运行库或个人标识。",
            "- 允许多个合理动作（`acceptable_actions` 列表）；分母为零的指标一律注明 `无样本`。",
            "",
            "| 数据划分 | 候选批次 / 条目 | 回复阶段样本数 | 独立楼层数 | 应回 / 重要应回 | 历史选择非正解数 | 多合理动作样本数 | 多轮回放楼数（泛泛追问轮） |",
            "| --- | --- | ---: | ---: | --- | ---: | ---: | --- |",
        ]
    )
    for split in ("dev", "blind"):
        cb = summary["candidate_batches"][split]
        rc = summary["reply_cases"][split]
        mt = summary["multiturn_threads"][split]
        lines.append(
            f"| `{split}` | {cb['batches']} 批 / {cb['candidates']} 条 | {rc['total']} | {rc['distinct_threads']} | "
            f"{rc['should_reply']} / {rc['critical_reply']} | {rc['historical_not_acceptable']} | "
            f"{rc['multi_acceptable']} | {mt['threads']} 楼（{mt['generic_followup_turns']} 轮） |"
        )

    lines.extend(
        [
            "",
            "覆盖桶分布（`blind` 盲评集）："
            + "、".join(f"`{k}`={v}" for k, v in sorted(summary["reply_cases"]["blind"]["buckets"].items()))
            + "。",
            "",
            "## 2. 复用的真实工坊决策函数",
            "",
            "- 候选阶段：`browsing_filter_reason`、`candidate_batch_schema`、`candidate_batch_plan`、`CandidateBatchPlan`。",
            "- 回复阶段：`bind_response_actors`、`_third_party_skip_reason`、`low_context_skip_reason`、`ResponseDecisionInput`、`response_schema`、`public_turn`、`public_interaction_context`、`apply_public_turn`、`Interaction.decide`、`Interaction.review_public_contribution`、`public_history`。",
            "- 并发排队：`OperationTurns`（`chat` / `priority` / `background` 车道）与 `APIProvider` / `inference_model_card`。",
            "",
            "## 3. 候选阶段偏好对比（Blind 集）",
            "",
            "| 组别 | 样本数 | 选入数 | 合理动作率 | 无效选入率 | 漏选率 | 作者 HHI 变化 | 桶分布 HHI 变化 | 每百条 Token | 延迟 P50 / P95 (ms) | 显存 |",
            "| --- | ---: | ---: | --- | --- | --- | ---: | ---: | ---: | --- | --- |",
        ]
    )
    for arm in ARM_NAMES:
        m = blind_cand[arm]
        t100 = m["tokens_per_100"]["total_per_100"]
        t100_str = "无样本" if t100 is None else f"{t100:.1f}"
        lat = m["latency_ms"]
        lat_str = "无样本" if lat["p50_ms"] is None else f"{lat['p50_ms']} / {lat['p95_ms']}"
        lines.append(
            f"| `{arm}` | {m['sample_count']} | {m['selected_count']} | "
            f"{_fmt_rate(m['acceptable_action_rate'])} | {_fmt_rate(m['invalid_participation_rate'])} | "
            f"{_fmt_rate(m['missed_selection_rate'])} | "
            f"{_fmt_delta(m['concentration_delta']['by_owner'], 'hhi_delta')} | "
            f"{_fmt_delta(m['concentration_delta']['by_bucket'], 'hhi_delta')} | "
            f"{t100_str} | {lat_str} | {_fmt_vram(m['vram_mb'])} |"
        )

    lines.extend(
        [
            "",
            "## 4. 回复阶段三组盲评对比（Blind 集）",
            "",
            f"匿名盲评包共生成 `{len(blind_pkt['blind_items'])}` 条打乱样本（随机种子 `{blind_pkt['seed']}`，盲评视图与 `key_map` 分离）。",
            "",
            "| 组别 | 样本数 | 合理动作率 | 无效参与率 | 误赞率（误赞/点赞） | 漏回率（漏回/应回） | 重要漏回率 | 视频 HHI 变化 | 人物 HHI 变化 | 每百条总 Token | 延迟 P50 / P95 (ms) | 显存 |",
            "| --- | ---: | --- | --- | --- | --- | --- | ---: | ---: | ---: | --- | --- |",
        ]
    )
    for arm in ARM_NAMES:
        m = blind_reply[arm]
        t100 = m["tokens_per_100"]["total_per_100"]
        t100_str = "无样本" if t100 is None else f"{t100:.1f}"
        lat = m["latency_ms"]
        lat_str = "无样本" if lat["p50_ms"] is None else f"{lat['p50_ms']} / {lat['p95_ms']}"
        lines.append(
            f"| `{arm}` | {m['sample_count']} | {_fmt_rate(m['acceptable_action_rate'])} | "
            f"{_fmt_rate(m['invalid_participation_rate'])} | {_fmt_rate(m['false_like_rate'])} | "
            f"{_fmt_rate(m['missed_reply_rate'])} | {_fmt_rate(m['critical_missed_reply_rate'])} | "
            f"{_fmt_delta(m['concentration_delta']['by_video'], 'hhi_delta')} | "
            f"{_fmt_delta(m['concentration_delta']['by_actor'], 'hhi_delta')} | "
            f"{t100_str} | {lat_str} | {_fmt_vram(m['vram_mb'])} |"
        )

    lines.extend(
        [
            "",
            "开发集（`dev`）回复阶段参照（仅用于开发期核对，不纳入准入判定）：",
            "",
            "| 组别 | 样本数 | 合理动作率 | 无效参与率 | 误赞率 | 漏回率 | 重要漏回率 |",
            "| --- | ---: | --- | --- | --- | --- | --- |",
        ]
    )
    for arm in ARM_NAMES:
        m = dev_reply[arm]
        lines.append(
            f"| `{arm}` | {m['sample_count']} | {_fmt_rate(m['acceptable_action_rate'])} | "
            f"{_fmt_rate(m['invalid_participation_rate'])} | {_fmt_rate(m['false_like_rate'])} | "
            f"{_fmt_rate(m['missed_reply_rate'])} | {_fmt_rate(m['critical_missed_reply_rate'])} |"
        )

    lines.extend(
        [
            "",
            "## 5. 多轮回放与泛泛追问占用核对（Blind 集）",
            "",
            "核对同一泛泛追问（如「然后呢？」「还有吗？」「再讲讲呗」「你觉得呢？」「展开说说」）是否持续占用回复机会，同时检查正常长聊是否漏回、反复互捧是否收敛：",
            "",
            "| 组别 | 泛泛追问占用率 | 最大连续泛泛追问回复数 | 正常长聊漏回率 | 反复互捧续聊率 |",
            "| --- | --- | ---: | --- | --- |",
        ]
    )
    for arm in ARM_NAMES:
        m = blind_mt[arm]
        lines.append(
            f"| `{arm}` | {_fmt_rate(m['generic_followup_occupancy_rate'])} | "
            f"{m['max_consecutive_generic_replies']} | "
            f"{_fmt_rate(m['normal_long_thread_miss_rate'])} | "
            f"{_fmt_rate(m['reciprocal_praise_continuation_rate'])} |"
        )

    lines.extend(
        [
            "",
            "## 6. 并发聊天与语音负载下的排队影响",
            "",
            f"- 执行模式：`{conc['execution_mode']}`；实机测量：`{conc['measured_on_device']}`；可承受判定：`{conc['acceptable']}`（`{conc['reason']}`）。",
            "",
            "| 拓扑 | Chat P50 / P95 (ms) | Chat 最大排队 (ms) | Voice P50 / P95 (ms) | Voice 最大排队 (ms) | Decision P50 / P95 (ms) |",
            "| --- | --- | ---: | --- | ---: | --- |",
        ]
    )
    for label, block in (
        ("基线：主模型共享槽位", conc["baseline"]),
        ("对照组：增加额外轻量决策模型", conc["with_lightweight_model"]),
    ):
        c_l, v_l, d_l = block["chat"], block["voice"], block["decision"]
        lines.append(
            f"| {label} | {c_l['p50_ms']} / {c_l['p95_ms']} | {c_l['max_queue_ms']} | "
            f"{v_l['p50_ms']} / {v_l['p95_ms']} | {v_l['max_queue_ms']} | "
            f"{d_l['p50_ms']} / {d_l['p95_ms']} |"
        )
    if conc.get("note"):
        lines.append("")
        lines.append(f"说明：{conc['note']}")

    lines.extend(
        [
            "",
            "## 7. 三组分歧与失败案例（Blind 集）",
            "",
            f"- 三组分歧案例数：`{len(blind_pkt['disagreements'])}`",
            f"- 失败/不合规记录数（含所有三组）：`{len(blind_pkt['failure_cases'])}`",
            "",
            "### 典型分歧案例",
            "",
            "| Case ID | 桶 | 历史选择（非正解） | 合理动作集合 | `legacy_pipeline` | `improved_primary` | `lightweight_decision` |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for item in blind_pkt["disagreements"][:12]:
        acts = item["actions_by_arm"]
        lines.append(
            f"| `{item['case_id']}` | `{item['bucket']}` | `{item['historical_selection']}` | "
            f"`{', '.join(item['acceptable_actions'])}` | `{acts.get('legacy_pipeline', '')}` | "
            f"`{acts.get('improved_primary', '')}` | `{acts.get('lightweight_decision', '')}` |"
        )

    lines.extend(
        [
            "",
            "### 失败案例摘录（`improved_primary` 与 `lightweight_decision` 优先列示）",
            "",
            "| Case ID | 组别 | 桶 | 实际动作 | 合理动作 | 失败类型 | 原因 |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    prioritized_failures = sorted(
        blind_pkt["failure_cases"],
        key=lambda f: (0 if f["arm"] != "legacy_pipeline" else 1, f["case_id"]),
    )
    for fail in prioritized_failures[:12]:
        tags = []
        if fail["invalid_participation"]:
            tags.append("无效参与")
        if fail["false_like"]:
            tags.append("误赞")
        if fail["critical_missed_reply"]:
            tags.append("重要漏回")
        elif fail["missed_reply"]:
            tags.append("漏回")
        if not tags:
            tags.append("不在合理动作集")
        reason = str(fail["reason"] or "").replace("|", "/")[:80]
        lines.append(
            f"| `{fail['case_id']}` | `{fail['arm']}` | `{fail['bucket']}` | `{fail['final_action']}` | "
            f"`{', '.join(fail['acceptable_actions'])}` | {'、'.join(tags)} | {reason} |"
        )

    lines.extend(
        [
            "",
            "## 8. 真实模型版本、未测项与另仓网关接口需求",
            "",
            f"- **模型版本实报**：主模型 `{audit['primary_model']}`（底模标识：`{audit['primary_base_identity']}`）；轻量候选 `{audit['lightweight_model']}`（底模标识：`{audit['lightweight_base_identity']}`）。",
            "- **未测项（当前未虚报）**：",
            "  - 未在真实工作站/推理设备上执行实时模型推理；真实模型版本、每百条真实 token 消耗、实机 P50/P95 延迟与峰值显存（`vram_mb`）均标注为**未实测**。",
            "  - 未在真实网关上执行高并发语音 + 聊天 + 轻量决策混合压测。",
            "  - 未读取真实生产运行库或私有凭据，未执行任何真实平台写入。",
            "- **对 `omni-avatar-api`（`exp/decision-inference` 分支）的最小接口需求**（网关不保存任何社交策略）：",
            "  1. `GET /v1/models` 每个模型对象显式返回 `base_model`、`model_version`、`is_lora`、`parent`（若为额外 LoRA 别名则标 `is_lora: true` 与 `parent`，供工坊评测程序机械拦截，禁止将 LoRA 别名计作独立模型结果）。",
            "  2. `GET /v1/models` 或 `GET /healthz` 可选返回各已加载模型的当前/峰值显存 `vram_mb` 与共享队列深度/等待耗时，供并发负载对照自动采集。",
            "  3. `POST /v1/chat/completions` 与 `/llm/v1/chat/completions` 按配置模型别名支持 `json_schema` / `structural_tag` 结构化输出并稳定返回真实 `usage`（`prompt_tokens`、`completion_tokens`、`total_tokens`）。",
            "",
            "## 9. 可复跑命令",
            "",
            "本地离线合成对照（零凭据、零网络、零平台写入）：",
            "",
            "```powershell",
            "uv run --locked python -m evaluations.operations.decision_replay --mode synthetic --out-md evaluations/results/20261221-lightweight-decision-replay.md",
            "```",
            "",
            "接入已授权可配置网关执行真实三组盲评与并发排队探测（需在进程环境提供 `OMNI_GATEWAY_URL` 及 `OMNI_STUDIO_TOKEN` 或 `OMNI_CORE_TOKEN_FILE`）：",
            "",
            "```powershell",
            "uv run --locked python -m evaluations.operations.decision_replay --mode live_gateway --primary-model llm-default --lightweight-model decision-light --out-md tmp/live-decision-replay.md --out-json tmp/live-decision-replay.json --blind-out tmp/live-blind-review.json",
            "```",
            "",
        ]
    )
    return "\n".join(lines)


async def run_decision_replay(
    *,
    mode: str = "synthetic",
    dataset_path: Path = DEFAULT_DATASET_PATH,
    primary_model: str = "llm-default",
    lightweight_model: str = "decision-light",
    legacy_model: str | None = None,
    voice_model: str | None = None,
    gateway_url: str | None = None,
    api_key: str | None = None,
    token_file: Path | None = None,
    blind_seed: int = 20261221,
    out_md: Path | None = None,
    out_json: Path | None = None,
    blind_out: Path | None = None,
    backend_override: Any | None = None,
    concurrency_override: Any | None = None,
) -> dict[str, Any]:
    if mode not in {"synthetic", "live_gateway"}:
        raise ValueError(f"Unsupported mode: {mode!r}")

    dataset = load_and_validate_dataset(dataset_path)
    summary = dataset_summary(dataset)
    self_actor = dataset["self_actor"]
    owner_uid = dataset["owner_uid"]
    _, whale = _load_whale_character()
    whale = _seed_owner_on_character(whale, owner_uid)
    platform_guard = OfflineWriteForbidder(str(self_actor["account_uid"]))
    arms = build_arm_specs(
        primary_model=primary_model,
        lightweight_model=lightweight_model,
        legacy_model=legacy_model,
    )

    if backend_override is not None:
        backend = backend_override
        resolved_gateway: tuple[str, str] | None = None
    elif mode == "live_gateway":
        resolved_gateway = resolve_gateway_config(
            gateway_url=gateway_url,
            api_key=api_key,
            token_file=token_file,
        )
        backend = GatewayDecisionBackend(
            base_url=resolved_gateway[0],
            api_key=resolved_gateway[1],
            primary_model=primary_model,
            lightweight_model=lightweight_model,
            legacy_model=legacy_model,
        )
    else:
        resolved_gateway = None
        backend = SyntheticDecisionBackend(
            primary_alias=primary_model,
            lightweight_alias=lightweight_model,
        )

    try:
        model_audit = await backend.inspect_models()

        candidate_stage: dict[str, Any] = {}
        reply_stage: dict[str, Any] = {}
        multiturn_replay: dict[str, Any] = {}

        for split in ("dev", "blind"):
            split_batches = [b for b in dataset["candidate_batches"] if b["split"] == split]
            split_replies = [c for c in dataset["reply_cases"] if c["split"] == split]
            split_mt = [t for t in dataset["multiturn_threads"] if t["split"] == split]

            cand_records_by_arm: dict[str, list[dict[str, Any]]] = {}
            cand_metrics_by_arm: dict[str, dict[str, Any]] = {}
            reply_records_by_arm: dict[str, list[dict[str, Any]]] = {}
            reply_metrics_by_arm: dict[str, dict[str, Any]] = {}
            mt_runs_by_arm: dict[str, list[dict[str, Any]]] = {}
            mt_metrics_by_arm: dict[str, dict[str, Any]] = {}

            for arm_name in ARM_NAMES:
                arm = arms[arm_name]
                c_recs, c_usages = await run_candidate_stage_for_arm(arm, split_batches, backend, whale)
                cand_records_by_arm[arm_name] = c_recs
                cand_metrics_by_arm[arm_name] = compute_candidate_stage_metrics(c_recs, c_usages)

                r_recs = await run_reply_stage_for_arm(
                    arm,
                    split_replies,
                    self_actor=self_actor,
                    owner_uid=owner_uid,
                    backend=backend,
                )
                reply_records_by_arm[arm_name] = r_recs
                reply_metrics_by_arm[arm_name] = compute_reply_stage_metrics(r_recs)

                mt_runs = await run_multiturn_replay_for_arm(
                    arm,
                    split_mt,
                    self_actor=self_actor,
                    owner_uid=owner_uid,
                    backend=backend,
                )
                mt_runs_by_arm[arm_name] = mt_runs
                mt_metrics_by_arm[arm_name] = compute_multiturn_metrics(mt_runs)

            candidate_stage[split] = {"metrics": cand_metrics_by_arm, "records": cand_records_by_arm}
            reply_stage[split] = {"metrics": reply_metrics_by_arm, "records": reply_records_by_arm}
            multiturn_replay[split] = {"metrics": mt_metrics_by_arm, "threads": mt_runs_by_arm}

        if concurrency_override is not None:
            concurrency_result = await concurrency_override()
        elif mode == "live_gateway" and resolved_gateway is not None:
            concurrency_result = await run_live_concurrency_probe(
                base_url=resolved_gateway[0],
                api_key=resolved_gateway[1],
                primary_model=primary_model,
                lightweight_model=lightweight_model,
                voice_model=voice_model,
            )
        else:
            concurrency_result = await run_synthetic_concurrency_probe()
    finally:
        await backend.close()

    blind_packet = build_blind_packet(reply_stage["blind"]["records"], seed=blind_seed)
    adoption_gate = evaluate_adoption_gate(
        execution_mode=backend.execution_mode,
        model_audit=model_audit,
        blind_reply_metrics=reply_stage["blind"]["metrics"],
        blind_multiturn_metrics=multiturn_replay["blind"]["metrics"],
        concurrency_result=concurrency_result,
    )

    report = {
        "version": "decision-replay-report-v1",
        "execution_mode": backend.execution_mode,
        "platform_writes_observed": platform_guard.writes,
        "dataset_summary": summary,
        "model_independence_audit": model_audit,
        "candidate_stage": candidate_stage,
        "reply_stage": reply_stage,
        "multiturn_replay": multiturn_replay,
        "concurrency_probe": concurrency_result,
        "blind_packet": blind_packet,
        "adoption_gate": adoption_gate,
    }

    json_text = json.dumps(report, ensure_ascii=False, indent=2)
    md_text = render_markdown_report(report)
    check_text_privacy(json_text, label="decision-replay.json")
    check_text_privacy(md_text, label="decision-replay.md")

    if out_json is not None:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json_text + "\n", encoding="utf-8")
    if out_md is not None:
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(md_text, encoding="utf-8")
    if blind_out is not None:
        blind_only = {
            "version": "decision-replay-blind-sheet-v1",
            "seed": blind_packet["seed"],
            "blind_items": blind_packet["blind_items"],
        }
        blind_text = json.dumps(blind_only, ensure_ascii=False, indent=2)
        check_text_privacy(blind_text, label="decision-replay-blind.json")
        blind_out.parent.mkdir(parents=True, exist_ok=True)
        blind_out.write_text(blind_text + "\n", encoding="utf-8")

    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="3-arm lightweight decision replay & blind evaluator")
    parser.add_argument("--mode", choices=("synthetic", "live_gateway"), default="synthetic")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET_PATH)
    parser.add_argument("--primary-model", default="llm-default")
    parser.add_argument("--lightweight-model", default="decision-light")
    parser.add_argument("--legacy-model", default=None)
    parser.add_argument("--voice-model", default=None)
    parser.add_argument("--gateway-url", default=None)
    parser.add_argument("--api-key", default=None)
    parser.add_argument("--token-file", type=Path, default=None)
    parser.add_argument("--blind-seed", type=int, default=20261221)
    parser.add_argument("--out-md", type=Path, default=None)
    parser.add_argument("--out-json", type=Path, default=None)
    parser.add_argument("--blind-out", type=Path, default=None)
    args = parser.parse_args(argv)

    report = asyncio.run(
        run_decision_replay(
            mode=args.mode,
            dataset_path=args.dataset,
            primary_model=args.primary_model,
            lightweight_model=args.lightweight_model,
            legacy_model=args.legacy_model,
            voice_model=args.voice_model,
            gateway_url=args.gateway_url,
            api_key=args.api_key,
            token_file=args.token_file,
            blind_seed=args.blind_seed,
            out_md=args.out_md,
            out_json=args.out_json,
            blind_out=args.blind_out,
        )
    )
    summary = {
        "execution_mode": report["execution_mode"],
        "platform_writes_observed": report["platform_writes_observed"],
        "verdict": report["adoption_gate"]["verdict"],
        "blind_samples": report["reply_stage"]["blind"]["metrics"]["improved_primary"]["sample_count"],
        "disagreements": len(report["blind_packet"]["disagreements"]),
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 0
