# 工作站部署交接

> 本文件仅记录工作站当前接手状态、镜像基线与运维边界；架构契约与历史里程碑由 `docs/specs/` 与 Git 历史维护。

## 当前运行基线（`2026-12-17` · Aqua 5/5 嘴硬串子性格升级 / 全渠道 Layer 2 `active_lore` 触发 · `9638c816`）

| 组件 / 目录 | 当前接手状态 |
| --- | --- |
| **主仓 `<code-root>/Tuber_Studio`** | 本地与工作站 `main` 已同步至 `9638c816`（在 `74c64727` 动态 7 天三层去重、积压自愈与 `stop_on_end=False` 排班基础上，升级 `whale` 预设为 5 分随和 + 5 分嘴硬串子，接入反假全自动/MCN 矩阵 `lore` 与 8 份技能卡，并在 `compiler.py` / `tree.py` / `front_dialogue.py` / `message_builder.py` 全渠道接入 Layer 2 关键词按需触发 `active_lore`）。工作站构建并运行 `workstation` 目标镜像 `tuber-studio-core:9638c816`（保留 `tuber-studio-core:74c64727` / `f4b14f10` / `00b7c193` 回退镜像标签），`tuber-core` / `studio-edge` / `reading-worker` 三容器均处于 `Up (healthy)`。[Deploy Compose](../deploy/omni/README.md) · [部署指南](guides/deployment.md) · [LoRA 适配器与解耦指南](guides/lora-adapters.md) · [真实活人感离线评测](../evaluations/operations/grounded_sightings_eval.py) |
| **推理与双工 `<code-root>/omni-avatar-api`** | 独立服务仓 `feat/workstation-low-vram` 与 `main` 同步至 `b3a9509`，工作站检出已同步至 `b3a9509`；`omni-gateway`、`llm-engine`、`omni-engine`、`omni-tts`、`omni-asr`、`omni-images` 六容器保持不中断运行并全数处于 `Up (healthy)`。[Omni API 接入契约](specs/foundation/omni-deployment.md) |
| **业务卷与隔离备份 `<state-root>`** | 持久化 SQLite（`/data/business/studio.sqlite3`）挂载于独立业务卷，`PRAGMA integrity_check = ok`。切换 `9638c816` 前已停机留存静止库冷备 `<state-root>/backups/pre-persona-sarcasm-9638c816-20261217T151628Z.sqlite3`（`563,757,056` bytes、`chmod 600`、`PRAGMA integrity_check = ok`、`account_writes = 2464`）及 `deployment.env-before-9638c816-20261217T151628Z`（保留 `pre-active-ops-74c64727-20261217T144044Z.sqlite3`、`pre-persona-runtime-00b7c193-20261216T183709Z.sqlite3` 等历史回退基线）。此前已完成一次性 >7 天积压安全离线归档（归档 `481` 条过期互动与 `240` 条 >7 天 `pending_review` 草案、跳过 `4205` 条 >7 天批次待看项、清理 `5` 条陈旧暂停键），已发布回执与 `browsing_video_progress` 100% 完整保留。 |

## 运营与安全当前态

- **自主运营与自动化排班（24h Inbox + `10:00–22:30` 每日 Discovery 窗口）：**
  - 调度器运行中（`state = "running"`），24 小时常驻 Inbox 实时响应提及、回复与私信：`browsing.inbox_enabled = True`、`discovery_enabled = False`（基础关闭，由每日排班激活）、`mentions_enabled = True` / `replies_enabled = True` / `notification_interval_seconds = 90`、`messages.enabled = True` / `auto_poll = True` / `poll_interval_seconds = 90`。
  - 每日排班 `sch-346960d852fe`（`kind = "daily_window"`、`timezone = "Asia/Shanghai"`、`10:00–22:30`，对应工作站本地 UTC+4 `06:00–18:30`）：`scope_discovery = True`、`scope_inbox = True`、`stop_on_end = False`（日终收回 Discovery 权限并保留 24h Inbox 不断线）、`closeout = {"dynamic_mode": "automatic", "video_mode": "off"}`（已取消旧排班 `sch-7a05eef49851`）。
