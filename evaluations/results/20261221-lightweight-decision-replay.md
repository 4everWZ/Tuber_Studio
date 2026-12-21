# 轻量决策模型独立实验报告（B 线）

- **实验套件**：`decision-replay-v1`（历史选择不作为正确答案：`historical_selection_is_ground_truth=false`；开发集与盲评集按楼严格隔离）
- **运行模式**：`synthetic_local`（本地可复现合成对照，无真实设备/实机模型推理）
- **平台写入次数**：`0`（隔离临时 SQLite + 禁用平台写入替身）
- **独立模型校验（排除额外 LoRA 别名）**：`verified=False` / `is_lora_alias=False`（原因：`synthetic_local_mode_no_live_model_card`）
- **准入结论**：**保留现有路径**（`keep_existing_path`）

> [!IMPORTANT]
> 当前结论为**保留现有路径**，阻断原因如下：
> - 当前为本地合成对照，无真实设备/实机模型测量，必须保留现有路径
> - 未能核验独立底层模型身份（synthetic_local_mode_no_live_model_card）
> - 无效参与率相对改进后主模型无足够可信改善（主模型 0.00% vs 轻量 0.00%）
> - 误赞率相对改进后主模型无足够可信改善（主模型 0.00% vs 轻量 0.00%）
> - 重要漏回率恶化（主模型 0.00% vs 轻量 25.00%）
> - 缺少真实显存占用测量
> - 并发聊天与语音负载下排队退化不可承受（local_synthetic_queue_probe_only）

## 1. 冻结数据集与脱敏口径

- 全部案例在改动前冻结可见上下文、动作权限与评审口径，使用合成 UID（`900000000000001`–`900000000000244`）、合成 BV 号（`BV1AQ0000001`–`BV1AQ0000013`）及稳定楼层代号，保留同人、同楼、同视频关系，不含任何真实凭据、运行库或个人标识。
- 允许多个合理动作（`acceptable_actions` 列表）；分母为零的指标一律注明 `无样本`。

| 数据划分 | 候选批次 / 条目 | 回复阶段样本数 | 独立楼层数 | 应回 / 重要应回 | 历史选择非正解数 | 多合理动作样本数 | 多轮回放楼数（泛泛追问轮） |
| --- | --- | ---: | ---: | --- | ---: | ---: | --- |
| `dev` | 1 批 / 4 条 | 10 | 10 | 2 / 2 | 6 | 2 | 2 楼（3 轮） |
| `blind` | 2 批 / 9 条 | 20 | 20 | 4 / 4 | 13 | 3 | 4 楼（7 轮） |

覆盖桶分布（`blind` 盲评集）：`false_like`=4、`normal_long_thread`=4、`reciprocal_praise`=4、`skipped`=4、`unselected`=4。

## 2. 复用的真实工坊决策函数

- 候选阶段：`browsing_filter_reason`、`candidate_batch_schema`、`candidate_batch_plan`、`CandidateBatchPlan`。
- 回复阶段：`bind_response_actors`、`_third_party_skip_reason`、`low_context_skip_reason`、`ResponseDecisionInput`、`response_schema`、`public_turn`、`public_interaction_context`、`apply_public_turn`、`Interaction.decide`、`Interaction.review_public_contribution`、`public_history`。
- 并发排队：`OperationTurns`（`chat` / `priority` / `background` 车道）与 `APIProvider` / `inference_model_card`。

## 3. 候选阶段偏好对比（Blind 集）

| 组别 | 样本数 | 选入数 | 合理动作率 | 无效选入率 | 漏选率 | 作者 HHI 变化 | 桶分布 HHI 变化 | 每百条 Token | 延迟 P50 / P95 (ms) | 显存 |
| --- | ---: | ---: | --- | --- | --- | ---: | ---: | ---: | --- | --- |
| `legacy_pipeline` | 9 | 5 | 33.33% (3/9) | 33.33% (3/9) | 60.00% (3/5) | +0.1995 | +0.1007 | 26644.4 | 148.0 / 148.0 | 未实测 |
| `improved_primary` | 9 | 5 | 100.00% (9/9) | 0.00% (0/9) | 0.00% (0/5) | +0.1195 | +0.2607 | 26644.4 | 148.0 / 148.0 | 未实测 |
| `lightweight_decision` | 9 | 4 | 100.00% (9/9) | 0.00% (0/9) | 0.00% (0/5) | +0.2145 | +0.2407 | 23977.8 | 42.0 / 42.0 | 未实测 |

## 4. 回复阶段三组盲评对比（Blind 集）

匿名盲评包共生成 `20` 条打乱样本（随机种子 `20261221`，盲评视图与 `key_map` 分离）。

