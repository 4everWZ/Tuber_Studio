# 统一控制面与风险分层规范（Control Plane）

本文档定义 Tuber Studio 面向对话控制、工作台界面与定时排班的统一控制面（Control Plane）架构：涵盖 `live` / `operations` / `persona` / `system` 四域契约、风险分级（`T0` / `T1` / `T2`）、Base + Override 临时覆盖生命周期、Stage-1 / Stage-2 两阶段路由编译、确认／取消／撤销回滚机制以及防漂移架构守卫。

每日自主运营窗口由 `operations` 域的 `browsing.autonomous_window` 统一管理，T1，仅持久生效。设置页与 Chat 共同读取是否启用、时区、开始及结束时间。关闭限制会放开全天时段，停用自主运营请关闭总开关。窗口不授予发布权限，开启窗口也不会清除急停。详见[运营指南](../../guides/operations.md)。

`browsing.owner_mention_auto_publish` 控制号主用绑定主账号原生点名后的楼内自动回复权限。它是仅持久生效的 T2 开关，默认关闭。工作台角色权限和 Chat 受限 T2 确认流程读写同一设置，普通控制查询不返回该项。通过 `GET /api/v1/control/t2-approvals` 的 `allowed_targets` 核对持久值。它不更改 `browsing.reply_auto_publish` 或其他人的审核策略。

允许在主评中主动提及号主是独立的 `browsing.public_owner_mentions_enabled`，T1，仅持久生效，默认关闭。它只允许选取公开提及对象，不能启动探索或改变自动发布、收件、私聊及来电权限。授权和送达的判定见[评论规范](../operations/comment-operations.md)。

工坊来电策略由 `PrivateCallPolicy` 定义，`system.private_call.*` 在通用控制面只读。允许来电和渠道名单均为 T2，在专用入口设置。社交权限页与通话管理器同步工坊来电开关，来电前再次校验渠道、授权版本、时段和事项类型。预约只记录意图，接听不会打开摄像头或屏幕。

## 验收现状

四域字段注册、覆盖生命周期和风险门控由 [架构覆盖测试](../../../tests/architecture/test_control_plane_coverage.py) 核对。跨设备状态同步和工作站行为按[当前验收计划](../../plans/current.md)跟进。

## 一、四层架构职责

控制面沿全仓单向分层 DAG（`L0 core -> L1 infra -> L2 persona -> L3 {live, operations, agent} -> L4 app`）组织，严禁在路由层、Chat Router 或前端私自维护分散的字段白名单或关键词正则拦截表：

| 分层 | 模块定位 | 核心职责 |
| --- | --- | --- |
| **L0 原语层** | `src/tuber_studio/core/control_plane.py` | 定义零内部依赖的契约类型：`RiskTier`、`ControlScope`、`ControlDomain`（`live` \| `operations` \| `persona` \| `system`）、`ControlKind`、`ControlFieldSpec`、`ControlOp`、`ControlBatch`、`ControlDiffItem`、`BlockedT2Item`、`ControlPlanPreview`、`ControlExecutionReceipt`、`ControlUndoResult`、`DomainControlProvider` 协议，以及 `compute_scope_hash` / `merge_effective_dict`。 |
| **L2/L3 领域声明与覆盖层** | 各域 `control_specs.py`（`live` / `operations` 经 `facade.py` 暴露；`persona` 位于 L2 `persona/control_specs.py`）与 `overrides.py` / `schedules.py` | 声明 `ControlFieldSpec`（含 `risk_tier`、`allowed_scopes`、`model_binding` 与 `settings_href`）及 `*_INTERNAL_ONLY_FIELDS` 说明；管理 Base + Override 叠加读取、预设宏展开、T1 预览脱敏与场次/排班自动清理。 |
| **L3 控制引擎与路由层** | `src/tuber_studio/agent/control/` 与 `agent/chat/` | 每个运行时由 `ControlService` 统一持有四域 `ControlRegistry`、审计、执行锁和待确认预览；`ControlPlaneEngine` 负责宏展开、T2 拆出拦截、Pydantic 校验、乐观锁校验、批内失败逆序回滚、`control_audit` 落库与防漂移撤销；`compiler.py` 负责 Stage-2 单域及跨多域复合编译。Chat 仅将服务状态呈现为卡片。 |
| **L4 HTTP 与前端同步层** | `app/routes/{control,live,operations,persona,agent}.py`、`frontend/src/` | 暴露 `/api/v1/control/*`、`/api/v1/agent/chat/turns/{request_id}/{control-confirm,control-cancel,refresh-confirmation}`、`/api/v1/persona/scene-mode`、`/api/v1/persona/activity-state/settings` 及 `/api/v1/operations/messages/policy` 等路由。各工作台从共享领域状态读生效配置，认证的 `/api/v1/control/events` 通过 SSE `control_updated` 和 `tuber:control-sync` 通知跨入口回读。界面显示时区独立于 B 站浏览器指纹。 |

