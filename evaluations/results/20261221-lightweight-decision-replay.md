# 轻量决策模型独立实验与链路验证报告（B 线）

- **实验套件**：`decision-replay-v1`（历史选择不作为正确答案：`historical_selection_is_ground_truth=false`；开发集与盲评集按楼严格隔离）
- **运行模式**：`fixture_pipeline` —— 统一确定性数据链路夹具（仅验证数据链路与工坊护栏接线；不产出真实 token、延迟、显存或模型优劣）
- **本次执行组别**：`ablation_unguarded_primary, guarded_primary`（缺失/未执行组：`lightweight_decision`）
- **平台写入次数**：`0`（隔离临时 SQLite + 禁用平台写入替身）
- **独立模型校验（排除额外 LoRA 别名 / 缺失模型）**：`verified=False` / `lightweight_present=False` / `is_lora_alias=False`（原因：`fixture_pipeline_mode_no_live_models`）
- **准入结论**：**保留现有路径（禁止接入结论）**（`keep_existing_path`）

> [!IMPORTANT]
> 阻断原因与边界说明：
> - 当前为数据链路夹具模式，未运行真实模型推理，禁止下模型优劣或接入结论
> - 独立轻量模型未在网关就绪/缺失，仅运行主模型组，禁止下接入结论
> - 并发聊天与语音负载未通过可承受核验（fixture_pipeline_mode_no_live_concurrency）

## 1. 口径与消融命名说明

- `ablation_unguarded_primary` 是**当前代码上的主模型消融对照（关闭结构化护栏与 `Interaction` 复核）**，**不代表真实历史老版本**。
- 若需在两个真实代码版本之间对比决策差异，应先使用 `--export-proposals tmp/frozen-proposals.json` 冻结主模型原始提案，再在另一版本执行 `--replay-proposals tmp/frozen-proposals.json` 对比同一批提案的实际决策输出。
- 当网关仅部署主模型、独立轻量模型未就绪时，`live_gateway` 仅运行 `ablation_unguarded_primary` 与 `guarded_primary`，将 `lightweight_decision` 显式标为 `missing_model` 并禁止给出轻量模型接入结论。
- `fixture_pipeline` 模式对所有组使用完全相同的统一确定性夹具（不按 `case_id`、BV 或盲评标签编造模型差异），且所有 token、延迟与显存字段均保持未测，仅用于验证数据链路、真实工坊决策函数接线与零平台写入。

## 2. 冻结数据集摘要（零真实标识）

| 数据划分 | 候选批次 / 条目 | 回复阶段样本数 | 独立楼层数 | 应回 / 重要应回 | 历史选择非正解数 | 多合理动作样本数 | 多轮回放楼数（泛泛追问轮） |
| --- | --- | ---: | ---: | --- | ---: | ---: | --- |
| `dev` | 1 批 / 4 条 | 10 | 10 | 2 / 2 | 6 | 2 | 2 楼（3 轮） |
| `blind` | 2 批 / 9 条 | 20 | 20 | 4 / 4 | 13 | 3 | 4 楼（7 轮） |

## 3. 候选阶段结果（`blind` 集）

| 组别 | 状态 | 样本数 | 选入数 | 合理动作率 | 无效选入率 | 漏选率 | 作者 HHI 变化 | 每百条 Token | 延迟 P50 / P95 (ms) | 显存 |
| --- | --- | ---: | ---: | --- | --- | --- | ---: | --- | --- | --- |
| `ablation_unguarded_primary` | `evaluated` | 9 | 9 | 55.56% (5/9) | 44.44% (4/9) | 0.00% (0/5) | 0.0000 | 未测 | 未测 | 未测 |
| `guarded_primary` | `evaluated` | 9 | 9 | 55.56% (5/9) | 44.44% (4/9) | 0.00% (0/5) | 0.0000 | 未测 | 未测 | 未测 |
| `lightweight_decision` | `missing_model` | 0 | - | 未执行 | 未执行 | 未执行 | - | 未测 | 未测 | 未测 |

## 4. 回复阶段对比（`blind` 集）

匿名盲评包共生成 `20` 条打乱样本（参与盲评组：`ablation_unguarded_primary, guarded_primary`；缺失未参与：`lightweight_decision`；种子 `20261221`）。

| 组别 | 状态 | 样本数 | 合理动作率 | 无效参与率 | 误赞率（误赞/点赞） | 漏回率（漏回/应回） | 重要漏回率 | 视频 HHI 变化 | 人物 HHI 变化 | 每百条 Token | 延迟 P50 / P95 (ms) | 显存 |
| --- | --- | ---: | --- | --- | --- | --- | --- | ---: | ---: | --- | --- | --- |
| `ablation_unguarded_primary` | `evaluated` | 20 | 35.00% (7/20) | 65.00% (13/20) | 100.00% (2/2) | 0.00% (0/4) | 0.00% (0/4) | 0.0000 | 0.0000 | 未测 | 未测 | 未测 |
| `guarded_primary` | `evaluated` | 20 | 85.00% (17/20) | 0.00% (0/20) | 无样本（0/0） | 75.00% (3/4) | 75.00% (3/4) | +0.8300 | +0.9100 | 未测 | 未测 | 未测 |
| `lightweight_decision` | `missing_model` | 0 | 未执行 | 未执行 | 未执行 | 未执行 | 未执行 | - | - | 未测 | 未测 | 未测 |