- **活跃活人档配额、探索源、配图与 T2 自动外发边界：**
  - 共享主配额：`max_per_hour = 15`、`max_per_day = 120`、`direct_quota_reserve = 4`、`min_comment_interval_seconds = 75`；私信独立限额 `messages.max_per_hour = 15` / `max_per_day = 80`。
  - Browsing 与探索源：`sources = ["recommend", "following"]`、`autonomous_topics = True`、`follow_draft_enabled = True`、`daily_watch_limit = 60`、`max_replies_per_video = 6`、`interval_seconds = 240`、`auto_downgrade_on_error = True`、`business_timezone = "Asia/Shanghai"`；未将第三方账号写入全局黑名单，Discovery 刷到假全自动套壳矩阵时仅凭可核实穿帮事实发轻度阴阳短评。
  - 动态策略：`dynamics.enabled = True`、`auto_publish = True`、`quiet_window_enabled = True`（`09:00–23:30`）、`evaluate_interval_seconds = 1800`、`min_post_interval_seconds = 10800`、`max_posts_per_day = 4`（保留日终收尾名额）。
  - 配图策略：`illustrations.use_memes = True`、`illustrations.generate_images = False`。
  - 授权 T2 自动发布：`top_level_auto_publish = True`、`reply_auto_publish = True`、`comment_like_auto_publish = True`、`video_like_auto_publish = True`、`video_fav_auto_publish = True`、`dynamic_like_auto_publish = True`、`messages.auto_send = True`、`dynamics.auto_publish = True`；`video_coin_auto_publish = False` 保持关闭。
- **上线后实机验收：**
  - `GET /healthz` 返回 `200 {"status":"ok"}`；已通过 Core API `PUT /api/v1/persona/characters/whale` 刷新线上激活的 `whale` 角色卡（`4` 条 `lore` 生效），`GET /api/v1/operations/automation` 维持 `state = "running"`、`discovery_paused = False`、`sch-346960d852fe` 正常排队。
  - 已完成 4 组 `POST /api/v1/agent/chat`（`temporary = true`）实机对话验收：普通手工视频无跑偏吐槽、摸鱼抓包嘴硬反咬、假全自动 MCN 矩阵触发 `active_lore` 轻度反串点破（含人工抽卡 / 脚本爬字幕 / 长程语义漂移）、熟人疲惫立刻收刺安抚，全程零 `<runtime_directive>` 泄露、零脏话。

## 下一轮规划：语义形态路由（`requested_form: "q" | "mature" | "auto"`）与双层 LoRA 解耦挂载

- **按请求路由形态（不改全局衣橱）：** `VisualPlan` / `operation_images` 新增单次请求字段 `requested_form: "q" | "mature" | "auto"`——反应表情/贴纸默认路由 `q`（Q 版），日常风景/插画配图默认路由 `mature` 或由模型按语境自动选择，全程不修改全局衣橱 `active_form`。
- **双层 LoRA 解耦解析与降级：** `EmbodimentService.resolve_visual_binding(..., requested_form=...)` 解析叠加适配器清单 `adapters: [identity_lora, optional_outfit_lora]`；当对应 LoRA 未加载或版本不兼容时透明降级为 `reference_only`。
- **角色无关生图 Worker 与开关启用：** `omni-avatar-api` 生图 worker 保持 100% 角色无关并支持多适配器 `adapters` 参数；待工作站实机完成 LoRA 生图验收后再开启 `illustrations.generate_images`。

## 后续接手运维提示

1. **沙盒阅读器镜像：** 若后续调整 `deploy/omni/reading-worker/` 或 `src/tuber_studio/agent/creative/browser_chromium.py`，继续随 `workstation` 目标镜像同步重构建 `reading-worker`。
2. **B 站外发出口与代理：** 若启用真实 B 站发评并涉及海外出口风控，发评专用可选代理配置 `BILIBILI_COMMENT_PROXY` 仅作用于 B 站发评链路，推理、看片抽帧与 WebUI 维持直连。[代理对照结果](../evaluations/results/avalon-fingerprint-egress-ab-20261129.md) · [数据迁移与恢复](specs/foundation/distributed-runtime.md#迁移备份与恢复)
3. **上线前必做：** 每次重构建或切换前先用 `sqlite3.Connection.backup` 留存新提交编号快照并保留原有历史备份；未闭环实测按 [当前计划](plans/current.md) 在受控窗口内逐项推进。
