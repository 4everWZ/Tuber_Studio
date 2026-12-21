# Tuber Studio 接手指南

**下一步先看日间自动探索。** 最近一次实机记录截至 2026-12-21 01:23（UTC+8）。夜间收件正常，指定视频预览取得字幕和草稿，日间自动建轮只做过隔离对照。接手时先核实现场版本和观察窗口，保留原排班与未结回执。

**本地开发与现场分开核对。** 12 月 21 日的[互动与陪伴联验](../evaluations/results/20261221-aqua-interaction.md)覆盖工坊与独立 Omni 通话网关。两仓本地代码未部署，机器版本、原角色卡、渠道授权、排班与发布上限沿用现场。复验先读取网关实报能力，再走隔离账号与临时数据目录。缺少视觉能力时只验语音，外部无原生通话时不拨号。不要用已发布记录倒推本批代码的表现。

## 从这里开始

1. 在仓库根目录执行 `git status -sb` 和 `git log -5 --oneline`，读[仓库约定](../AGENTS.md)。保留已有工作区修改。看[当前计划](plans/current.md)选择任务，按[文档索引](README.md)找对应规范。
2. 有工作站巡检权限时，按[只读巡检步骤](../.agents/skills/tuber-operations-audit/references/http-audit.md)确认实际镜像、启动时间、业务时区及账号和角色版本。发生切换就分段统计。凭据只经获准环境传入。没有现场权限时沿用下方时间戳，注明缺少新样本。
3. 先看 10:00–22:30 内首个具备探索条件的时段，比较[部署时的联验记录](../evaluations/results/20261221-receipt-recovery.md)。下表均为只读请求。等待自然流量，不点发布、重评或手动重读来证明自动运行。

| 检查顺序 | 读哪里 | 怎样判断 |
| --- | --- | --- |
| 运行与排班 | `GET /healthz`、`GET /api/v1/operations/automation` | 核对 `state`、急停、有效排班和 `discovery.enabled`。基础开关 `configured_enabled` 可关闭。未建轮时先看当日观看额度、读取退避、积压和已有轮次。 |
| 自动探索 | `GET /api/v1/operations/rounds`、`GET /api/v1/operations/tasks` | 同一账号和角色下找到新增的 `source_pipeline=discovery` 非预览轮，关联任务，确认观看或回访进度推进。人工预览、仅收件、仅健康检查都不能证明这一项。没有候选或缺少覆盖时保留待验。 |
| 收件与写入 | `GET /api/v1/operations/inbox`、`GET /api/v1/operations/intents` | 对照 `inbox.processing_allowed`、`inbox.write_restriction`、`reconciliation_pending` 与原意图。无关收件应能处理，原目标不能多出一次提交。自动发送就绪不证明送达。 |

## 本次交付基线

- 本次实机验收记录对应 `cfdd148d`。核心、阅读进程和 HTTPS 入口使用应用镜像 `2fa0b3ad`，微信宿主为 `45501e5a`。独立推理网关未随本批切换。后续文档和检查工具的提交不改变这次部署基线。
- 最近切换后四个服务健康，原账号、角色版本 3 和 8 条排班保留，运营运行中且未急停。全天收件，按业务时区每天 10:00–22:30 增开探索。**冷启动后总开关待命**，保留排班和权限。仅在号主授权范围内恢复。
- 01:19:37 的单视频手动预览读到 140 个证据引用，生成 3 条楼内待审稿，主评和实发均为 0。达到该轮 16 次模型调用预算后保存检查点，属部分完成。同期收件正常。保留原检查点，勿将预览稿转为自动发送。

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
- 切换前盘点在途任务、授权和回执，优雅停机后按[托管快照流程](specs/foundation/backup-rotation.md#部署流程)备份并离线验证。快照文件名中的提交是切换目标，回退应用按旧配置确定。下列两份在交接时已断网恢复验证，使用前复核轮转后的可用性和配套 `deployment.env-before-<目标应用提交>` 配置。

| 回退范围 | 原应用 | 切换前快照 |
| --- | --- | --- |
| 最近切换 | `3daa8511` | `managed/pre-deploy-2fa0b3ad-20261220T171815Z.sqlite3.gz` |
| 本批修复前 | `e7ae9408` | `managed/pre-deploy-fca706fc-20261220T165545Z.sqlite3.gz` |

优先回退兼容的应用和配置，保留当前业务库。恢复整库前先保护新增回执、授权、会话与作品。旧程序不识别冷表时，先按[历史存储与回退](specs/foundation/history-storage.md)停机全域还原。不要用 `cb95edbd` 恢复运营。迁移包、冷表整理前的快照、事故救援库与 WAL 属于独立保留资料，见[清理与保留记录](../evaluations/results/20261219-backup-rotation.md)。

## 交给下一位之前

把同一版本、同一观察窗的结论和限制写入脱敏验收记录，更新[待验收项](plans/current.md)，在本页替换基线、回退配对和下一步。旧部署详情从 Git 查询。没有取得的回执和没有跑过的场次保持待验。
