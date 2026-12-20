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
| 角色动态与虚构日常实地验收 | 用当前角色卡和已授权的脱敏样本回放普通动态与排班收尾，核对选题、上下文来源及写作自然度。验证独立虚构日常的跨日、撤回和角色切换。 | 在隔离运行中检查故事公开资格、草稿依赖、取消或续跑后行为和平台写入计数。[动态规范](../specs/operations/dynamic-operations.md) · [隔离 Omni 回放](../../evaluations/results/20261214-isolated-omni-continuity.md) |
| 直播、点歌与持续负载 | 复验快慢脑的世界状态、公开回忆与播控，以及插件闭环。完成真实 B 站／抖音开播、礼物与断线恢复、首音 `p50`/`p95`、两小时持续混合负载，以及可选演唱模型与咪咕凭证链路。 | 使用实际播放器和平台回执核对连续两小时混合峰值。演唱模型与点歌凭证单独验收。[直播规范](../specs/live/live-and-media.md#验收) · [播放器回执](../../evaluations/results/live-handoff-ended-20261119.md) |
| 工作站上下文与心跳长稳实测 | 在实际网关与常驻工作站上测量前缀缓存、完整工具来回与窗口接近上限时的接续，复验 `liveness_stall_minutes` 告警和 `daily_digest` 定时日报。 | 实机采集服务报告的窗口、缓存命中和心跳日志，并核对工具回执、授权与日报幂等。[上下文规范](../specs/foundation/context-and-compaction.md) · [控制面规范](../specs/foundation/control-plane.md) |
| 多模态看帧普通网关复测 | 复检普通推理网关对视频标题、简介及画内烧录字与公开字幕区分的实读质量（此前整项未通过）。 | 使用同源样本核对关键字段覆盖率与零烧录字误报，达标前维持原有视觉门控。[普通画面实读](../../evaluations/results/p2-ordinary-frame-reading-20261119.md) |
| 游戏实机接入（星露谷 / PVZ） | 在统一 `LivePlugin` / `BaseGameAdapter` 插件注册与双通道动态发现契约下，推进星露谷 G2–G5（完整游戏日、弹幕互动、60 分钟连续实测）与植物大战僵尸授权安装后的 G4–G5 实机验收。 | 按各自实机阶段完成动作读回、人工接管、异常恢复、优雅下播边界与独立存档保护。[游戏实施计划](game-livestream.md) · [游戏契约](../specs/live/game-livestream.md) · [已有实机记录](../../evaluations/results/stardew-device-20261119.md) |

## Aqua 自主运营联验与持续复核

[路线图跨日联验](../../evaluations/results/20261219-roadmap-integration.md)覆盖正常与受限分支。以[工作站采样](../../evaluations/results/20261218-operations-baseline.md)和[隔离回放](../../evaluations/results/20261218-operations-replay.md)分别核对生产与候选版本。保留待核对提交、旧稿和授权。复验已有组合排班、手工改稿与收尾重试。继续按题材盲评开头、观点、发文必要性和旧话题的新信息，另核对真正收到的提及。

| 依赖顺序 | 任务 | 验收边界 |
| --- | --- | --- |
| 1 | 跨入口授权与插件验收 | [号主交办](../specs/foundation/agent-runtime.md#号主直接交办)与[逐条私信授权](../specs/foundation/memory.md#私人记忆授权与撤回)已接入 B 站。新渠道需先核验稳定身份，验收解绑、同名碰撞、退出个性化与授权收窄。继续验证普通用户跨平台身份核验，保持管理权限独立。 |
| 1a | 号主授权的系统资源设计与编辑 | [OC 卡首批](../guides/characters.md#让-aqua-设计当前角色卡)已接入 Chat、角色与声音和管理接口。[验收记录](../../evaluations/results/20261219-resource-editing.md)区分隔离测试与实机验证。后续在真实使用中核对创作风格和反馈，扩展其他资源须按[统一控制面](../specs/foundation/control-plane.md#号主授权的资源设计与编辑)声明独立字段、权限、修订和恢复，不复用角色卡授权。 |
| 2 | B 站委派与话题实测 | [真实网关与模拟平台回放](../../evaluations/results/20261218-owner-comment-assignment.md)已覆盖同题、补充、独立话题和不确定样例。继续以脱敏旧稿、长视频与多分 P 验证误判率，复核无法归属的旧回执。真实发布需限定账号、视频、正文和提及范围，分别核实平台受理、提及送达和公开可见。 |
| 3 | 角色生活、关系与升级体验 | [世界状态与逐人关系](../specs/foundation/memory.md#世界状态与逐人关系)已接入文字、通话、私信和直播。普通语音播放回执和独立日历取材已接入。用真实设备复验打断、重连、系统升级前后同题反馈与节日换装出图，扩大重复话题同义改写样本。[本批验收](../../evaluations/results/20261218-world-state.md) |
| 3a | 全渠道自然收尾复验 | [社交决策与跨楼记忆](../specs/operations/social-interactions.md)已接入。用脱敏样本继续做盲评，分别统计无价值首评、附和、跨楼同义重复、漏回、夹带工作汇报及每百条候选实际 token。实测长聊、老梗重开、群聊旁观、直播与双工语音实际听感。 |
| 3b | 表情包与收件端复验 | [共享图库](../specs/operations/memes.md)和[渠道媒体能力](../specs/operations/social-transports.md)已接入。已用一张 GIF 验证真实模型多帧输入与四项标签，继续抽查语义、人工审核与真实会话，按账号、位置、权限分验送达和接收端播放。新增原生表情或图文能力须先有可核实的适配器支持。 |
| 3b 后续 | 分级入库与自主收藏复验 | 已接入[采集、授权与整理](../specs/operations/memes.md#采集授权与整理)。用实际授权来源观察重试、收藏和归档效果，抽核误选、撤权与未确认回执。后续按真实账号、会话和可用位置分开复验平台送达及接收端播放。 |
| 4 | 作息、直播和创作共用日程 | [共用日程](../specs/operations/autonomous-browsing.md#共用日程)已接入作息、探索、互动、本地直播、自主选题制片与下播后高光切片。下一步用实际演出页、录制和渲染设备复核让出时延、超时下播和可用时长估计。[日程验收](../../evaluations/results/20261218-shared-agenda.md) |
| 5 | 录播和创作空间 | [本地录播与创作空间](../specs/live/live-and-media.md#录播创作空间与高光)已接入默认 50 GiB 总额、5 天可配置保留、录播归属、复剪工程引用保护及号主指定清理。下一步在目标设备以实际演出页核对长场景负载、磁盘水位、原声延迟、断线和平台推流回执。常规录制保持关闭。[隔离验收](../../evaluations/results/20261218-replay-space.md) |
| 6 | 高光与 Code to Video | [制片与复核](../specs/operations/video-production.md#25-选题复剪和反馈)已接入自主选题、原声复剪、版本审核、投稿前复核、反馈和单因素盲评。[两支本地样片与隔离验收](../../evaluations/results/20261218-code-to-video.md)已完成。下一步在目标环境用实际演出复验复问选段、情绪与时码，再用当前网关复验自主构思和音色。仅按号主授权范围验证单支真实投稿、回执和公开反馈，持续比较剪辑质量。 |
| 7 | QQ 与微信实机验收 | [渠道插件与工作台](../specs/operations/social-transports.md)已通过[隔离回放](../../evaluations/results/20261219-social-channels.md)。待用获准账号核实 QQ 与 Aqua 专用普通微信的好友私聊、受邀入群、群提及和非提及、主动联系、换绑撤权、重启恢复与实际送达。iLink 单验扫码者私聊，未验证的能力保持关闭。 |
| 8 | 自主生活与动态节奏 | [隔离验收](../../evaluations/results/20261220-autonomous-life.md)、[工作站切换与首轮实测](../../evaluations/results/20261220-workstation-life.md)和[三机位与缓存实测](../../evaluations/results/20261220-home-workstation.md)已完成。后续按同角色等长窗口复验新来信到达与接收端可见、长期发布频率、点名、跨视频选材、模型盲评、每百候选用量和空间占用。实机视频编码与直播源撤权另验。独立 Pets 形象暂缓。 |