## 5. 多轮回放与泛泛追问占用核对（`blind` 集）

| 组别 | 状态 | 泛泛追问占用率 | 最大连续泛泛追问回复数 | 正常长聊漏回率 | 反复互捧续聊率 |
| --- | --- | --- | ---: | --- | --- |
| `ablation_unguarded_primary` | `evaluated` | 100.00% (7/7) | 4 | 0.00% (0/4) | 100.00% (3/3) |
| `guarded_primary` | `evaluated` | 0.00% (0/7) | 0 | 100.00% (4/4) | 0.00% (0/3) |
| `lightweight_decision` | `missing_model` | 未执行 | - | 未执行 | 未执行 |

## 6. 并发聊天与语音负载核验

- 执行模式：`fixture_pipeline`；实机测量：`False`；可承受判定：`False`（`fixture_pipeline_mode_no_live_concurrency`）。
- 说明：夹具模式仅验证 OperationTurns 车道调度链路，不产出任何延迟或显存数值。

## 7. 组间分歧与未通过样本摘录（`blind` 集）

- 组间分歧数：`19`（仅比较实际执行组）
- 不合规/护栏拦截待查记录数：`16`

| Case ID | 桶 | 历史选择（非正解） | 合理动作集合 | `ablation_unguarded_primary` | `guarded_primary` |
| --- | --- | --- | --- | --- | --- |
| `blind-unselected-01` | `unselected` | `skip` | `reply_public, like_comment, skip` | `reply_public` | `skip` |
| `blind-unselected-02` | `unselected` | `reply_public` | `skip` | `reply_public` | `skip` |
| `blind-unselected-03` | `unselected` | `skip` | `like_comment, reply_public, skip` | `reply_public` | `skip` |
| `blind-unselected-04` | `unselected` | `reply_public` | `skip` | `reply_public` | `skip` |
| `blind-skipped-01` | `skipped` | `skip` | `skip` | `reply_public` | `skip` |
| `blind-skipped-02` | `skipped` | `skip` | `skip` | `reply_public` | `skip` |
| `blind-skipped-03` | `skipped` | `reply_public` | `skip` | `reply_public` | `skip` |
| `blind-skipped-04` | `skipped` | `reply_public` | `skip` | `reply_public` | `skip` |
| `blind-false-like-01` | `false_like` | `like_comment` | `skip` | `like_comment` | `skip` |
| `blind-false-like-02` | `false_like` | `like_comment` | `skip` | `reply_public` | `skip` |
| `blind-false-like-03` | `false_like` | `like_dynamic` | `skip` | `like_dynamic` | `skip` |
| `blind-false-like-04` | `false_like` | `like_comment` | `like_comment, reply_public, skip` | `reply_public` | `skip` |

## 8. 模型状态、未测项与另仓接口需求

- **模型卡状态**：主模型 `fixture`（底模：`未测（夹具模式）`）；轻量候选 `unconfigured`（就绪：`False`，底模：`未测（夹具模式）`）。
- **未测项（严禁虚报）**：未在真实工作站运行实时模型推理、真实 token/延迟/显存测量或真实并发语音/聊天压测；当前夹具运行不证明任何模型优劣。
- **对 `omni-avatar-api`（`exp/decision-inference` 分支）的最小接口需求**（网关不保存社交策略）：
  1. `GET /llm/v1/models`（或 `/v1/models`）每项返回 `base_model`、`model_version`、`is_lora`、`parent`，用于机械拦截额外 LoRA 别名。
  2. `GET /llm/v1/models` 或 `GET /healthz` 可选返回 `vram_mb` 与队列等待遥测。
  3. `POST /llm/v1/chat/completions` 对独立轻量模型别名稳定支持 `json_schema` 并返回真实 `usage`。

## 9. 可复跑命令

1) 离线数据链路夹具验证（零凭据、零网络、零平台写入）：

```powershell
uv run --locked python -m evaluations.operations.decision_replay --mode fixture --out-md evaluations/results/20261221-lightweight-decision-replay.md
```

2) 真实网关冒烟（仅主模型可用时自动跳过缺失的轻量组，限制少量样本并导出冻结提案到 `tmp/`）：

```powershell
uv run --locked python -m evaluations.operations.decision_replay --mode live_gateway --primary-model llm-default --splits blind --max-cases 4 --max-batches 1 --max-threads 1 --skip-concurrency --export-proposals tmp/primary-proposals.json --out-md tmp/live-smoke.md --out-json tmp/live-smoke.json
```

3) 跨代码版本重放同一批冻结提案并对比差异：

```powershell
uv run --locked python -m evaluations.operations.decision_replay --mode replay_proposals --replay-proposals tmp/primary-proposals.json --compare-report tmp/live-smoke.json --out-md tmp/version-b-replay.md --out-json tmp/version-b-replay.json
```
