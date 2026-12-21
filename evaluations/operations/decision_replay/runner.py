"""Orchestrator, Markdown report renderer, proposal freeze/replay, and CLI."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
from typing import Any

from tuber_studio.core.config import omni_base
from tuber_studio.core.validation import validate_api_key

from .arms import (
    OfflineWriteForbidder,
    _load_whale_character,
    _seed_owner_on_character,
    build_arm_specs,
    run_candidate_stage_for_arm,
    run_multiturn_replay_for_arm,
    run_reply_stage_for_arm,
)
from .backends import FrozenProposalBackend, GatewayDecisionBackend, PipelineFixtureBackend
from .concurrency import run_fixture_concurrency_probe, run_live_concurrency_probe
from .dataset import DEFAULT_DATASET_PATH, check_text_privacy, dataset_summary, load_and_validate_dataset
from .metrics import (
    build_blind_packet,
    compute_candidate_stage_metrics,
    compute_multiturn_metrics,
    compute_reply_stage_metrics,
    diff_replay_reports,
    evaluate_adoption_gate,
    missing_arm_metrics,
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
    base_url = omni_base(raw_url)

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
    return f"{'+' if val > 0 else ''}{val:.4f}"


def _fmt_tokens(tok_obj: dict[str, Any] | None) -> str:
    if not isinstance(tok_obj, dict) or not tok_obj.get("measured") or tok_obj.get("total_per_100") is None:
        return str((tok_obj or {}).get("note") or "未测")
    return f"{tok_obj['total_per_100']:.1f}"


def _fmt_latency(lat_obj: dict[str, Any] | None) -> str:
    if not isinstance(lat_obj, dict) or not lat_obj.get("measured") or lat_obj.get("p50_ms") is None:
        return str((lat_obj or {}).get("note") or "未测")
    return f"{lat_obj['p50_ms']} / {lat_obj['p95_ms']}"


def _fmt_vram(vram_obj: dict[str, Any] | None) -> str:
    if not isinstance(vram_obj, dict) or not vram_obj.get("measured"):
        return "未测"
    return f"{vram_obj['peak_mb']} MB"


def _slice_dataset(
    dataset: dict[str, Any],
    *,
    splits: tuple[str, ...],
    max_batches: int | None,
    max_cases: int | None,
    max_threads: int | None,
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    sliced: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for split in splits:
        batches = [b for b in dataset["candidate_batches"] if b["split"] == split]
        cases = [c for c in dataset["reply_cases"] if c["split"] == split]
        threads = [t for t in dataset["multiturn_threads"] if t["split"] == split]
        if max_batches is not None:
            batches = batches[:max_batches]
        if max_cases is not None:
            cases = cases[:max_cases]
        if max_threads is not None:
            threads = threads[:max_threads]
        sliced[split] = {"batches": batches, "cases": cases, "threads": threads}
    return sliced


def render_markdown_report(report: dict[str, Any]) -> str:
    mode = report["execution_mode"]
    summary = report["dataset_summary"]
    audit = report["model_independence_audit"]
    gate = report["adoption_gate"]
    active_arms = report["active_arms"]
    conc = report["concurrency_probe"]
    blind_pkt = report["blind_packet"]
    splits_run = report["splits_run"]
    primary_split = "blind" if "blind" in splits_run else splits_run[0]
    reply_metrics = report["reply_stage"][primary_split]["metrics"]
    cand_metrics = report["candidate_stage"][primary_split]["metrics"]
    mt_metrics = report["multiturn_replay"][primary_split]["metrics"]

    mode_desc = {
        "fixture_pipeline": "统一确定性数据链路夹具（仅验证数据链路与工坊护栏接线；不产出真实 token、延迟、显存或模型优劣）",
        "live_gateway": "真实外部可配置网关推理",
        "replay_proposals": "冻结提案跨版本重放（复用已导出的原始提案，对比不同代码版本护栏与决策差异）",
    }.get(mode, mode)

    lines: list[str] = [
        "# 轻量决策模型独立实验与链路验证报告（B 线）",
        "",
        f"- **实验套件**：`{summary['version']}`（历史选择不作为正确答案：`historical_selection_is_ground_truth=false`；开发集与盲评集按楼严格隔离）",
        f"- **运行模式**：`{mode}` —— {mode_desc}",
        f"- **本次执行组别**：`{', '.join(active_arms)}`（缺失/未执行组：`{', '.join(report['missing_arms']) or '无'}`）",
        f"- **平台写入次数**：`{report['platform_writes_observed']}`（隔离临时 SQLite + 禁用平台写入替身）",
        f"- **独立模型校验（排除额外 LoRA 别名 / 缺失模型）**：`verified={audit['verified']}` / `lightweight_present={audit['lightweight_present']}` / `is_lora_alias={audit['is_lora_alias']}`（原因：`{audit['reason']}`）",
        f"- **准入结论**：**{gate['verdict_zh']}**（`{gate['verdict']}`）",
        "",
    ]

    if gate["blocking_reasons"]:
        lines.append("> [!IMPORTANT]")
        lines.append("> 阻断原因与边界说明：")
        for reason in gate["blocking_reasons"]:
            lines.append(f"> - {reason}")
        lines.append("")

    lines.extend(
        [
            "## 1. 口径与消融命名说明",
            "",
            "- `ablation_unguarded_primary` 是**当前代码上的主模型消融对照（关闭结构化护栏与 `Interaction` 复核）**，**不代表真实历史老版本**。",
            "- 若需在两个真实代码版本之间对比决策差异，应先使用 `--export-proposals tmp/frozen-proposals.json` 冻结主模型原始提案，再在另一版本执行 `--replay-proposals tmp/frozen-proposals.json` 对比同一批提案的实际决策输出。",
            "- 当网关仅部署主模型、独立轻量模型未就绪时，`live_gateway` 仅运行 `ablation_unguarded_primary` 与 `guarded_primary`，将 `lightweight_decision` 显式标为 `missing_model` 并禁止给出轻量模型接入结论。",
            "- `fixture_pipeline` 模式对所有组使用完全相同的统一确定性夹具（不按 `case_id`、BV 或盲评标签编造模型差异），且所有 token、延迟与显存字段均保持未测，仅用于验证数据链路、真实工坊决策函数接线与零平台写入。",
            "",
            "## 2. 冻结数据集摘要（零真实标识）",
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
            "## 3. 候选阶段结果（`" + primary_split + "` 集）",
            "",
            "| 组别 | 状态 | 样本数 | 选入数 | 合理动作率 | 无效选入率 | 漏选率 | 作者 HHI 变化 | 每百条 Token | 延迟 P50 / P95 (ms) | 显存 |",
            "| --- | --- | ---: | ---: | --- | --- | --- | ---: | --- | --- | --- |",
        ]
    )
    for arm in ARM_NAMES:
        m = cand_metrics[arm]
        if m.get("status") == "missing_model":
            lines.append(f"| `{arm}` | `missing_model` | 0 | - | 未执行 | 未执行 | 未执行 | - | 未测 | 未测 | 未测 |")
            continue
        lines.append(
            f"| `{arm}` | `evaluated` | {m['sample_count']} | {m['selected_count']} | "
            f"{_fmt_rate(m['acceptable_action_rate'])} | {_fmt_rate(m['invalid_participation_rate'])} | "
            f"{_fmt_rate(m['missed_selection_rate'])} | "
            f"{_fmt_delta(m['concentration_delta']['by_owner'], 'hhi_delta')} | "
            f"{_fmt_tokens(m['tokens_per_100'])} | {_fmt_latency(m['latency_ms'])} | {_fmt_vram(m['vram_mb'])} |"
        )

    lines.extend(
        [
            "",
            f"## 4. 回复阶段对比（`{primary_split}` 集）",
            "",
            f"匿名盲评包共生成 `{len(blind_pkt['blind_items'])}` 条打乱样本（参与盲评组：`{', '.join(blind_pkt['active_arms'])}`；缺失未参与：`{', '.join(blind_pkt['skipped_arms']) or '无'}`；种子 `{blind_pkt['seed']}`）。",
            "",
            "| 组别 | 状态 | 样本数 | 合理动作率 | 无效参与率 | 误赞率（误赞/点赞） | 漏回率（漏回/应回） | 重要漏回率 | 视频 HHI 变化 | 人物 HHI 变化 | 每百条 Token | 延迟 P50 / P95 (ms) | 显存 |",
            "| --- | --- | ---: | --- | --- | --- | --- | --- | ---: | ---: | --- | --- | --- |",
        ]
    )
    for arm in ARM_NAMES:
        m = reply_metrics[arm]
        if m.get("status") == "missing_model":
            lines.append(
                f"| `{arm}` | `missing_model` | 0 | 未执行 | 未执行 | 未执行 | 未执行 | 未执行 | - | - | 未测 | 未测 | 未测 |"
            )
            continue
        lines.append(
            f"| `{arm}` | `evaluated` | {m['sample_count']} | {_fmt_rate(m['acceptable_action_rate'])} | "
            f"{_fmt_rate(m['invalid_participation_rate'])} | {_fmt_rate(m['false_like_rate'])} | "
            f"{_fmt_rate(m['missed_reply_rate'])} | {_fmt_rate(m['critical_missed_reply_rate'])} | "
            f"{_fmt_delta(m['concentration_delta']['by_video'], 'hhi_delta')} | "
            f"{_fmt_delta(m['concentration_delta']['by_actor'], 'hhi_delta')} | "
            f"{_fmt_tokens(m['tokens_per_100'])} | {_fmt_latency(m['latency_ms'])} | {_fmt_vram(m['vram_mb'])} |"
        )

    lines.extend(
        [
            "",
            f"## 5. 多轮回放与泛泛追问占用核对（`{primary_split}` 集）",
            "",
            "| 组别 | 状态 | 泛泛追问占用率 | 最大连续泛泛追问回复数 | 正常长聊漏回率 | 反复互捧续聊率 |",
            "| --- | --- | --- | ---: | --- | --- |",
        ]
    )
    for arm in ARM_NAMES:
        m = mt_metrics[arm]
        if m.get("status") == "missing_model":
            lines.append(f"| `{arm}` | `missing_model` | 未执行 | - | 未执行 | 未执行 |")
            continue
        lines.append(
            f"| `{arm}` | `evaluated` | {_fmt_rate(m['generic_followup_occupancy_rate'])} | "
            f"{m['max_consecutive_generic_replies']} | "
            f"{_fmt_rate(m['normal_long_thread_miss_rate'])} | "
            f"{_fmt_rate(m['reciprocal_praise_continuation_rate'])} |"
        )

    lines.extend(
        [
            "",
            "## 6. 并发聊天与语音负载核验",
            "",
            f"- 执行模式：`{conc.get('execution_mode')}`；实机测量：`{conc.get('measured_on_device')}`；可承受判定：`{conc.get('acceptable')}`（`{conc.get('reason')}`）。",
        ]
    )
    if conc.get("note"):
        lines.append(f"- 说明：{conc['note']}")

    lines.extend(
        [
            "",
            f"## 7. 组间分歧与未通过样本摘录（`{primary_split}` 集）",
            "",
            f"- 组间分歧数：`{len(blind_pkt['disagreements'])}`（仅比较实际执行组）",
            f"- 不合规/护栏拦截待查记录数：`{len(blind_pkt['failure_cases'])}`",
            "",
            "| Case ID | 桶 | 历史选择（非正解） | 合理动作集合 | "
            + " | ".join(f"`{arm}`" for arm in active_arms)
            + " |",
            "| --- | --- | --- | --- | " + " | ".join("---" for _ in active_arms) + " |",
        ]
    )
    for item in blind_pkt["disagreements"][:12]:
        acts = item["actions_by_arm"]
        cols = " | ".join(f"`{acts.get(arm, '-')}`" for arm in active_arms)
        lines.append(
            f"| `{item['case_id']}` | `{item['bucket']}` | `{item['historical_selection']}` | "
            f"`{', '.join(item['acceptable_actions'])}` | {cols} |"
        )

    next_sec = 8
    if report.get("version_diff"):
        vd = report["version_diff"]
        lines.extend(
            [
                "",
                f"## {next_sec}. 跨版本同一提案决策差异",
                "",
                f"- 对比组：`{vd['arm']}` / 划分：`{vd['split']}` / 共对比 `{vd['compared_cases']}` 条 / 变化 `{vd['changed_count']}` 条。",
            ]
        )
        next_sec += 1

    lines.extend(
        [
            "",
            f"## {next_sec}. 模型状态、未测项与另仓接口需求",
            "",
            f"- **模型卡状态**：主模型 `{audit['primary_model']}`（底模：`{audit['primary_base_identity']}`）；轻量候选 `{audit['lightweight_model']}`（就绪：`{audit['lightweight_present']}`，底模：`{audit['lightweight_base_identity']}`）。",
            "- **未测项（严禁虚报）**：未在真实工作站运行实时模型推理、真实 token/延迟/显存测量或真实并发语音/聊天压测；当前夹具运行不证明任何模型优劣。",
            "- **对 `omni-avatar-api`（`exp/decision-inference` 分支）的最小接口需求**（网关不保存社交策略）：",
            "  1. `GET /llm/v1/models`（或 `/v1/models`）每项返回 `base_model`、`model_version`、`is_lora`、`parent`，用于机械拦截额外 LoRA 别名。",
            "  2. `GET /llm/v1/models` 或 `GET /healthz` 可选返回 `vram_mb` 与队列等待遥测。",
            "  3. `POST /llm/v1/chat/completions` 对独立轻量模型别名稳定支持 `json_schema` 并返回真实 `usage`。",
            "",
            f"## {next_sec + 1}. 可复跑命令",
            "",
            "1) 离线数据链路夹具验证（零凭据、零网络、零平台写入）：",
            "",
            "```powershell",
            "uv run --locked python -m evaluations.operations.decision_replay --mode fixture --out-md evaluations/results/20261221-lightweight-decision-replay.md",
            "```",
            "",
            "2) 真实网关冒烟（仅主模型可用时自动跳过缺失的轻量组，限制少量样本并导出冻结提案到 `tmp/`）：",
            "",
            "```powershell",
            "uv run --locked python -m evaluations.operations.decision_replay --mode live_gateway --primary-model llm-default --splits blind --max-cases 4 --max-batches 1 --max-threads 1 --skip-concurrency --export-proposals tmp/primary-proposals.json --out-md tmp/live-smoke.md --out-json tmp/live-smoke.json",
            "```",
            "",
            "3) 跨代码版本重放同一批冻结提案并对比差异：",
            "",
            "```powershell",
            "uv run --locked python -m evaluations.operations.decision_replay --mode replay_proposals --replay-proposals tmp/primary-proposals.json --compare-report tmp/live-smoke.json --out-md tmp/version-b-replay.md --out-json tmp/version-b-replay.json",
            "```",
            "",
        ]
    )
    return "\n".join(lines)


async def run_decision_replay(
    *,
    mode: str = "fixture",
    dataset_path: Path = DEFAULT_DATASET_PATH,
    splits: str = "all",
    max_batches: int | None = None,
    max_cases: int | None = None,
    max_threads: int | None = None,
    skip_concurrency: bool = False,
    primary_model: str = "llm-default",
    lightweight_model: str | None = None,
    voice_model: str = "omni-default",
    gateway_url: str | None = None,
    api_key: str | None = None,
    token_file: Path | None = None,
    blind_seed: int = 20261221,
    export_proposals: Path | None = None,
    replay_proposals: Path | None = None,
    compare_report: Path | None = None,
    out_md: Path | None = None,
    out_json: Path | None = None,
    blind_out: Path | None = None,
    backend_override: Any | None = None,
    concurrency_override: Any | None = None,
) -> dict[str, Any]:
    if replay_proposals is not None and mode == "fixture":
        mode = "replay_proposals"
    if mode not in {"fixture", "live_gateway", "replay_proposals"}:
        raise ValueError(f"Unsupported mode: {mode!r}")
    if splits not in {"all", "blind", "dev"}:
        raise ValueError(f"Unsupported splits: {splits!r}")
    selected_splits: tuple[str, ...] = ("dev", "blind") if splits == "all" else (splits,)

    dataset = load_and_validate_dataset(dataset_path)
    summary = dataset_summary(dataset)
    sliced = _slice_dataset(
        dataset,
        splits=selected_splits,
        max_batches=max_batches,
        max_cases=max_cases,
        max_threads=max_threads,
    )
    self_actor = dataset["self_actor"]
    owner_uid = dataset["owner_uid"]
    _, whale = _load_whale_character()
    whale = _seed_owner_on_character(whale, owner_uid)
    platform_guard = OfflineWriteForbidder(str(self_actor["account_uid"]))
    arms = build_arm_specs(primary_model=primary_model, lightweight_model=lightweight_model)

    resolved_gateway: tuple[str, str] | None = None
    if backend_override is not None:
        backend = backend_override
    elif mode == "live_gateway":
        resolved_gateway = resolve_gateway_config(
            gateway_url=gateway_url,
            api_key=api_key,
            token_file=token_file,
        )
        backend = GatewayDecisionBackend(
            gateway_url=resolved_gateway[0],
            api_key=resolved_gateway[1],
            primary_model=primary_model,
            lightweight_model=lightweight_model,
            voice_model=voice_model,
        )
    elif mode == "replay_proposals":
        if replay_proposals is None:
            raise ValueError("replay_proposals mode requires --replay-proposals PATH")
        backend = FrozenProposalBackend(replay_proposals)
    else:
        backend = PipelineFixtureBackend()

    proposal_store: dict[str, Any] = {}
    try:
        model_audit = await backend.inspect_models()
        active_arms = backend.available_arms(arms)
        missing_arms = [arm for arm in ARM_NAMES if arm not in active_arms]

        candidate_stage: dict[str, Any] = {}
        reply_stage: dict[str, Any] = {}
        multiturn_replay: dict[str, Any] = {}

        for split in selected_splits:
            split_batches = sliced[split]["batches"]
            split_replies = sliced[split]["cases"]
            split_mt = sliced[split]["threads"]

            cand_records_by_arm: dict[str, list[dict[str, Any]]] = {}
            cand_metrics_by_arm: dict[str, dict[str, Any]] = {}
            reply_records_by_arm: dict[str, list[dict[str, Any]]] = {}
            reply_metrics_by_arm: dict[str, dict[str, Any]] = {}
            mt_runs_by_arm: dict[str, list[dict[str, Any]]] = {}
            mt_metrics_by_arm: dict[str, dict[str, Any]] = {}

            for arm_name in ARM_NAMES:
                if arm_name not in active_arms:
                    reason = model_audit.get("reason") or "lightweight_model_unavailable_on_gateway"
                    cand_records_by_arm[arm_name] = []
                    cand_metrics_by_arm[arm_name] = missing_arm_metrics(reason)
                    reply_records_by_arm[arm_name] = []
                    reply_metrics_by_arm[arm_name] = missing_arm_metrics(reason)
                    mt_runs_by_arm[arm_name] = []
                    mt_metrics_by_arm[arm_name] = missing_arm_metrics(reason)
                    continue

                arm = arms[arm_name]
                c_recs, c_usages = await run_candidate_stage_for_arm(
                    arm, split_batches, backend, whale, proposal_store=proposal_store
                )
                cand_records_by_arm[arm_name] = c_recs
                cand_metrics_by_arm[arm_name] = compute_candidate_stage_metrics(c_recs, c_usages)

                r_recs = await run_reply_stage_for_arm(
                    arm,
                    split_replies,
                    self_actor=self_actor,
                    owner_uid=owner_uid,
                    backend=backend,
                    proposal_store=proposal_store,
                )
                reply_records_by_arm[arm_name] = r_recs
                reply_metrics_by_arm[arm_name] = compute_reply_stage_metrics(r_recs)

                mt_runs = await run_multiturn_replay_for_arm(
                    arm,
                    split_mt,
                    self_actor=self_actor,
                    owner_uid=owner_uid,
                    backend=backend,
                    proposal_store=proposal_store,
                )
                mt_runs_by_arm[arm_name] = mt_runs
                mt_metrics_by_arm[arm_name] = compute_multiturn_metrics(mt_runs)

            candidate_stage[split] = {"metrics": cand_metrics_by_arm, "records": cand_records_by_arm}
            reply_stage[split] = {"metrics": reply_metrics_by_arm, "records": reply_records_by_arm}
            multiturn_replay[split] = {"metrics": mt_metrics_by_arm, "threads": mt_runs_by_arm}

        if skip_concurrency:
            concurrency_result = {
                "execution_mode": backend.execution_mode,
                "measured_on_device": False,
                "acceptable": False,
                "reason": "concurrency_probe_skipped",
                "note": "本次冒烟通过 --skip-concurrency 跳过并发排队探测。",
            }
        elif concurrency_override is not None:
            concurrency_result = await concurrency_override()
        elif mode == "live_gateway" and resolved_gateway is not None:
            live_light = lightweight_model if "lightweight_decision" in active_arms else None
            concurrency_result = await run_live_concurrency_probe(
                gateway_url=resolved_gateway[0],
                api_key=resolved_gateway[1],
                primary_model=primary_model,
                lightweight_model=live_light,
                voice_model=voice_model,
            )
        else:
            concurrency_result = await run_fixture_concurrency_probe()
    finally:
        await backend.close()

    primary_split = "blind" if "blind" in selected_splits else selected_splits[0]
    blind_packet = build_blind_packet(reply_stage[primary_split]["records"], seed=blind_seed)
    gate_reply_metrics = (
        reply_stage["blind"]["metrics"]
        if "blind" in reply_stage
        else {arm: missing_arm_metrics("blind_split_not_run") for arm in ARM_NAMES}
    )
    gate_mt_metrics = (
        multiturn_replay["blind"]["metrics"]
        if "blind" in multiturn_replay
        else {arm: missing_arm_metrics("blind_split_not_run") for arm in ARM_NAMES}
    )
    adoption_gate = evaluate_adoption_gate(
        execution_mode=backend.execution_mode,
        model_audit=model_audit,
        blind_reply_metrics=gate_reply_metrics,
        blind_multiturn_metrics=gate_mt_metrics,
        concurrency_result=concurrency_result,
    )

    report: dict[str, Any] = {
        "version": "decision-replay-report-v2",
        "execution_mode": backend.execution_mode,
        "splits_run": list(selected_splits),
        "sample_limits": {
            "max_batches": max_batches,
            "max_cases": max_cases,
            "max_threads": max_threads,
        },
        "active_arms": active_arms,
        "missing_arms": missing_arms,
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

    if compare_report is not None:
        other = json.loads(compare_report.read_text(encoding="utf-8"))
        report["version_diff"] = diff_replay_reports(other, report, arm="guarded_primary", split=primary_split)

    json_text = json.dumps(report, ensure_ascii=False, indent=2)
    md_text = render_markdown_report(report)
    check_text_privacy(json_text, label="decision-replay.json")
    check_text_privacy(md_text, label="decision-replay.md")

    if export_proposals is not None:
        frozen_payload = {
            "version": "decision-proposals-v1",
            "dataset_version": dataset["version"],
            "source_mode": backend.execution_mode,
            "splits": list(selected_splits),
            "primary_model": {
                "id": model_audit["primary_model"],
                "base_model": model_audit["primary_base_identity"],
            },
            "lightweight_model": (
                {
                    "id": model_audit["lightweight_model"],
                    "base_model": model_audit["lightweight_base_identity"],
                }
                if "lightweight_decision" in active_arms
                else None
            ),
            "primary": proposal_store.get("primary") or {},
            "lightweight": proposal_store.get("lightweight") if "lightweight_decision" in active_arms else None,
        }
        frozen_text = json.dumps(frozen_payload, ensure_ascii=False, indent=2)
        check_text_privacy(frozen_text, label="decision-proposals.json")
        export_proposals.parent.mkdir(parents=True, exist_ok=True)
        export_proposals.write_text(frozen_text + "\n", encoding="utf-8")

    if out_json is not None:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json_text + "\n", encoding="utf-8")
    if out_md is not None:
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(md_text, encoding="utf-8")
    if blind_out is not None:
        blind_only = {
            "version": "decision-replay-blind-sheet-v2",
            "seed": blind_packet["seed"],
            "active_arm_count": len(blind_packet["active_arms"]),
            "blind_items": blind_packet["blind_items"],
        }
        blind_text = json.dumps(blind_only, ensure_ascii=False, indent=2)
        check_text_privacy(blind_text, label="decision-replay-blind.json")
        blind_out.parent.mkdir(parents=True, exist_ok=True)
        blind_out.write_text(blind_text + "\n", encoding="utf-8")

    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Decision replay, primary ablation, and cross-version proposal replay")
    parser.add_argument("--mode", choices=("fixture", "live_gateway", "replay_proposals"), default="fixture")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET_PATH)
    parser.add_argument("--splits", choices=("all", "blind", "dev"), default="all")
    parser.add_argument("--max-batches", type=int, default=None, help="Limit candidate batches per split for smoke runs")
    parser.add_argument("--max-cases", type=int, default=None, help="Limit reply cases per split for smoke runs")
    parser.add_argument("--max-threads", type=int, default=None, help="Limit multi-turn threads per split for smoke runs")
    parser.add_argument("--skip-concurrency", action="store_true", help="Skip concurrency probe for fast smoke runs")
    parser.add_argument("--primary-model", default="llm-default")
    parser.add_argument("--lightweight-model", default=None)
    parser.add_argument("--voice-model", default="omni-default")
    parser.add_argument("--gateway-url", default=None)
    parser.add_argument("--api-key", default=None)
    parser.add_argument("--token-file", type=Path, default=None)
    parser.add_argument("--blind-seed", type=int, default=20261221)
    parser.add_argument("--export-proposals", type=Path, default=None, help="Export frozen proposals to local tmp/ JSON")
    parser.add_argument("--replay-proposals", type=Path, default=None, help="Replay frozen proposals from JSON")
    parser.add_argument("--compare-report", type=Path, default=None, help="Compare decisions against another report JSON")
    parser.add_argument("--out-md", type=Path, default=None)
    parser.add_argument("--out-json", type=Path, default=None)
    parser.add_argument("--blind-out", type=Path, default=None)
    args = parser.parse_args(argv)

    report = asyncio.run(
        run_decision_replay(
            mode=args.mode,
            dataset_path=args.dataset,
            splits=args.splits,
            max_batches=args.max_batches,
            max_cases=args.max_cases,
            max_threads=args.max_threads,
            skip_concurrency=args.skip_concurrency,
            primary_model=args.primary_model,
            lightweight_model=args.lightweight_model,
            voice_model=args.voice_model,
            gateway_url=args.gateway_url,
            api_key=args.api_key,
            token_file=args.token_file,
            blind_seed=args.blind_seed,
            export_proposals=args.export_proposals,
            replay_proposals=args.replay_proposals,
            compare_report=args.compare_report,
            out_md=args.out_md,
            out_json=args.out_json,
            blind_out=args.blind_out,
        )
    )
    primary_split = "blind" if "blind" in report["reply_stage"] else report["splits_run"][0]
    summary = {
        "execution_mode": report["execution_mode"],
        "active_arms": report["active_arms"],
        "missing_arms": report["missing_arms"],
        "platform_writes_observed": report["platform_writes_observed"],
        "verdict": report["adoption_gate"]["verdict"],
        "samples": report["reply_stage"][primary_split]["metrics"]["guarded_primary"]["sample_count"],
        "disagreements": len(report["blind_packet"]["disagreements"]),
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 0
