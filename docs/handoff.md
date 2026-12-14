# 工作站部署交接

> 本文件仅记录工作站当前接手状态、镜像基线与运维边界；架构契约与历史里程碑由 `docs/specs/` 与 Git 历史维护。

## 当前运行基线（`2026-12-14` · 双脑全双工直播、游戏规划、FTS5 记忆与 Always-On 目标主线 · `8d38a543`）

| 组件 / 目录 | 当前接手状态 |
| --- | --- |
| **主仓 `<code-root>/Tuber_Studio`** | 工作站检出通过本地临时 `git bundle` 同步至 `main`（Wave 1–3 `7b511aca`..`dd5f8fda` + 实测修复 `b3839148`、`8d38a543`）。Docker 经 `deploy/omni/Dockerfile` 重构建 `tuber-studio-core:8d38a543`（内嵌最新 `web_dist/`）与 `dafeiyu-studio-reading-worker-1`，重建 `studio-edge`，三容器均处于 `Up / healthy`。[Deploy Compose](../deploy/omni/README.md) · [部署指南](guides/deployment.md) · [双脑全双工与记忆改造验收实录](../evaluations/results/20261214-dual-brain-duplex-and-memory.md) · [M1–M4 同步验收实录](../evaluations/results/20261214-m1-m4-workstation-sync.md) · [真实运营与 E2E 修复闭环实录](../evaluations/results/20261214-real-ops-and-e2e-loop.md) |
| **推理与双工 `<code-root>/omni-avatar-api`** | 独立服务仓承载 Omni 网关（`http://omni-gateway:8000`）、文本 LLM（`llm-default`）、Omni 全双工（`/v1/realtime`）、参考朗读 TTS（`/v1/audio/speech`）、ASR 与生图容器。Core 通过环境变量及 `<state-root>/secrets/` 应用凭据接入，`providers/check` 实测前后台均为 `available: true`（`context_tokens = 131072`）。[Omni API 接入契约](specs/foundation/omni-deployment.md) |
| **业务卷与隔离备份 `<state-root>`** | 持久化 SQLite（`/data/business/studio.sqlite3`）挂载于独立业务卷，`PRAGMA integrity_check = ok`。最近重构建前已停机留存静止库热备 `<state-root>/backups/pre-duplex-dd5f8fda-20261214T052413Z.sqlite3`（`557,842,432` bytes、`chmod 600`、`account_writes = 2457`）及 `deployment.env-before-dd5f8fda-20261214T052413Z`（较早快照 `pre-e2e-r2-bde4dd15-20261213T211638Z.sqlite3` 等保留回退基线）。 |

## 运营与安全当前态

- **自主运营与自动化开关：** `operations` 处于停止态（`state = "off"`、`operations_policy.enabled = False`），全部 `*_auto_publish`（含 `video_coin_auto_publish`，T2）与私信 `auto_send` 保持 `False`，`active_overrides = {}`；在受控真实运营窗口完成 10 条视频阅读、2 条点赞、2 条视频主评与 1 条动态发布（`id = 34`）后，写入事务基线锁定为 `account_writes = 2457`（随后三轮 E2E 闭环测试保持平台写入零新增）。
- **安全配额口径：** `OperationsControl` 与 `BrowsingPolicy` 已通过控制面单一事实源对齐，当前工作站安全限额为 `max_per_hour = 5`、`max_per_day = 25`、`min_comment_interval_seconds = 180`、`max_replies_per_video = 3`（用户填写 `0` 表示该项不限）。
- **控制面与工作台验收态：**
  - 四域控制面（`live`/`operations`/`persona`/`system` 共 `216` 条 `ControlFieldSpec`，新增 `always_on_activity_enabled`、`memory_dreaming_enabled`、`live.duplex_barge_in_enabled`、`live.game_planner_enabled`、`live.proactive_commentary_cooldown_seconds`）、确认卡确认/取消流（`control-confirm`/`control-cancel`）、`/ws/overlay` 管理员直连鉴权、`#live-scene`/`/overlay` `preempt` 打断协议及独立网页展示时区偏好稳定运行。
  - 已完成 `8d38a543` 实机部署后双路验收（孤立 `--rm` 容器直连真实 `http://omni-gateway:8000` 实测慢脑 131K 窗口 `CognitiveBrief`、零 `recent_spoken` 单次 `interrupted_spoken`、`<2ms` 抢占打断与 `live_spoken_episode` FTS5 入库、星露谷游戏规划器与 `MemoryDreamingService`/`AlwaysOnGoalRunner` 闭环；工作站 Chromium Playwright 无头实测 `#live`/`#live-settings`/`#personalization`/`#chat`/`/overlay` 全页零错误且 `account_writes` 保持 `2457`）。
  - 在此之前已完成 `af115a8f` 三轮全量 UI-to-Backend E2E 闭环验收及 `dd5f8fda` 全仓本地 CI（`3169 passed, 14 skipped`，前端 `42 files / 218 tests`）。

## 后续接手运维提示

1. **沙盒阅读器镜像：** 本次随 `e23e5986` 一并重构建了 `dafeiyu-studio-reading-worker-1`（`healthy`）；若后续调整 `deploy/omni/reading-worker/` 或 `src/tuber_studio/agent/creative/browser_chromium.py`，继续同步重构建该镜像。
2. **B 站外发出口与代理：** 若启用真实 B 站发评并涉及海外出口风控，发评专用可选代理配置 `BILIBILI_COMMENT_PROXY` 仅作用于 B 站发评链路，推理、看片抽帧与 WebUI 维持直连。[代理对照结果](../evaluations/results/avalon-fingerprint-egress-ab-20261129.md) · [数据迁移与恢复](specs/foundation/distributed-runtime.md#迁移备份与恢复)
3. **上线前必做：** 每次重构建或切换前先用 `sqlite3.Connection.backup` 留存新提交编号快照并保留原有历史备份；未闭环实测按 [当前计划](plans/current.md) 在受控窗口内逐项推进。