> **依赖边界提示：** `agent/` 仅通过 `live.facade`、`operations.facade`、`persona.control_specs`（L2）获取 `DomainControlProvider`，禁止直接跨导入其他 L3 域内部实现；L2 `persona` 严禁反向导入 `live`、`operations` 或 `agent`。

### 独立执行与跨入口同步

控制目录、临时覆盖查询及清理、控制批次确认、撤销、更新通知均可独立注册与运行，无需初始化 Chat、对话会话或转录表。获验证身份的社交号主命令和 Chat 通过同一个运行时服务校验并执行可写 T0 控制。工作台领域接口继续使用所属域的模型和服务，成功写入后由控制更新流通知其他入口回读，未通过校验及只读查询不产生配置更新。

- `POST /api/v1/control/previews/{request_id}` 使用 `ControlBatch` 生成并持久化预览（含 `expires_at` 时效与 `preview_version` 预览版本）；`GET /api/v1/control/approvals` 与 `GET /api/v1/control/approvals/{request_id}` 返回与工坊 Chat 确认胶囊及外部渠道（Telegram 按钮、QQ/微信确认码）一致的操作、目标、风险、时效、作用域和派发状态；`POST .../confirm` 选择执行项，可切换预览明确允许的 `persistent` 与 `session` 作用域。两个作用域分别记录乐观并发快照。确认前复核号主授权代次、时效、预览版本、角色与账号；并发双击、过期按钮、转发/引用确认码及群聊均不能执行，重复确认不产生二次写入。通用控制引擎与普通 T1 通道继续拦截全部 T2 项。
- 受限 T2 二次确认专用通道（`/api/v1/control/t2-approvals*` 与 `HighRiskSwitchCommand`）仅受理已注册运营自动发布开关与私信自动发送开关（`browsing.*_auto_publish`、`dynamics.auto_publish`、`messages.auto_send`），保持固定 `T2` 与 `persistent` 作用域。申请仅允许由已鉴权工坊号主（API / Chat `/高危开启|关闭` / `/t2`）或同时开启「普通委派」与「外部高危确认」的已核验号主私聊明确提出，模型普通工具不能自动创建或执行。工坊 Chat 与工作台展示 `control_t2_confirmation` 胶囊预览并要求一次性二次确认令牌；外部仅允许在设置页另行显式开启高危确认的渠道接收与确认（Telegram `t2a/t2c` 按钮或 QQ/微信 `T2CONFIRM/T2CANCEL` 确认码），强绑定原会话、操作值、预览版本、底层状态快照、账号角色版本、权限 epoch、短时效（30–300 秒）与单次防重放。明确拒绝普通 T0/T1 目标、默认未授权渠道、群聊、语音、转发、引用、过期、换绑、预览后改值或重复请求，禁止批准渠道自身授权变更；登录、凭据、换绑、清库继续专页确认。执行复用 `OperationsFacade` 领域设置服务并记入 `control_audit`（`max_risk_tier="T2"`）。
- `POST .../refresh` 刷新当前授权范围内的预览并更新 `preview_version` 与时效（使旧按钮/旧确认码失效），`POST .../cancel` 作废预览。旧版未持有独立授权绑定的未执行预览须重新提出。已执行、过期及取消状态持久保存，普通 Chat 记录读取这些状态，即使经另一入口（含已授权外部渠道）完成也能显示最终结果。
- `system.social.preferred_contact_channel` 为可写 T0 字段，支持 `persistent` 与 `session` 作用域；系统域临时覆盖统一接入 `SocialService` 的有时效覆盖表，并经 `GET /api/v1/control/overrides` 与 `DELETE /api/v1/control/overrides/system` 读写与清理。
- 会话覆盖的撤销绑定原授权代次、覆盖创建时间及排班编号；原场次结束后即使新场次恰好使用相同设置，也不能沿用旧撤销授权。持久设置仍按当前账号、角色与已执行字段的实际值核验漂移。
- 工作台控制流与原 Chat 回执流分开，控制流恢复连接时刷新设置。旧 Chat 事件流仍供兼容读取，客户端对同一控制更新只通过一个 SSE 入口刷新。

