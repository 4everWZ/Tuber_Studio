# Aqua Studio 接手指南

**工作站基线，2026-12-25 21:20（UTC+8）。** 应用 `a59c75d8`，Aqua 版本 4。已部署普通单图动态原地换图能力，原动态未修改，待号主确认替换图片。品牌 Aqua Studio，普通聊天可接收并观察图像，真实号主消息已将一张精确图库图片绑定到原待审动态，原文保持，获准发布后平台确认。见[图片感知与发布验收](../evaluations/results/20261225-owner-image-release.md)。绑定搭档主动 @ 时优先考虑针对作品的个人反应，仍可沉默。见[提及权重发布验收](../evaluations/results/20261223-partner-mention.md)。见[收官验收](../evaluations/results/20261222-life-release.md)和[互动决策与生活表达](../evaluations/results/20261222-decision-chain.md)。评论回放零写入。此前获授权的冬至动态已原地修订，另两条修订建议未采用。恢复工具新增[暂存启用核对](specs/foundation/backup-rotation.md)。

原生 @ 先读作品，楼内同时看讨论，再决定是否回应。见[点名看作品回放](../evaluations/results/20261222-work-invitation.md)。 自主运营已恢复，预检通过。8 条排班中唯一启用的探索与收件排班和每日窗口均为北京时间 19:00–21:00。B 站公开互动只在此时段自动读取和处理，包括号主的 @。主评和楼内回复均已恢复自动发布，是否互动由角色判断。没有号主专属回复权限。私聊和约定照旧。图库可用，自动生图关闭。原有一条待核对主评保留，未补发。见[上线验收](../evaluations/results/20261222-comment-window.md)。

**先看[发布验收与同账号评论接续](../evaluations/results/20261222-account-comments.md)和[作息、互动和尾鳍实机对照](../evaluations/results/20261222-aqua-window.md)。** 同账号评论接续已经部署。工坊读到的手动评论可作为同楼背景，未绑定回执的发言不归入角色亲历。真实后续追问等自然来信验证。长聊先核对原楼与送达记录。

## 从这里开始

1. 在仓库根目录执行 `git status -sb` 和 `git log -5 --oneline`，读[仓库约定](../AGENTS.md)。保留已有工作区修改。看[当前计划](plans/current.md)选择任务，按[文档索引](README.md)找对应规范。
2. 有工作站巡检权限时，按[只读巡检步骤](../.agents/skills/tuber-operations-audit/references/http-audit.md)确认实际镜像、启动时间、业务时区及账号和角色版本。发生切换就分段统计。凭据只经获准环境传入。没有现场权限时沿用下方时间戳，注明缺少新样本。
3. 下表均为只读请求。本次在放风窗口外重启，已恢复运行，下一次窗口观察自然收尾，比较[早间联验记录](../evaluations/results/20261221-receipt-recovery.md)。等待自然流量，不点发布、重评或手动重读来证明自动运行。

| 检查顺序 | 读哪里 | 怎样判断 |
| --- | --- | --- |
| 运行与排班 | `GET /healthz`、`GET /api/v1/operations/automation` | 核对 `state`、急停、有效排班和 `discovery.enabled`。基础开关 `configured_enabled` 可关闭。未建轮时先看当日观看额度、读取退避、积压和已有轮次。 |
| 自动探索 | `GET /api/v1/operations/rounds`、`GET /api/v1/operations/tasks` | 同一账号和角色下找到新增的 `source_pipeline=discovery` 非预览轮，关联任务，确认观看或回访进度推进。人工预览、仅收件、仅健康检查都不能证明这一项。没有候选或缺少覆盖时保留待验。 |
| 收件与写入 | `GET /api/v1/operations/inbox`、`GET /api/v1/operations/intents` | 窗外公开互动的 `inbox.processing_allowed` 为假，私信独立。开窗后对照 `inbox.write_restriction`、`reconciliation_pending` 与原意图。无关收件应能处理，原目标不能多出一次提交。自动发送就绪不证明送达。 |

## 本次交付基线

