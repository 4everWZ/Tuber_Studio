# 工作站部署交接

> 本文件仅记录工作站当前接手状态、镜像基线与运维边界；架构契约与历史里程碑由 `docs/specs/` 与 Git 历史维护。

## 当前运行基线（2026-12-20）

应用提交 `8f3b571e`，验收文档和巡检脚本另行快进。核心、阅读进程和 HTTPS 入口使用同版程序包，五份 Compose 覆盖不变。微信宿主为 `45501e5a`，QQ、微信个人号和 iLink 均未绑定。未扫码，独立推理网关不变。见[收件来源与运营复验](../evaluations/results/20261220-inbound-workstation.md)、[工作台和家园实测](../evaluations/results/20261220-workbench-loading.md)及[动态隔离回放](../evaluations/results/20261220-dynamic-editorial-replay.md)。

- 沿用原账号、角色版本、授权及 8 条排班。基础只响应消息，Asia/Shanghai 每天 10:00–22:30 同时探索并响应消息，结束后回到基础设置。关班动态保留自动判断，视频自主投稿关闭。切换后运营运行中，未急停，待核对提交为零。
- 12 月 19 日晚的 1 条用户会话来信有待审稿，未发送。另有 1 封旧历史记录的拒发故障信，已读、未重发。不要用待审稿总数推断漏回，按[来信覆盖和故障定位](specs/operations/private-messages.md#来信覆盖和故障定位)逐条排查。
- 最近两次切换前的应用及快照分别为 `45501e5a` 配 `managed/pre-deploy-8f3b571e-20261220T054328Z.sqlite3.gz`，`b0664303` 配 `managed/pre-deploy-45501e5a-20261220T052948Z.sqlite3.gz`。对应配置为 `deployment.env-before-<快照编号>`。均经断网恢复及完整性检查。旧版缺少完整的私信来源识别，回退时先暂停外发并保留当前回执，复核私信资格再恢复。不要用缺少历史收件边界修复的中间版本 `cb95edbd` 恢复自动运营。

## 2026-12-19 部署与存储记录

工作站应用版本为 `9cb99921`，文档单独提交。核心、阅读进程和网页入口使用 `tuber-studio-core:9cb99921`，微信宿主使用 `tuber-wechaty:9cb99921`，独立推理服务不变。见[社交接入与运营恢复](../evaluations/results/20261219-social-host.md)、[语音联验](../evaluations/results/20261219-voice-workstation.md)、[历史存储](../evaluations/results/20261219-agent-history.md)和[网关联验](../evaluations/results/20261219-optimized-gateway-operations.md)。

- 号主已明确要求恢复本次切换前的运营。切换后核对总开关运行中，未急停。基础配置仅消息响应，每天 10:00–22:30 同时开启主动探索和消息响应（Asia/Shanghai）。没有重建排班。视频自主投稿关闭，2 份成片待审。历史失败的 3 条私信和 1 条任务保留。Chat 和子代理采用 `high`。后续冷启动仍按常规待命。
- 在原四份 Compose 配置后追加 `workstation-social.compose.yml`，后续部署保留该覆盖和两项镜像变量。宿主独立运行，未扫码，未发起登录。QQ 回调只提供本机入口，尚需平台凭据、公网 HTTPS 转接及订阅。QQ、微信独立账号和 iLink 均未绑定。见[接入说明](specs/operations/social-transports.md)。
- 设置页可管理 Agent 历史存储。默认七天热存，空闲分批无损归档。只有冗余的旧观察时间和轮次关联支持号主预览确认清理，现场未清理。整理后库文件约 516.6 MiB，日常写入后会变化。
- 最近回退应用为 `58b95883`。停机快照 `managed/pre-deploy-9cb99921-20261219T155138Z.sqlite3.gz` 和 `deployment.env-before-9cb99921-20261219T155138Z` 配套。快照含 3,091 条原始写入、617 条观看进度、34 份私信草稿和 1 份控制预览。回退时先核对接入情况，停止独立宿主并保留其私有回执卷，恢复原四份 Compose 配置和旧环境。正常应用回退保留当前业务库。
- Compose 保留 `workstation-backups.compose.yml`。核心只挂载私有托管子目录，后续部署使用[部署快照和自动轮转](specs/foundation/backup-rotation.md)。初始保留策略为最近 3 份，按日 7、按周 4、按月 3。设置页可保护指定回退点。见[首次清理与自动轮转实测](../evaluations/results/20261219-backup-rotation.md)。
- 托管目录外保留首次冷表整理前的 `history-d1b4cca2-20261219T115402Z/pre-deploy.sqlite3.gz`、`history-113dcd8d-20261219T120319Z/pre-deploy.sqlite3.gz`、相应旧部署配置、迁移包及事故救援库与 WAL。旧命名专项快照已改存同名追加 `.gz`，有配套文件的整组追加 `.tar.gz`。两组重复件的保留名见本次清理记录。
- 切回 `e70fb137` 等不识别冷表的版本前，必须用支持冷表的程序停机执行[全域还原](specs/foundation/history-storage.md)。恢复整库前核对新增回执、工程和授权，不得用旧快照覆盖新增写入。运行中只经 HTTP 巡检。

## 上一版本技术基线与运维记录

以下为旧版本记录，供故障回溯使用。原有采样见[工作站只读基线](../evaluations/results/20261218-operations-baseline.md)和[隔离回放](../evaluations/results/20261218-operations-replay.md)。

| 组件 / 目录 | 当时接手状态 |
| --- | --- |
| **主仓 `<code-root>/Tuber_Studio`** | 本地与工作站 `main` 已同步并部署 `d1cd3c91`（在 `9638c816` 基础上合入三项稳定性与清理修复：1) `9d3cb6e6` + `d1cd3c91`：`AuthSessions.__init__` 改为无描述符 `lstat/chmod` 校验以避免在 POSIX 上剥夺已打开 `Store` 的 SQLite WAL 锁；2) `24c9db0f`：`uvicorn` 增加 `timeout_graceful_shutdown=15`、`lifespan` 对服务关闭加 `45s` 超时预算、并在 `Store.close()` 执行 `PRAGMA wal_checkpoint(TRUNCATE)` 配合 Compose `stop_grace_period: 75s`；3) `2cd37395`：`queue_selection`、`intents/batch-reject` 与前端清理按钮统一把公开发评 `unavailable_materials > 0` 纳入 `errored_only`）。工作站构建并运行 `workstation` 目标镜像 `tuber-studio-core:d1cd3c91`（保留 `tuber-studio-core:9638c816` / `74c64727` / `f4b14f10` / `00b7c193` 回退标签），`tuber-core` / `studio-edge` / `reading-worker` 三容器均处于 `Up (healthy)`。实机 `/proc/locks` 对照：旧版 `9638c816` 运行态对 `studio.sqlite3` 与 `-shm` 均无锁（`(none)`），升级至 `d1cd3c91` 并经正常流量后两者持续持有 `POSIX ADVISORY READ`（DB `1073741826..1073742335` 与 `-shm` 字节 `128`）且无 `(deleted)` FD；实测 `docker stop` 耗时 `682 ms`（日志 `Application shutdown complete.` / `Finished server process`，`uvicorn` 转发 `SIGTERM` 退出码 `143`，卷内零残留 `-wal`）。[Deploy Compose](../deploy/omni/README.md) · [部署指南](guides/deployment.md) · [LoRA 适配器与解耦指南](guides/lora-adapters.md) · [真实活人感离线评测](../evaluations/operations/grounded_sightings_eval.py) |
| **推理与双工 `<code-root>/omni-avatar-api`** | 独立服务仓 `feat/workstation-low-vram` 与 `main` 同步至 `b3a9509`，工作站检出已同步至 `b3a9509`；`omni-gateway`、`llm-engine`、`omni-engine`、`omni-tts`、`omni-asr`、`omni-images` 六容器保持不中断运行并全数处于 `Up (healthy)`。[Omni API 接入契约](specs/foundation/omni-deployment.md) |
| **业务卷与隔离备份 `<state-root>`** | 持久化 SQLite（`/data/business/studio.sqlite3`）挂载于独立业务卷，`PRAGMA integrity_check = ok`。本次部署 `d1cd3c91` 前已停机留存静止库冷备 `<state-root>/backups/pre-deploy-d1cd3c91-20261217T170436Z.sqlite3`（`563,867,648` bytes、`chmod 600`、`PRAGMA integrity_check = ok`、`approved=0`、`rejected=590`）及 `deployment.env-before-d1cd3c91-20261217T170436Z`（并保留 `pre-persona-sarcasm-9638c816-20261217T151628Z.sqlite3` 等历史回退基线）。2026-12-17 批量拒绝 26 条滞留 `approved` 草稿期间曾发生 WAL 脱钩事故：外部热备脚本关闭连接时因旧版 `AuthSessions.__init__` 导致的核心 POSIX 锁丢失触发 `-wal`/`-shm` unlink，随后的 `docker stop -t 90` 超时 `SIGKILL (137)`；已由停机前抢救的 `rescue-20261217T155830Z.sqlite3`（`563,855,360` bytes）+ `rescue-20261217T155830Z.sqlite3-wal`（`4,124,152` bytes）离线 `wal_checkpoint(TRUNCATE)` 恢复至 `studio.sqlite3`（`563,867,648` bytes、`integrity_check = ok`、`approved=0`、`rejected=590`）并留存 `pre-intent-cleanup-20261217T155357Z.sqlite3`（`563,855,360` bytes）与 `pre-restore-killed-20261217T160300Z.sqlite3`（`563,855,360` bytes）在 `<state-root>/backups/`。此前已完成一次性 >7 天积压安全离线归档（归档 `481` 条过期互动与 `240` 条 >7 天 `pending_review` 草案、跳过 `4205` 条 >7 天批次待看项、清理 `5` 条陈旧暂停键），已发布回执与 `browsing_video_progress` 100% 完整保留。 |

## 上一版本运营与安全记录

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
3. **上线前必做：** 严禁在 `tuber-core` 运行期间从任何外部进程打开 `/data/business/studio.sqlite3`（即便是只读巡检也应走应用 HTTP API）。每次重构建或切换前，必须先优雅停止 `tuber-core`，再启动挂载同一业务卷的一次性辅助容器通过 `sqlite3.Connection.backup` 留存新提交编号冷备（`chmod 600` 并校验 `PRAGMA integrity_check = ok`）并保留原有历史备份；未闭环实测按 [当前计划](plans/current.md) 在受控窗口内逐项推进。