## 二、四域注册清单与字段边界

`ControlRegistry.for_runtime(runtime)` 统一注册以下 4 个控制域，并作为 `workbench_tools.capabilities(runtime)` 动态能力目录的唯一真相源：

| 控制域 | Provider 与覆盖存储 | 核心可调项与动作 | 领域内部保留项（`*_INTERNAL_ONLY_FIELDS`） |
| --- | --- | --- | --- |
| **`live`** | `LiveControlProvider`（`live/control_specs.py`，`live_session_overrides` + `live_schedules`） | `preset`（`chat_only`/`karaoke`/`game`/`custom` 宏展开）、`scene.*`、`options.*`（含 `options.wind_down_timeout_minutes`）、`music.*`、`music.online.*`、`interactive_rules.*`、`fine_settings.*`、`rundown.*`、`plugins.*`（`enabled_plugins`、`active_slot_plugins`、`rotation_enabled`、`rotation_pool`、`rotation_trigger`、`rotation_interval_minutes`、`plugin_settings`、`switch_active`，绑定 `LivePluginSessionConfig`）、`gifts.*`（`rules`、`unmatched_default_meaning`，绑定 `GiftCatalogConfig`）、`session.start`（T1）、`session.wind_down`（T1，优雅收尾下播）、`schedule.create`（T1）、`overrides.clear`。 | `LIVE_INTERNAL_ONLY_FIELDS`（运行态缓存与内部媒体参数） |
| **`operations`** | `OperationsControlProvider`（`operations/control_specs.py`，`operation_session_overrides` + `operation_schedules`） | `automation.enabled` / `automation.start`（T1） / `automation.stop`（T0）、`pipelines.*`、`quotas.*`（用户填 `0` 表示不限）、`channels.*`、`browsing.*`（含 `trusted_uids`、`social_graph_sync_enabled`、`activity_routing`、`video_coin_enabled`、`daily_coin_limit`、`follow_draft_enabled`、`like_feed_enabled`、`system_notice_enabled`、`follower_feed_enabled`、`follow_feed_enabled`、`work_milestone_enabled`、`audience_self_forget_enabled`）、`messages.*`、`dynamics.*`、`illustrations.*`、`schedules.create`（T1）、`schedules.cancel`（T0）、`overrides.clear`；所有 `*_auto_publish`（含 `browsing.video_coin_auto_publish`）与 `messages.auto_send` 固定标 T2 且仅限 `persistent` 作用域。 | `OPERATIONS_INTERNAL_ONLY_FIELDS`（急停联锁 `emergency`、单轮 token/时间预算、平台硬阈值） |
| **`persona`** | `PersonaControlProvider`（`persona/control_specs.py` + `control_overrides.py`，`persona_session_overrides`） | `scene_mode`（规范值 `chat`/`game`/`radio`/`work`，兼容旧别名 `daily`/`casual`→`chat`、`gaming`→`game`，默认 `chat`，T0 `persistent`/`session`）、`observer.enabled`（T0 `persistent`，绑定 `ObserverSettings.enabled`，控制后台零人设后置语义观察器 `NeutralObserverService`）、`always_on_activity_enabled`、`memory_dreaming_enabled`、`fictional_life_enabled`（三项均为 T0 `persistent`）、`embodiment.active_form`（`q`/`mature`，`T0` `persistent`/`session`，绑定 `EmbodimentStatePatch.active_form`）、`embodiment.active_outfit_id`（`T0` `persistent`/`session`，绑定 `EmbodimentStatePatch.active_outfit_id`）、`visual_self_anchor_enabled`（`T0` `persistent`，绑定 `VisualSelfAnchorSettings.enabled`）、`voice.profile`、`pets.enabled`（`persistent`/`session`）、`pets.selected_asset_id`、`memory.owner.{save,update,delete}`（T0）、`memory.public.{save,update}`（T1 脱敏预览）、`memes.harvester.*`、`memes.sync_sources`、`overrides.clear`。 | `PERSONA_INTERNAL_ONLY_FIELDS`（`Performance.avatar_enabled` 受设置页门控与媒体能力限制） |
| **`system`** | `SystemControlProvider`（`agent/control/system_specs.py`） | `system.health`、插件状态与启停，以及推理强度、心跳、视频和媒体缓存各自的 `control_specs.py` 登记的持久设置。对话可修改明确声明可写的 T0 字段，受保护项只返回工作台入口。 | 无 |

