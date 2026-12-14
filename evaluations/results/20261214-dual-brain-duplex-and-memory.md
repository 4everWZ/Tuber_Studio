# 双脑全双工直播、游戏规划、FTS5 记忆与 Always-On 目标验收实录（2026-12-14）

> 本实录已脱敏：不含工作站私网地址、主机名、账号标识或凭据。主仓通过本地临时 `git bundle` 与工作站同步（未执行 `git push`）。

## 1. 交付提交与变更范围

工作站检出 `<code-root>/Tuber_Studio` 与本地 `main` 已同步至 **`8d38a543`**（在原基线 `af115a8f` 之后按 Wave 1–3 落地并合并 2 项实机实测修复）：

| 阶段 | 提交 SHA | 核心内容 |
| --- | --- | --- |
| Wave 1 (`cleanup-activity`) | `7b511aca` | 新增 `temporal.py` 客观时间锚点与 `AlwaysOnActivityService`（`GET /api/v1/persona/activity-state`）；退役 `daily/routine.py`；新增 `always_on_activity_enabled` 与 `memory_dreaming_enabled` T0 控制规格；清零 `recent_spoken` 与否定式反模板提示；`last_owner_seen_at` 单调刷新（600s 节流） |
| Wave 1 (`memory-engine`) | `2077eeb0` | 新增 `persona/memory/fts_index.py`（SQLite FTS5 + CJK 2-gram/3-gram + 混排 token 化，覆盖 6 类已验证来源）、`recall.py` 混合召回、与 `dreaming.py`（`MemoryDreamingService`，仅消费已确认送达回执且严守 `owner`/`public` 隔离） |
| Wave 1 (`goals-engine`) | `935b2668` | 新增 `agent/goals/{__init__,models,store,runner}.py`（`always_on_goals` & `always_on_goal_steps`、深度 `<= 1` 约束、T1/T2 `waiting_approval` 不可变审批回执与 `/api/v1/agent/goals*`） |
| Wave 2 (`duplex-brain`) | `d1d2ccfc` | 新增 `LiveCognitiveBrain`（131K 慢脑上下文 + `CognitiveBrief`）、4 环路 `DuplexArbiter`（`P0_INTERRUPT`..`P3_PROACTIVE`）、`LiveOwnerVoiceBridge`（`realtime_voice.py`）与 `/overlay` 抢占打断协议 |
| Wave 2 (`game-planner`) | `fac60862` | 新增 `GameMilestoneStore`、`GameCognitivePlanner`、`GameExecutor`、异步 `StardewDevice` 与 3 项 `live.*` T0 控制规格（`live.duplex_barge_in_enabled`、`live.game_planner_enabled`、`live.proactive_commentary_cooldown_seconds`） |
| 跨域联调与架构对齐 | `5ad25225`、`f3389aa0`、`398488ce` | 串联 `DuplexArbiter` ↔ `GameLivestreamService` ↔ `EpisodicFtsIndex`（`live_spoken_episode` & `game_milestone`）；对齐 `game_milestones` 列；新增 `PUT /api/v1/persona/activity-state/settings`；重新生成 `frontend/src/shared/api/schema.d.ts` |
| Wave 3 (`frontend-ui`) | `dd5f8fda` | 新增 `OverlayPlayerApp` `preempt` 处理、`LiveBrainPanel`（双脑态 + 号主语音连麦桥）、`#live-settings` 双工/规划器开关、`PersonalizationPage` 真实在途生活态与后台记忆整理卡片、`ManageMemoriesModal` 来源徽标、以及 `#chat-activity` 抽屉 `#chat-always-on-goals` |
| 实机真实模型/动作修复 | `b3839148`、`8d38a543` | 修复 `GameCognitivePlanner` / `LiveCognitiveBrain` 在开启思考模式下 `max_tokens` 过小触发 `finish_reason=length` 及未验证窗口 `context_tokens=None` 守护；修复 LLM 拟定重复 `action_id` 的消歧逻辑（保持 `GameExecutor` 严格幂等不变） |

## 2. 本地全量 CI 与修复后复验

- **Wave 3 合流后全量 CI（提交 `dd5f8fda`）：**
  - `uv run --locked pytest -q`（含 `tests/architecture/test_layer_boundaries.py` 与 `tests/architecture/test_control_plane_coverage.py`）：**3169 passed, 14 skipped**（2165.73s，0 失败 / 0 错误）。
  - 前端工程：`pnpm --dir frontend run check:openapi`、`typecheck`、`lint`、`vite build` 全部通过；`vitest run` **42 files / 218 tests passed**。
  - 组件单测：`npm --prefix components/song_requests test` **4 passed**。
  - 静态与脱敏守卫：`uv run --locked ruff check` 与 `tools/ci/check_style.py --format-advisory` 通过；`tools/check_release_privacy.py` 0 新增告警（仅保留既有 4 条）。
