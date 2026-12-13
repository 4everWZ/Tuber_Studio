# 当前工作与待验收项

仅跟踪尚未闭环的实施工作、未完成实测与验收缺口；已合入主线并交付的能力维护在对应技术规范与 `evaluations/results/`，历史阶段记录由 Git 保留。

## 已合入里程碑（M1–M4）

- **M1（6 级身份识别与社交图谱缓存）**：`core/identity.py` 实现严格按平台 UID 判定的 6 级 `ActorTier`（`bound_owner` / `self_account` / `trusted_circle` / `mutual_or_following` / `familiar_viewer` / `stranger`）、`owner_uids` 主号+副号与 `owner_address` 绑定；`BilibiliSocialGraphService` 只读同步关注／特别关注／互关／粉丝关系；`LiveSessionRunnerMixin.pick()` 优先调度 `bound_owner` 弹幕；`operations` 新增 `browsing.trusted_uids` 与 `browsing.social_graph_sync_enabled`。
- **M2（B 站扩展 Feeds、消息中心与投币／关注草稿链路）**：新增 `BilibiliAccountStatsService`（`/api/v1/account/stats`）与对话单轮 `instant_read(action="account_status")`；`ActivityFeedCollector` 聚合 `like_received` / `system_notice` / `new_follower` / `follow_update` / `work_milestone` 并按 `Event×Tier` 二维路由（`browsing.activity_routing`：`archive_only` / `pulse_only` / `interact`）接入 `/api/v1/operations/messages-center` 与前端「消息中心」；发现源新增 `following`；新增 `coin_video`（`browsing.video_coin_enabled`、`browsing.daily_coin_limit`、T2 守卫 `browsing.video_coin_auto_publish`）与只读人工审批 `follow_drafts`（`/api/v1/operations/follow-drafts*`）。
- **M3（直播事件驱动与 World-State 无状态投影）**：`live:*` 作用域脱离 `ContextManager` 历史拼接，改由 `build_live_world_state_messages` + `project_world_state()` 构造无状态快照（含 `recent_spoken`、`session_milestones` 与异步非阻塞 `narrative_summary`）；`LiveLookup.generate` 支持单轮 `SKIP`、`recall_session`、`plugin_intent`（经 `LivePluginRegistry` 校验及 90s 冷却）与 `status="account"` 分片。
- **M4（前缀缓存对齐、反模板、作息日程、防幻觉、心跳守望与观众遗忘）**：Prompt 改为前缀缓存友好排序并在尾部注入易变时钟与 `VOLATILE_RULE_ANCHOR`；新增角色无关 `anti_template` 防重复开头提示与 `DailyRoutineService`（`/api/v1/persona/daily-routine*`、T0 `persona.daily_routine_enabled`）；私信／评论／动态统一对不可读附件注入防幻觉提示（`MEDIA_ANTI_HALLUCINATION_CUE`）；Heartbeat 增加 `liveness_stall_minutes` 卡死守望与幂等 `daily_digest` 日报；支持 `browsing.audience_self_forget_enabled` 观众自助遗忘与重新启用（保留审计与平台回执）。

## 待闭环工作与验收项

| 领域 | 剩余工作与交付目标 | 完成条件与参考入口 |
| --- | --- | --- |
| 长期目标与触发扩展 | 从已有一次预约、日／周跟进、指定 UID 来信与指定评论楼提醒，扩展更多获准事件源及条件触发私有调研。 | 从活动页可查触发来源、读取范围与私有交付；重复事件只处理一次，撤权后停止后续动作。[跟踪指南](../guides/goal-event-tracking.md) · [常驻 Agent 契约](../specs/foundation/agent-runtime.md#常驻任务与恢复) |
| 连接器与受限工作区 | 从已有公开 HTTPS 阅读接管、私有附件与受限文件产物，扩展授权连接器及可读写文件格式。 | 按普通交办选取获准输入并取回成果；缩小授权、接管或取消后严格遵守新范围。[浏览器边界](../guides/private-browser.md) · [委派控制](../specs/foundation/agent-runtime.md#精细化委派与控制) |
| 通用任务与跨任务召回 | 扩展多步自然语言任务的条件组合、跨任务主题归并与按来源溯源召回。 | 核对条件未满足处理、改口交付、撤回引用及来源准确度。[任务控制](../specs/foundation/agent-runtime.md#精细化委派与控制) · [记忆实测](../../evaluations/results/owner-memory-20261119.md) |
| 视频投稿（Stage 3） | 在工作站已登录授权与合规成片前提下，完成单支成片经 `biliup` / Web 投稿的公开可见与匿名回查实测。 | `video_production.publish_mode` 受控确认后完成端到端投稿、`publish/recheck` 确认 `public_visible` 与零重复投稿。[视频投稿契约](../specs/operations/video-production.md) |
| 自主运营真实平台复验 | 在操作者授权开启窗口内，复验多轮自主运营（含 M1 社交图谱同步、M2 消息中心五类 feed 与投币／关注草稿人工审批、M4 不可读附件拒编造与自助遗忘）的真实来信响应、人工修订后平台提交与匿名可见稳定性（含国内出口 / 代理链路）。 | 核对 `account_writes` 回执、风控退避、五类消息中心聚合及无自见折损。[自主浏览规范](../specs/operations/autonomous-browsing.md) · [代理 A/B 实测](../../evaluations/results/avalon-fingerprint-egress-ab-20261129.md) |
| 直播、点歌与持续负载 | 验证 M3 事件驱动 World-State 直播决策（`recent_spoken` / `session_milestones` / `narrative_summary` / `SKIP` / `recall_session` / `plugin_intent` / `status="account"`）与可插拔直播插件平台闭环，并完成真实 B 站／抖音开播、礼物与断线恢复、首音 `p50`/`p95`、两小时持续混合负载，以及可选演唱模型与咪咕凭证链路。 | 完成自动化回归与浏览器验收，以及连续两小时混合峰值压测与真实平台回执；演唱模型与点歌凭证按各自准入单独验收。[直播规范](../specs/live/live-and-media.md#验收) · [播放器回执](../../evaluations/results/live-handoff-ended-20261119.md) |
| 工作站前缀缓存与心跳长稳实测 | 在真实部署推理网关与常驻工作站上验证 M4 Prefix Cache 命中率、跨渠道 `DailyRoutineService` 作息一致性、`liveness_stall_minutes` 卡死告警与 `daily_digest` 定时日报。 | 实机采集缓存命中与长稳心跳日志，确认零越权与重复日报。[控制面规范](../specs/foundation/control-plane.md) |
| 多模态看帧普通网关复测 | 复检普通推理网关对视频标题、简介及画内烧录字与公开字幕区分的实读质量（此前整项未通过）。 | 使用同源样本核对关键字段覆盖率与零烧录字误报，达标前维持原有视觉门控。[普通画面实读](../../evaluations/results/p2-ordinary-frame-reading-20261119.md) |
| 游戏实机接入（星露谷 / PVZ） | 在统一 `LivePlugin` / `BaseGameAdapter` 插件注册与双通道动态发现契约下，推进星露谷 G2–G5（完整游戏日、弹幕互动、60 分钟连续实测）与植物大战僵尸授权安装后的 G4–G5 实机验收。 | 按各自实机阶段完成动作读回、人工接管、异常恢复、优雅下播边界与独立存档保护。[游戏实施计划](game-livestream.md) · [游戏契约](../specs/live/game-livestream.md) · [已有实机记录](../../evaluations/results/stardew-device-20261119.md) |