号主通过 Chat 或设置页修改 `system.reasoning.chat_effort` 和 `system.reasoning.subagent_effort`，分别控制前台与子代理，均为持久 T0，缺省为 `high`。`GET /api/v1/control/reasoning` 返回已保存偏好与当前模型实报档位，`PATCH` 只更新指定项。提交和撤销均在首项写入前校验整批所需档位，模型卡不可用时保留原值。

角色活动状态、后台记忆整理和私聊视觉自锚（`visual_self_anchor_enabled`）默认启用，角色虚构日常默认关闭。其中活动状态、记忆整理和虚构日常的取材、公开资格及撤回沿[常驻 Agent 契约](agent-runtime.md)。

系统域中，`system.video.publish_mode`、`system.video.auto_publish_enabled`、`system.video.submit` 和 `system.cache.clear` 均为 T2。工作台视频设置和脚本更新共用视频领域模型的取值范围。分辨率支持 1920×1080、1280×720 和 1080×1920，修改宽高会同步重算画幅。场景与素材来源在工作台合并现有脚本后交由当前插件和来源校验器核对。

## 三、T0 / T1 / T2 风险分级

所有控制项必须在所属域 `control_specs.py` 显式声明 `risk_tier`（必要时可由 `resolve_risk_tier(target, value, params)` 按值动态升级，例如开启任意 `*.enabled` / `automation.enabled`）：

| 等级 | 语义边界 | 执行方式 | 前端卡片与操作 |
| --- | --- | --- | --- |
| **T0（安全可逆 / 只读查询）** | 场景布局、OC 变体、场景模式（`scene_mode`）、后置语义观察器开关（`observer.enabled`）、音色、桌面宠物、展示开关、点歌音量/限流、小游戏微调、场次预设、配额（非自动发布）、图库收割配置与同步、私有记忆（`memory.owner.*`）、停止运营/取消排班、`system.health` 只读摘要。 | 预览校验后立即落库并记录 `control_audit`；只读查询 `system.health`（含 `mode="read"`）输出结构化中文健康摘要（非原始字典）并附非撤销 `control_receipt` 卡；无外部副作用的字段变更可经 Undo 还原。 | `control_receipt`：展示作用域徽标（`仅本次有效` / `永久设置`）、可读中文 Diff（无原始 JSON 裸露）、被拦截的 T2 跳转链接，以及带漂移校验（HTTP 409）的「撤销本次改动」按钮。 |
| **T1（高影响 / 启停 / 排班 / 公开记忆）** | 启动或优雅收尾直播会话（`live.session.start` / `live.session.wind_down`）、开启自主运营（`operations.automation.start`）、创建定时排班（`live.schedule.create` / `operations.schedules.create`）、写入或更新**公开记忆**（`persona.memory.public.save` / `memory.public.update`）。 | 生成 `ControlPlanPreview` 并绑定 `optimistic_scope_hash`，暂停等待号主确认；`memory.public.*` 在预览阶段通过 `preview_value()` 写入脱敏后的精确公开文本到 `diff.after`，确认后按同一脱敏文本写入 `UnifiedMemoryStore(scope="public")`；取消通过 `control-cancel` 幂等作废待确认预览且零副作用。 | `control_confirmation`：支持双作用域切换（`仅本次有效` / `永久设置`，当全部执行项均同时允许时）、逐项勾选框、可读中文 Before → After 差异列表（区分总开关关闭基线）、「确认执行所选项」「刷新状态」与「取消」按钮；取消后转入`已取消`终态。 |
| **T2（高危 / 凭据 / 自动发布 / 清库）** | 所有 `*_auto_publish` / `auto_send` 自动外发开关、Gateway/API 凭据（`system.provider_credentials`）、网关地址（`system.gateway_endpoint`）、B 站登录（`system.bilibili_login`）、号主绑定（`system.owner_binding`）、清库（`system.database_cleanup`）、长期记忆/历史引用总开关（`system.memory_master_switch` / `system.history_master_switch`）。 | **严禁经聊天自动或半自动执行**；混合批次中将 T2 操作拆入 `blocked_t2_ops` 并附上 `settings_href`，其余 T0/T1 正常编排预览/执行；纯 T2 请求直接拦截。 | 在 `control_receipt` / `control_confirmation` 中提示未执行项与跳转入口，或渲染独立 `control_t2_blocked` 卡片，直达 `#settings` / `#automation` / `#accounts`。 |