- **实机修复后回归复验（提交 `8d38a543`）：**
  - `uv run --locked ruff check` 通过；`uv run --locked pytest tests/live/test_game_cognitive_planner.py tests/live/test_dual_brain_duplex.py tests/live/test_duplex_game_fts_glue.py tests/architecture/test_layer_boundaries.py -q`：**94 passed**（36.12s）。

## 3. 工作站静止热备、容器重建与安全基线

1. 停机热备：停止 `tuber-core` 后在 `<state-root>/backups/` 留存静止热备 `pre-duplex-dd5f8fda-20261214T052413Z.sqlite3`（`557,842,432` bytes，`chmod 600`，`PRAGMA integrity_check = [('ok',)]`，`account_writes = 2457`，`operations_policy.enabled = false`）与环境快照 `deployment.env-before-dd5f8fda-20261214T052413Z`。
2. 镜像构建：工作站以 `TUBER_CORE_IMAGE=tuber-studio-core:8d38a543` 重建 `tuber-core` 与 `dafeiyu-studio-reading-worker`，并重建 `studio-edge`，三容器均为 `Up / healthy`。
3. 运营冻结不变量：
   - `/api/v1/operations/automation` 保持 `state = "off"`、`policy.enabled = False`。
   - `/api/v1/control/catalog` 返回 `216` 条 `ControlFieldSpec`。
   - `/api/v1/persona/daily-routine` 返回 `404`（确认退役）；`/api/v1/persona/activity-state`、`/api/v1/persona/memory-dreaming`、`/api/v1/live/brain`、`/api/v1/agent/goals` 均返回 `200`；`/api/v1/system/providers/check` 实测前后台 `available: true`（`context_tokens = 131072`）。
   - 全流程完成后核对持久化库：`PRAGMA integrity_check = [('ok',)]`，`account_writes = 2457`（平台写入零新增），`deleted_fds = []`。

## 4. 真实 Omni 网关孤立容器验收（`tuber-studio-core:8d38a543`）

在 `--network tuber-omni` 下启动一次性 `--rm` 孤立容器（仅挂载临时空白数据库，不触碰生产库），直连真实 `http://omni-gateway:8000` 执行端到端真实模型推理验证，全部通过（`ISOLATED_OMNI_VERIFY_OK`）：

- **Slow Brain（`LiveCognitiveBrain` 131K 窗口）：** 真实 `llm-default` 生成 `CognitiveBrief`（`revision = 1`、`slow_ms = 3933.7` ms、`configured_tokens = 131072`、`verified_window = true`、`occupancy_percent = 0.42`、`running_narrative_len = 133`）。
- **Fast Brain 提示构造与单次打断：** 验证 `zero_recent_spoken = true`、存在 `CognitiveBrief`（`has_cognitive_brief = true`）且仅在单次被打断场景保留 `single_shot_interrupted_spoken = true`。
- **抢占打断与 FTS5 实时入库：** `preempt_ms = 1.91` ms；真实 Omni 口播结束后立即入库 `EpisodicFtsIndex` 并命中 `live_spoken_episode`。
- **游戏规划器闭环：** `GameCognitivePlanner` 在真实模型输出下完成规划（`mode = "planner"`）并完成 `fts_milestone_hits = 2` 召回。
- **后台记忆整理与 Always-On 目标：** `AlwaysOnGoalRunner` 执行至 `goal_status = "completed"`；`MemoryDreamingService` 扫描 2 条已确认记录并应用 1 条（`dream_scanned = 2`、`dream_applied = 1`），严格校验公开活动视角 `act_pub_goals = 0`、私有里程碑可见 `act_own_milestones = 2`。

## 5. 真实浏览器 Playwright 无头 UI 验收

在 `dafeiyu-studio-reading-worker` 容器中通过 `/usr/bin/chromium` 访问工作站受保护 HTTPS 入口（`https://<workstation>/dafeiyu`）执行全页面渲染与交互走查（`PLAYWRIGHT_UI_VERIFY_OK`）：

- `#live`：渲染「双脑状态面板」与「号主语音连麦桥」控件；切换至 `#live-settings` 验证双工与游戏规划器设置项完整展示。
- `#personalization`：渲染「真实在途生活态」与「后台记忆整理」卡片，确认旧 `#daily-routine-card` 已移除；打开并关闭 `#manage-memories-dialog` 弹窗核验来源徽标与作用域筛选。
- `#chat`：左侧保留单一「对话与脉冲」入口，点击 `#chat-activity-toggle` 打开 `#chat-activity` 抽屉展示长期目标列表（`#chat-always-on-goals`）。
- `/overlay?token=...`：验证 `/ws/overlay` WebSocket 直连鉴权建立。
- 稳定性统计：登录后全流程 `console_errors = 0`、`page_errors = 0`、`http_errors = 0`（仅登录前预检 3 次预期 `401`）。