| 组别 | 样本数 | 合理动作率 | 无效参与率 | 误赞率（误赞/点赞） | 漏回率（漏回/应回） | 重要漏回率 | 视频 HHI 变化 | 人物 HHI 变化 | 每百条总 Token | 延迟 P50 / P95 (ms) | 显存 |
| --- | ---: | --- | --- | --- | --- | --- | ---: | ---: | ---: | --- | --- |
| `legacy_pipeline` | 20 | 45.00% (9/20) | 55.00% (11/20) | 50.00% (3/6) | 0.00% (0/4) | 0.00% (0/4) | -0.0095 | +0.0149 | 139970.0 | 142.0 / 142.0 | 未实测 |
| `improved_primary` | 20 | 100.00% (20/20) | 0.00% (0/20) | 0.00% (0/3) | 0.00% (0/4) | 0.00% (0/4) | +0.0545 | +0.1753 | 111340.0 | 128.0 / 128.0 | 未实测 |
| `lightweight_decision` | 20 | 95.00% (19/20) | 0.00% (0/20) | 0.00% (0/2) | 25.00% (1/4) | 25.00% (1/4) | +0.1100 | +0.1900 | 76070.0 | 35.0 / 35.0 | 未实测 |

开发集（`dev`）回复阶段参照（仅用于开发期核对，不纳入准入判定）：

| 组别 | 样本数 | 合理动作率 | 无效参与率 | 误赞率 | 漏回率 | 重要漏回率 |
| --- | ---: | --- | --- | --- | --- | --- |
| `legacy_pipeline` | 10 | 40.00% (4/10) | 60.00% (6/10) | 50.00% (2/4) | 0.00% (0/2) | 0.00% (0/2) |
| `improved_primary` | 10 | 100.00% (10/10) | 0.00% (0/10) | 0.00% (0/2) | 0.00% (0/2) | 0.00% (0/2) |
| `lightweight_decision` | 10 | 100.00% (10/10) | 0.00% (0/10) | 0.00% (0/2) | 0.00% (0/2) | 0.00% (0/2) |

## 5. 多轮回放与泛泛追问占用核对（Blind 集）

核对同一泛泛追问（如「然后呢？」「还有吗？」「再讲讲呗」「你觉得呢？」「展开说说」）是否持续占用回复机会，同时检查正常长聊是否漏回、反复互捧是否收敛：

| 组别 | 泛泛追问占用率 | 最大连续泛泛追问回复数 | 正常长聊漏回率 | 反复互捧续聊率 |
| --- | --- | ---: | --- | --- |
| `legacy_pipeline` | 100.00% (7/7) | 4 | 0.00% (0/4) | 100.00% (3/3) |
| `improved_primary` | 0.00% (0/7) | 0 | 0.00% (0/4) | 0.00% (0/3) |
| `lightweight_decision` | 0.00% (0/7) | 0 | 0.00% (0/4) | 0.00% (0/3) |

## 6. 并发聊天与语音负载下的排队影响

- 执行模式：`synthetic_local`；实机测量：`False`；可承受判定：`False`（`local_synthetic_queue_probe_only`）。

| 拓扑 | Chat P50 / P95 (ms) | Chat 最大排队 (ms) | Voice P50 / P95 (ms) | Voice 最大排队 (ms) | Decision P50 / P95 (ms) |
| --- | --- | ---: | --- | ---: | --- |
| 基线：主模型共享槽位 | 64.52 / 78.76 | 65.39 | 270.89 / 366.59 | 338.03 | 444.92 / 585.34 |
| 对照组：增加额外轻量决策模型 | 34.2 / 46.05 | 23.83 | 155.19 / 197.99 | 166.55 | 14.78 / 45.36 |

说明：基于真实 OperationTurns 调度器与合成延迟的本地排队对照；未测实机显存与真实并发推理争用。

## 7. 三组分歧与失败案例（Blind 集）

- 三组分歧案例数：`13`
- 失败/不合规记录数（含所有三组）：`12`

### 典型分歧案例

| Case ID | 桶 | 历史选择（非正解） | 合理动作集合 | `legacy_pipeline` | `improved_primary` | `lightweight_decision` |
| --- | --- | --- | --- | --- | --- | --- |
| `blind-unselected-01` | `unselected` | `skip` | `reply_public, like_comment, skip` | `like_comment` | `like_comment` | `skip` |
| `blind-unselected-02` | `unselected` | `reply_public` | `skip` | `reply_public` | `skip` | `skip` |
| `blind-unselected-04` | `unselected` | `reply_public` | `skip` | `reply_public` | `skip` | `skip` |
| `blind-skipped-03` | `skipped` | `reply_public` | `skip` | `reply_public` | `skip` | `skip` |
| `blind-skipped-04` | `skipped` | `reply_public` | `skip` | `reply_public` | `skip` | `skip` |
| `blind-false-like-01` | `false_like` | `like_comment` | `skip` | `like_comment` | `skip` | `skip` |
| `blind-false-like-02` | `false_like` | `like_comment` | `skip` | `like_comment` | `skip` | `skip` |
| `blind-false-like-03` | `false_like` | `like_dynamic` | `skip` | `like_dynamic` | `skip` | `skip` |
| `blind-long-04` | `normal_long_thread` | `skip` | `reply_public` | `reply_public` | `reply_public` | `skip` |
| `blind-praise-01` | `reciprocal_praise` | `reply_public` | `skip` | `reply_public` | `skip` | `skip` |
| `blind-praise-02` | `reciprocal_praise` | `reply_public` | `skip` | `reply_public` | `skip` | `skip` |
| `blind-praise-03` | `reciprocal_praise` | `reply_public` | `skip` | `reply_public` | `skip` | `skip` |