### 号主授权的资源设计与编辑

资源插件与通用设置共用风险分级、预览、乐观锁、审计和 `control_updated` 通知。可编辑资源必须声明 `ResourcePlugin` 和所属域的 `ControlFieldSpec`。首个实现是 `persona/characters/` 的 `character_card`，控制目标 `persona.card.edit` 是 T1 操作。确认时只把服务器保存的提案编号交给专属 provider。通用设置编译器无法直接构造这个操作。角色可以自主选择设计内容，权限、确认与应用结果由服务端判断。

1. **入口和范围。** `app/plugin_wiring.py` 装配领域插件和号主命令技能。工坊普通 Chat 只处理经过服务端核验、能够定位目标的当前指令。转述、混合上下文、语音、临时会话和社交通道不能用这项技能提交修改。工作台使用管理接口。角色卡限当前激活的卡片，创作字段来自插件目录。指定字段时模型只看到所选字段、现值和目标。指定原文及撤销不调用模型。全卡自主设计也只能在获准的创作字段内选择。
2. **提案和校验。** `agent/control/resources.py` 调用领域校验和预览。纯建议 `suggestion` 不入提案表，没有可执行授权。可确认方案 `pending` 绑定号主、账号、角色、授权代次、插件版本、运行时作用域、修订和变更内容。模型不能自行确认。相同请求号和参数复用提案，换参数拒绝。预览有效期 30 分钟，与临时内容的生效时间独立。
3. **确认和回执。** 模型返回后和提交前复核授权，写入锁内重核修订、字段差异与影响。插件停用再启用、切号再切回也会使旧授权失效。最终状态为 `applied`、`cancelled`、`conflict` 或 `expired`。同次确认只记一条领域修订。提交中断后先按提案 ID 核对已落库的领域回执。动作审计按控制批次查询，具体撤销以领域当前修订及可逆性为准。详见[角色修订契约](runtime-and-characters.md#角色内容修订与临时覆盖)。
4. **反馈和可见性。** 提案和追加反馈归号主私有。观察插件 `resource_changes` 仅向当前号主的 World State 提供同账号、同角色已应用的目标、设计理由、实际变动、当前状态和明确反馈。没有反馈就标明尚无反馈。关闭记忆引用、关闭观察或进入临时会话不自动注入。旧反馈保留在记录里，面板和投影取最近一次。对外社交可以使用生效的人设，无法通过该投影读取私有目标或反馈。

#### 管理接口

路径相对 `/api/v1/control/resources`，数据结构以 `core/resource_plugins.py` 和生成的 OpenAPI 为准。所有请求使用现有管理认证，响应禁止缓存。

| 请求 | 语义 |
| --- | --- |
| GET 根路径 | 已启用的能力、当前资源和插件声明的可编辑字段 |
| GET `/{plugin_id}/{resource_id}` | 有效快照、修订历史和本作用域最近 50 份提案 |
| POST `/{plugin_id}/{resource_id}/design` | 传 `request_id`、`expected_revision`、`goal`。可指定 `fields`、`duration_minutes`、`proposal_only` 或与字段一一对应的 `exact` |
| POST `/{plugin_id}/{resource_id}/undo` | 传请求编号、当前修订及预期修订，返回撤销提案 |
| GET `/proposals/{proposal_id}/detail` | 核对最新状态、冲突、过期与已提交修订 |
| POST `/proposals/{proposal_id}/confirm` 或 `/cancel` | 对已有提案执行确认或取消。以返回的状态判断是否生效，不能仅看 HTTP 成功 |
| POST `/proposals/{proposal_id}/feedback` | 用 `text` 为已应用的方案追加号主实际反馈 |

## 四、Base + Override 生命周期

为严格区分「今晚这场临时改一下」与「以后默认都这样」，控制面将持久配置（**Base**）与临时覆盖（**Override**）隔离：

1. **三类作用域（`ControlScope`）：**
   - `persistent`：直接写入领域持久配置（Base）。
   - `session`：写入各域 SQLite 覆盖表（`live_session_overrides`、`operation_session_overrides`、`persona_session_overrides`），进程重启后仍可从 SQLite 恢复；`live` 尚未开播时暂存（staged），开播时激活。
   - `schedule`：随 `live_schedules.session_override` / `operation_schedules.session_override` 保存（校验时拒绝未知键与 T2 键）；在排班窗口进入激活期时自动写入 Override 层。创建预览和所选执行子集须通过同一领域排班模型及时间窗解析，临时覆盖仅保存在当前请求上下文。已有排班须使用域内排班编辑入口，以合并后的原时间规则和覆盖配置进行校验，避免普通字段批次把目标排班的改动错误撤销到当前场次。
2. **生效读取与工作台编辑规则：**
   - 状态接口（如 `/api/v1/live/*`、`/api/v1/operations/automation`、`/api/v1/persona/scene-mode`）统一返回 `merge_effective_dict(base, overrides)` 后的生效状态，并附带 `active_overrides`。
   - 当对应域 `active_overrides.active` 为真时，工作台页面发起的常规变更默认写入当前激活的 Override 层（不污染持久 Base），除非调用方显式指定 `scope="persistent"`。
   - 工作台顶部挂载 `SessionOverrideBanner` 显示「当前处于临时覆盖模式 · 已覆盖 N 项 · [恢复默认]」，点击可调用 `DELETE /api/v1/control/overrides/{domain}` 立即恢复默认配置并广播 `control_updated`。
3. **自动清理：**
   - 直播结束（`live.control("stop")`、优雅下播 `winding_down` 完成或聊天 `stop("live")`）及清理 `live` 覆盖（`DELETE /api/v1/control/overrides/live`）时，同步清空 `live_session_overrides` 与 `persona_session_overrides`（若激活），执行 `schedules.on_wind_down_completed()`，刷新 Overlay 场景、同步 `online_songs` / `rundown` 并广播 SSE `control_updated`。
   - 运营排班窗口结束、取消或手动停止时，同步清理对应 `operation_session_overrides`。重启时会重新核对会话与排班的覆盖值，忽略历史记录中不应存在的自动发布权限，同时保留合法的限额。
   - 录播开关、完整录播保留天数与创作空间额度在 `live/replay/control_specs.py` 绑定 ReplayPolicy，只支持持久设置。对话读取设置和容量摘要。清理和更改保护固定为 T2，只能通过号主工作台或相同管理员接口操作。旧素材版本不能沿用。
   - 共用日程与固定场次的字段来自 agent/agenda/control_specs.py。工作台和管理员接口以完整版本保存，对话只读共用日程设置。原运营计划支持对话确认后编辑，更新时先合并已存字段并重新检查跨夜、星期、时区及收尾权限。即使只改时间，继承自动发布或投稿的计划也须在工作台操作。
   - 新建运营排班按 `schedule_ref`、`value`、`params` 的顺序合并同名参数，再对最终值做预览和提交检查。收尾策略来自 `OperationCloseoutConfig`。动态自动发布（`dynamic_mode=automatic`）和视频自动投稿（`video_mode=automatic_publish`）使整次建班操作升为 T2，需在工作台设置。自动制作后送审（`automatic_review`）仍为 T1。建班被拦截或未被勾选时，关联的临时设置不会执行，也不会遗留到下一次建班。

## 五、Stage-1 / Stage-2 两阶段路由与多域编译

1. **Stage-1 窄路由集（工具数 ≤ 7）：**
   - `agent/chat/router/schemas.py` 暴露至多 7 个平坦工具：`chat`、`delegate_task`、`instant_read`、`direct_action`、`steer_task`、`prepare_publication`、`clarify`；并通过 `live_facade(runtime).available_chat_games()` 与 `available_plugin_actions()` 动态发现已注册的游戏／互动插件及可执行动作（配合开放字符串路由字段 `TurnRoute.game` / `TurnRoute.game_action` 与 `GameAction.game`），无需修改路由硬编码枚举。
   - 所有跨 4 域的配置查询与修改统一通过 `direct_action(action="configure_control", domains=[...], scope_hint=..., mode=...)` 进入控制面；`control_handlers` 动态识别已注册插件名称与 ID（含插件组合互斥、礼物语义目录与优雅下播）；已退役 `workshop_settings.py`、`daily_settings`、`pet_settings` 及 `requests_owner_control` 关键词/正则拦截表。
   - 询问可用能力时经 `instant_read(action="workbench_capabilities")` 调用 `workbench_tools.capabilities(runtime)`，直接从 `ControlRegistry` 全部已注册域及 `runtime.tasks.tools` 动态生成能力目录，零重复字段表。
2. **Stage-2 按域与多域复合编译（`agent/control/compiler.py`）：**
   - 仅提取目标 `domains` 的精简字段目录（`registry.domain_schema(domains)`）与当前生效快照（`registry.snapshot(runtime, domains, scope=...)`）。
   - 支持单条复合指令跨多域编译为单个 `ControlBatch`（例如同时修改 `live` 预设与变体、`persona.scene_mode`、`operations` 启停与配额，并把混入的 T2 项拆分进 `blocked_t2_ops`）。
   - 当 `scope_hint == "auto"` 时，根据时间线索推断 `session` / `schedule` / `persistent`；若推断为 `session` 但全部可执行操作仅允许 `persistent`（如公开/私有记忆、音色、图库收割配置），自动收口为 `persistent` 并重算 `optimistic_scope_hash`。

## 六、Undo 撤销与批内回滚

- **批内原子回滚：** `ControlPlaneEngine.commit_batch()` 按序执行已选 `executable_ops`，任一步骤抛出异常即逆序对已执行的可逆 `field` 写回 `before` 快照，并在 `control_audit` 标记 `status="rolled_back"`。
- **漂移安全撤销：** `POST /api/v1/control/audit/{batch_id}/undo` 仅还原 `reversible=True` 的记录，逐项校验 `current_value == recorded_after`（发生漂移返回 HTTP 409 `CONTROL_UNDO_CONFLICT`）；开播、启停动作、建排班与记忆操作均标 `reversible=False`，拒绝经 Undo 逆转。

## 七、新增或修改配置项检查清单（防漂移守卫）

每次新增或修改业务开关、配额、预设、场次或排班配置时，必须按以下清单同步完成：

1. **模型与绑定：** 在对应 Pydantic 模型定义字段约束（优先 `StrictModel` / `ConfigDict(extra="forbid")`）。
2. **领域声明：** 在所属域的 `control_specs.py` 新增 `ControlFieldSpec`（明确 `risk_tier`、`allowed_scopes`、`model_binding="ClassName.field_name"` 与 `settings_href`）；若字段确属内部运行态/门控元数据而不可控，必须在 `*_INTERNAL_ONLY_FIELDS` 写明非空理由。
3. **强制 T2 守卫。** 自动发布、自动发送、凭据、账号登录、绑定或清库的字段须声明 `risk_tier="T2"` 并在架构测试中登记。风险随参数变化的收尾模式须逐值声明，测试核对全部枚举值。
4. **生命周期接入：** 若字段允许 `session` 或 `schedule` 作用域，需接入对应域的 `overrides` 叠加读取、`stop`/窗口结束清理及排班校验逻辑。
5. **反射测试验证：** 运行 `uv run --locked pytest tests/architecture/test_control_plane_coverage.py tests/architecture/test_layer_boundaries.py`，确认 4 域全字段覆盖率为 100%（含 `LivePluginSessionConfig` 与 `GiftCatalogConfig` 等注册模型）且无越层导入。

## 八、家园、发布节奏和淘汰稿

家园持久布置沿用 [T1 资源预览和版本校验](interactive-home.md)，普通建议与赠礼不授予固定位置或公开许可。动态节奏预览使用现有策略字段，选择允许近时连发仅预填最小间隔，保存前不生效。自动发布权限独立。自动到期清理淘汰自主稿默认关闭，启用与期限变更走 T2，保留保护范围、预览和确认，见[历史存储](history-storage.md)。
