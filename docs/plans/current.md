# 当前工作与待验收项

仅跟踪尚未闭环的实施工作、未完成实测与验收缺口；已合入主线并交付的能力维护在对应技术规范与 `evaluations/results/`，历史阶段记录由 Git 保留。

## 待闭环工作与验收项

| 领域 | 剩余工作与交付目标 | 完成条件与参考入口 |
| --- | --- | --- |
| 长期目标与触发扩展 | 从已有一次预约、日／周跟进、指定 UID 来信与指定评论楼提醒，扩展更多获准事件源及条件触发私有调研。 | 从活动页可查触发来源、读取范围与私有交付；重复事件只处理一次，撤权后停止后续动作。[跟踪指南](../guides/goal-event-tracking.md) · [常驻 Agent 契约](../specs/foundation/agent-runtime.md#常驻任务与恢复) |
| 连接器与受限工作区 | 从已有公开 HTTPS 阅读接管、私有附件与受限文件产物，扩展授权连接器及可读写文件格式。 | 按普通交办选取获准输入并取回成果；缩小授权、接管或取消后严格遵守新范围。[浏览器边界](../guides/private-browser.md) · [委派控制](../specs/foundation/agent-runtime.md#精细化委派与控制) |
| 通用任务与跨任务召回 | 扩展多步自然语言任务的条件组合、跨任务主题归并与按来源溯源召回。 | 核对条件未满足处理、改口交付、撤回引用及来源准确度。[任务控制](../specs/foundation/agent-runtime.md#精细化委派与控制) · [记忆实测](../../evaluations/results/owner-memory-20261119.md) |
| 视频投稿（Stage 3） | 在工作站已登录授权与合规成片前提下，完成单支成片经 `biliup` / Web 投稿的公开可见与匿名回查实测。 | `video_production.publish_mode` 受控确认后完成端到端投稿、`publish/recheck` 确认 `public_visible` 与零重复投稿。[视频投稿契约](../specs/operations/video-production.md) |
| 自主运营真实平台复验 | 在操作者授权的窗口内验证多轮自主运营、真实来信、人工修订后平台提交与匿名回查（含不同网络出口）。对评论、私信和动态分别检查选图、配图撤权和保留原正文的结果。 | 核对 `account_writes` 回执、风控退避、消息中心聚合、不可读附件处理、观众遗忘与平台可见性。[自主浏览规范](../specs/operations/autonomous-browsing.md) · [运营草稿配图](../specs/operations/generated-images.md) |
| 角色动态与虚构日常实地验收 | 用当前角色卡和已授权的脱敏样本回放普通动态与排班收尾，核对选题、上下文来源及写作自然度。验证独立虚构日常的跨日、撤回和角色切换。 | 在隔离运行中检查故事公开资格、草稿依赖、取消或续跑后行为和平台写入计数。[动态规范](../specs/operations/dynamic-operations.md) · [常驻 Agent 契约](../specs/foundation/agent-runtime.md) |
| 直播、点歌与持续负载 | 复验快慢脑的世界状态、公开回忆与播控，以及插件闭环。完成真实 B 站／抖音开播、礼物与断线恢复、首音 `p50`/`p95`、两小时持续混合负载，以及可选演唱模型与咪咕凭证链路。 | 使用实际播放器和平台回执核对连续两小时混合峰值。演唱模型与点歌凭证单独验收。[直播规范](../specs/live/live-and-media.md#验收) · [播放器回执](../../evaluations/results/live-handoff-ended-20261119.md) |
| 工作站上下文与心跳长稳实测 | 在实际网关与常驻工作站上测量前缀缓存、完整工具来回与窗口接近上限时的接续，复验 `liveness_stall_minutes` 告警和 `daily_digest` 定时日报。 | 实机采集服务报告的窗口、缓存命中和心跳日志，并核对工具回执、授权与日报幂等。[上下文规范](../specs/foundation/context-and-compaction.md) · [控制面规范](../specs/foundation/control-plane.md) |
| 多模态看帧普通网关复测 | 复检普通推理网关对视频标题、简介及画内烧录字与公开字幕区分的实读质量（此前整项未通过）。 | 使用同源样本核对关键字段覆盖率与零烧录字误报，达标前维持原有视觉门控。[普通画面实读](../../evaluations/results/p2-ordinary-frame-reading-20261119.md) |
| 游戏实机接入（星露谷 / PVZ） | 在统一 `LivePlugin` / `BaseGameAdapter` 插件注册与双通道动态发现契约下，推进星露谷 G2–G5（完整游戏日、弹幕互动、60 分钟连续实测）与植物大战僵尸授权安装后的 G4–G5 实机验收。 | 按各自实机阶段完成动作读回、人工接管、异常恢复、优雅下播边界与独立存档保护。[游戏实施计划](game-livestream.md) · [游戏契约](../specs/live/game-livestream.md) · [已有实机记录](../../evaluations/results/stardew-device-20261119.md) |