- 工坊核心、阅读进程和 HTTPS 入口均运行 `a59c75d8`，基于原镜像更新程序和工作台资源。按部署指南三者同镜像替换，窗口外确认无活动轮次或外发队列后优雅停机；不改排班或中断阅读。微信宿主保留 `45501e5a`。Omni 更新了图片工作进程 `53d222b`，现场原有适配器改动已合入 `8717fc8`。网关保留原构建 `4c05821`，未切换模型。见[服务仓交接](https://github.com/4everWZ/omni-avatar-api/blob/2c6ebbc/docs/deployment/workstation.md)。
- 切换后四个工坊服务健康。窗口外文本租约空闲，自动生图关闭。网关健康但推理休眠是正常待命状态。检查 `autonomous_window`、`text_lease`、当前总开关和[按需推理](specs/foundation/omni-deployment.md)。只有此前启用且授权仍有效的实例才自动恢复剩余时段。
- 现场已升级到 Aqua 版本 4，保留原先的角色与形象绑定。Q 版女仆装与常规版常服的侧身原垫图和 LoRA 绑定保留，自动生图关闭。Qwen Image 2.1 仅在独立环境做无 LoRA 对照，未切换线上生图后端。
- 主评里主动 @ 号主的授权保留。号主与其他观众共用楼内回复权限。没有试发。开窗后按游标核对通知、原楼、角色选择和平台回执。连续两条评论未公开可见会触发 30 分钟临时暂停，冷却到期按当时的时段和权限执行。五个外部社交通道均离线。早间预览检查点和历史待审稿保留。

## 容易误处理的记录

| 记录（UTC+8） | 已知事实 | 接手动作 |
| --- | --- | --- |
| 12 月 20 日 14:19 带图主评 | 只有 1 次发送尝试。旧版 221 条为核对记录。新版读回 19 条，覆盖提交秒但无唯一匹配，实际送达仍未知。 | 只沿原记录[核对回执](specs/operations/comment-operations.md#只读回执核对)。不得重发、清空、手工结算或绕过原目标保护。核对次数增长不等于发送次数增长。 |
| 12 月 20 日 18:44 生成无效 | 返回结构可读，`unverified_evidence` 表示依据无法定位到原评或已读片段。 | 保留原稿和诊断，核对来源绑定。与发送故障、预算检查点分别统计。 |
| 12 月 19 日 18:20 私信 | 已按当时权限重评一次，次日 18:22:31 有送达回执，未核验已读。 | 不再重评或补发。12 月 20 日 12:39 的故障信关联另一条历史拒发，仍待人工核查。见[私信与故障信证据](../evaluations/results/20261220-agent-release.md#真实来信与故障信)。 |

后续真实来信按渠道区分人、服务、系统和未知来源。意外交接失败由系统投信，Aqua 无需轮询。QQ 尚需凭据、HTTPS 回调与订阅，微信宿主尚未扫码绑定。按[社交接入](specs/operations/social-transports.md)核实后续变化，保留号主扫码步骤。专栏缺已核验签名客户端，独立投稿开关默认关闭。

## 修改与验证

按[分层规范](specs/foundation/architecture.md)和[插件接入技能](../.agents/skills/tuber-plugin-development/SKILL.md)定位状态归属。调度和提交防重归 Operations，平台证据由渠道插件提供。新开关走所属域 `control_specs.py`。先用隔离样本复现，再核对工作台、API、自动路径和持久状态。

- 探索与待核对从[运行状态](../src/tuber_studio/operations/lifecycle.py)、[自主浏览](specs/operations/autonomous-browsing.md)和[提交恢复](specs/operations/operation-continuations.md)入手。可在仓库根目录运行以下定向回归。
- 互动质量看[社交回放](../.agents/skills/tuber-social-replay/SKILL.md)，核对首轮附和、跨楼重复与有内容的长聊。私域与窗口看[上下文验收](specs/foundation/context-and-compaction.md#失败与验收)。真实模型质量与平台送达要各自取证。

```sh
uv run --locked pytest -q tests/operations/test_browsing_scope_isolation.py tests/operations/test_browsing_preview_scope.py tests/operations/test_picture_receipts.py tests/infra/test_publication_reconciliation.py tests/operations/test_dm_handoff.py
```

## 后续接手运维提示

**运行期间只通过应用 HTTP 查看业务数据。** 禁止外部进程打开在线 SQLite，包括只读连接。需要表级证据时使用[断网静止副本](../.agents/skills/tuber-operations-audit/references/http-audit.md#静止备份核对)。巡检不触发业务动作、轮转或清理。

- 部署按[发布技能](../.agents/skills/tuber-workstation-release/SKILL.md)和[部署指南](guides/deployment.md)执行。在 [Compose 目录](../deploy/omni/README.md)保留原项目、环境、业务卷与五份配置，依次为 `app-compose.yml`、`workstation.compose.yml`、`app-business-data.compose.yml`、`workstation-backups.compose.yml`、`workstation-social.compose.yml`。核对 `TUBER_CORE_IMAGE` 和 `TUBER_WECHATY_IMAGE`，保留微信宿主的独立镜像与回执卷。阅读器随应用同步。发评专用代理只作用于 B 站发评，见[出口对照](../evaluations/results/avalon-fingerprint-egress-ab-20261129.md)。
- 切换前盘点在途任务、授权和回执，优雅停机后按[托管快照流程](specs/foundation/backup-rotation.md#部署流程)备份并离线验证。快照编号中的提交是切换目标，回退应用按旧配置确定。使用前核对轮转后的可用性。

| 回退范围 | 原应用 | 回退依据 |
| --- | --- | --- |
| 工坊 | `b67429d9` | 已校验托管快照 `a59c75d8-20261225T131929Z` 并保留同编号部署前配置。应用回退不覆盖升级后新增的发布回执。 |
| Omni 图片工作进程 | `omni-api-images:before-53d222b` | 按服务仓交接恢复旧镜像标签，只重建停止态图片容器，刷新控制器绑定并复核五类资源。 |
| Omni 按需启停 | 原常驻进程配置 | 参照服务仓 [实机验收](https://github.com/4everWZ/omni-avatar-api/blob/main/evaluations/results/workstation-on-demand-lifecycle-20261222.json)和保留的回退包，先恢复原服务再移除按需控制 |
| Omni 双工 | 切换前的双工镜像 | 保留标签 `omni-api-duplex:pre-20261221T122609Z`，按原 Compose 仅重建双工引擎 |

优先回退兼容的应用和配置，保留当前业务库。恢复整库前先保护新增回执、授权、会话与作品。旧程序不识别冷表时，先按[历史存储与回退](specs/foundation/history-storage.md)停机全域还原。不要用 `cb95edbd` 恢复运营。迁移包、冷表整理前的快照、事故救援库与 WAL 属于独立保留资料，见[清理与保留记录](../evaluations/results/20261219-backup-rotation.md)。

## 交给下一位之前

把同一版本、同一观察窗的结论和限制写入脱敏验收记录，更新[待验收项](plans/current.md)，在本页替换基线、回退配对和下一步。旧部署详情从 Git 查询。没有取得的回执和没有跑过的场次保持待验。
