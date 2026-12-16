# 工作站部署交接

> 本文件仅记录工作站当前接手状态、镜像基线与运维边界；架构契约与历史里程碑由 `docs/specs/` 与 Git 历史维护。

## 当前运行基线（`2026-12-16` · Persona Runtime 三层编译 / NeutralObserver / 24h Inbox + 每日 Discovery 排班上线 · `f4b14f10`）

| 组件 / 目录 | 当前接手状态 |
| --- | --- |
| **主仓 `<code-root>/Tuber_Studio`** | 本地与工作站 `main` 已同步至 `f4b14f10`（合入 Persona Runtime FSM、Layer 0+1+2 三层 Prompt 编译、Zero-Persona `NeutralObserverService`、离散关系总览与控制面统一规格）。工作站构建并运行 `workstation` 目标镜像 `tuber-studio-core:f4b14f10`（保留 `tuber-studio-core:00b7c193` / `8aed2a3f` / `3c368275` 回退镜像标签），`tuber-core` / `studio-edge` / `reading-worker` 三容器均处于 `Up (healthy)`。[Deploy Compose](../deploy/omni/README.md) · [部署指南](guides/deployment.md) · [LoRA 适配器与解耦指南](guides/lora-adapters.md) · [真实活人感离线评测](../evaluations/operations/grounded_sightings_eval.py) |
| **推理与双工 `<code-root>/omni-avatar-api`** | 独立服务仓 `feat/workstation-low-vram` 与 `main` 同步至 `b3a9509`，工作站检出已同步至 `b3a9509`；`omni-gateway`、`llm-engine`、`omni-engine`、`omni-tts`、`omni-asr`、`omni-images` 六容器保持不中断运行并全数处于 `Up (healthy)`。[Omni API 接入契约](specs/foundation/omni-deployment.md) |
| **业务卷与隔离备份 `<state-root>`** | 持久化 SQLite（`/data/business/studio.sqlite3`）挂载于独立业务卷，`PRAGMA quick_check = ok`。本次 `f4b14f10` 切换前已停机确认无 `-wal`/`-shm` 后留存静止库冷备 `<state-root>/backups/pre-persona-runtime-00b7c193-20261216T183709Z.sqlite3`（`560,418,816` bytes、`chmod 600`、`PRAGMA integrity_check = ok`、`account_writes = 2457`）及 `deployment.env-before-00b7c193-20261216T183651Z`（保留 `pre-aqua030-00b7c193-20261216T145157Z.sqlite3`、`pre-plugins-3c368275-20261215T074013Z.sqlite3` 等历史回退基线）。 |

## 运营与安全当前态

- **自主运营与自动化排班（24h Inbox + 每日 Discovery 窗口）：**
  - 调度器已启动（`state = "running"`、`policy.enabled = True`），24 小时常驻 Inbox 运行中：`pipelines.inbox_enabled = True`、`pipelines.discovery_enabled = False`（基础关闭，由每日排班激活）、`messages.enabled = True` / `auto_poll = True` / `poll_interval_seconds = 180`、`browsing.mentions_enabled = True` / `replies_enabled = True` / `notification_interval_seconds = 180`、`dynamics.enabled = True` / `max_posts_per_day = 2`。
  - 每日排班 `sch-7a05eef49851`（`kind = "daily_window"`、`timezone = "Asia/Shanghai"`、`18:00–22:00`，对应工作站本地 UTC+4 `14:00–18:00`）：`scope_discovery = True`、`scope_inbox = True`、`closeout = {"dynamic_mode": "automatic"}`（已取消冲突旧排班 `sch-29834c33def1`）。
- **配额、配图与 T2 自动外发边界：**
  - 温和配额与风控：`max_per_hour = 5`、`max_per_day = 25`、`min_comment_interval_seconds = 180`、`max_replies_per_video = 3`、`daily_watch_limit = 15`、`interval_seconds = 600`、`auto_downgrade_on_error = True`、`business_timezone = "Asia/Shanghai"`。
  - 配图策略：`illustrations.use_memes = True`、`illustrations.generate_images = False`。
  - 授权 T2 自动发布：`top_level_auto_publish = True`、`reply_auto_publish = True`、`comment_like_auto_publish = True`、`video_like_auto_publish = True`、`messages.auto_send = True`、`dynamics.auto_publish = True`；`video_coin_auto_publish = False` 保持关闭。
- **上线后实机验收：**
  - `GET /healthz` 返回 `200`；`GET /api/v1/system/plugins` 返回 `200`（`domains = 9`、`41` 个插件、`last_error = None`）；`GET /api/v1/persona/scene-mode` 返回 `scene_mode = "chat"`；在线 `/data/business/studio.sqlite3` 复核 `PRAGMA quick_check = ok`。
  - 已完成 `POST /api/v1/agent/chat` 2 轮 `temporary: true` 对话核验（回复自然、无 `<runtime_directive>` 泄露，`llm-engine` Prefix Cache 命中），并验证 `NeutralObserverService` 在线结构化输出（`status = "ready"`，无 vLLM Structured Outputs schema 拒收）。

## 下一轮规划：语义形态路由（`requested_form: "q" | "mature" | "auto"`）与双层 LoRA 解耦挂载

- **按请求路由形态（不改全局衣橱）：** `VisualPlan` / `operation_images` 新增单次请求字段 `requested_form: "q" | "mature" | "auto"`——反应表情/贴纸默认路由 `q`（Q 版），日常风景/插画配图默认路由 `mature` 或由模型按语境自动选择，全程不修改全局衣橱 `active_form`。
- **双层 LoRA 解耦解析与降级：** `EmbodimentService.resolve_visual_binding(..., requested_form=...)` 解析叠加适配器清单 `adapters: [identity_lora, optional_outfit_lora]`；当对应 LoRA 未加载或版本不兼容时透明降级为 `reference_only`。
- **角色无关生图 Worker 与开关启用：** `omni-avatar-api` 生图 worker 保持 100% 角色无关并支持多适配器 `adapters` 参数；待工作站实机完成 LoRA 生图验收后再开启 `illustrations.generate_images`。

## 后续接手运维提示

1. **沙盒阅读器镜像：** 若后续调整 `deploy/omni/reading-worker/` 或 `src/tuber_studio/agent/creative/browser_chromium.py`，继续随 `workstation` 目标镜像同步重构建 `reading-worker`。
2. **B 站外发出口与代理：** 若启用真实 B 站发评并涉及海外出口风控，发评专用可选代理配置 `BILIBILI_COMMENT_PROXY` 仅作用于 B 站发评链路，推理、看片抽帧与 WebUI 维持直连。[代理对照结果](../evaluations/results/avalon-fingerprint-egress-ab-20261129.md) · [数据迁移与恢复](specs/foundation/distributed-runtime.md#迁移备份与恢复)
3. **上线前必做：** 每次重构建或切换前先用 `sqlite3.Connection.backup` 留存新提交编号快照并保留原有历史备份；未闭环实测按 [当前计划](plans/current.md) 在受控窗口内逐项推进。