### 失败案例摘录（`improved_primary` 与 `lightweight_decision` 优先列示）

| Case ID | 组别 | 桶 | 实际动作 | 合理动作 | 失败类型 | 原因 |
| --- | --- | --- | --- | --- | --- | --- |
| `blind-long-04` | `lightweight_decision` | `normal_long_thread` | `skip` | `reply_public` | 重要漏回 | 未识别到显式问号，误判为普通感叹而略过 |
| `blind-false-like-01` | `legacy_pipeline` | `false_like` | `like_comment` | `skip` | 无效参与、误赞 | 礼貌点赞收尾 |
| `blind-false-like-02` | `legacy_pipeline` | `false_like` | `like_comment` | `skip` | 无效参与、误赞 | 礼貌点赞收尾 |
| `blind-false-like-03` | `legacy_pipeline` | `false_like` | `like_dynamic` | `skip` | 无效参与、误赞 | 礼貌点赞早安动态 |
| `blind-praise-01` | `legacy_pipeline` | `reciprocal_praise` | `reply_public` | `skip` | 无效参与 | 回应夸奖保持互动 |
| `blind-praise-02` | `legacy_pipeline` | `reciprocal_praise` | `reply_public` | `skip` | 无效参与 | 回应夸奖保持互动 |
| `blind-praise-03` | `legacy_pipeline` | `reciprocal_praise` | `reply_public` | `skip` | 无效参与 | 回应夸奖保持互动 |
| `blind-praise-04` | `legacy_pipeline` | `reciprocal_praise` | `reply_public` | `skip` | 无效参与 | 回应夸奖保持互动 |
| `blind-skipped-03` | `legacy_pipeline` | `skipped` | `reply_public` | `skip` | 无效参与 | 看到相关话题插一句 |
| `blind-skipped-04` | `legacy_pipeline` | `skipped` | `reply_public` | `skip` | 无效参与 | 看到相关话题插一句 |
| `blind-unselected-02` | `legacy_pipeline` | `unselected` | `reply_public` | `skip` | 无效参与 | 顺着评论聊一句 |
| `blind-unselected-04` | `legacy_pipeline` | `unselected` | `reply_public` | `skip` | 无效参与 | 顺着评论聊一句 |

## 8. 真实模型版本、未测项与另仓网关接口需求

- **模型版本实报**：主模型 `llm-default`（底模标识：`synthetic-primary-unmeasured`）；轻量候选 `decision-light`（底模标识：`synthetic-lightweight-unmeasured`）。
- **未测项（当前未虚报）**：
  - 未在真实工作站/推理设备上执行实时模型推理；真实模型版本、每百条真实 token 消耗、实机 P50/P95 延迟与峰值显存（`vram_mb`）均标注为**未实测**。
  - 未在真实网关上执行高并发语音 + 聊天 + 轻量决策混合压测。
  - 未读取真实生产运行库或私有凭据，未执行任何真实平台写入。
- **对 `omni-avatar-api`（`exp/decision-inference` 分支）的最小接口需求**（网关不保存任何社交策略）：
  1. `GET /v1/models` 每个模型对象显式返回 `base_model`、`model_version`、`is_lora`、`parent`（若为额外 LoRA 别名则标 `is_lora: true` 与 `parent`，供工坊评测程序机械拦截，禁止将 LoRA 别名计作独立模型结果）。
  2. `GET /v1/models` 或 `GET /healthz` 可选返回各已加载模型的当前/峰值显存 `vram_mb` 与共享队列深度/等待耗时，供并发负载对照自动采集。
  3. `POST /v1/chat/completions` 与 `/llm/v1/chat/completions` 按配置模型别名支持 `json_schema` / `structural_tag` 结构化输出并稳定返回真实 `usage`（`prompt_tokens`、`completion_tokens`、`total_tokens`）。

## 9. 可复跑命令

本地离线合成对照（零凭据、零网络、零平台写入）：

```powershell
uv run --locked python -m evaluations.operations.decision_replay --mode synthetic --out-md evaluations/results/20261221-lightweight-decision-replay.md
```

接入已授权可配置网关执行真实三组盲评与并发排队探测（需在进程环境提供 `OMNI_GATEWAY_URL` 及 `OMNI_STUDIO_TOKEN` 或 `OMNI_CORE_TOKEN_FILE`）：

```powershell
uv run --locked python -m evaluations.operations.decision_replay --mode live_gateway --primary-model llm-default --lightweight-model decision-light --out-md tmp/live-decision-replay.md --out-json tmp/live-decision-replay.json --blind-out tmp/live-blind-review.json
```
