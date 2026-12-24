# 仓库分层架构与工程契约

本文档维护 Tuber Studio 全仓库（后端 `src/tuber_studio/`、前端 `frontend/`、测试 `tests/`、评测 `evaluations/`）的分层边界、API/OpenAPI 契约与自动化架构守卫规范。核心架构选择的背景与权衡见[分层架构决策记录](../../design/2026-11-22-layered-architecture-design.md)。

## 验收现状

后端五层单向 DAG、`/api/v1/*` 契约与 `{code, message, details}` 错误信封、独立 React 19 `frontend/` 构建及 CI/AST 架构守卫已落地。早期全量验收对应当时版本，最近改动的验证范围见[当前交接](../../handoff.md)。历史记录见[分层与双管线验收记录](../../../evaluations/results/20261122-layered-refactor-dual-pipeline-acceptance.md)。

## 一、后端五层单向 DAG

```mermaid
flowchart TD
    L4["L4 app/\n装配 · 中间件 · 错误信封 · /api/v1 路由 · WebMount"]
    L3_A["L3 agent/\n对话双脑 · 常驻任务 · 控制引擎 · 语音通话 · 记忆整理"]
    L3_O["L3 operations/\nkernel 共享内核 · channels · discovery · inbox · facade"]
    L3_L["L3 live/\nsession · scene · music · games · facade"]
    L2["L2 persona/\ncharacters · memory · context · assets · control_specs"]
    L1["L1 infra/\ninference · platforms/bilibili · web_client · media"]
    L0["L0 core/\nmodels · config · store · auth · control_plane · sse"]

    L4 --> L3_A
    L4 --> L3_O
    L4 --> L3_L
    L4 --> L2
    L4 --> L1
    L4 --> L0

    L3_A -. "仅经 facade 窄协议" .-> L3_O
    L3_A -. "仅经 facade 窄协议" .-> L3_L
    L3_A --> L2
    L3_A --> L1
    L3_A --> L0

    L3_O --> L2
    L3_O --> L1
    L3_O --> L0

    L3_L --> L2
    L3_L --> L1
    L3_L --> L0

    L2 --> L1
    L2 --> L0
    L1 --> L0
```

| 源层 / 模块 | 允许直接导入 | 严禁导入 |
| --- | --- | --- |
| `L0 core/` | Python 标准库、纯第三方基础库（Pydantic、httpx 等） | `infra`、`persona`、`operations`、`live`、`agent`、`app` |
| `L1 infra/` | `core` | `persona`、`operations`、`live`、`agent`、`app` |
| `L2 persona/` | `core`、`infra` | `operations`、`live`、`agent`、`app` |
| `L3 operations/` | `core`、`infra`、`persona`、`operations` 内部允许路径 | `live`、`agent`、`app` |
| `L3 live/` | `core`、`infra`、`persona`、`live` 内部允许路径 | `operations`、`agent`、`app` |
| `L3 agent/` | `core`、`infra`、`persona`、`operations.facade`、`live.facade` | `operations` 非门面子包、`live` 非门面子包、`app` |
| `L4 app/` | `L0`–`L3` 公开入口与路由注册 | 被任何下层 `L0`–`L3` 模块反向导入 |
| `operations/discovery/` | `operations/kernel`、`operations/channels`、`core`、`infra`、`persona` | `operations/inbox` |
| `operations/inbox/` | `operations/kernel`、`operations/channels`、`core`、`infra`、`persona` | `operations/discovery` |
| `src/tuber_studio/` 根目录 | 仅允许 `__init__.py`、`__main__.py`（及 gitignored `web_dist/`） | 禁止新增或保留任何其他 `.py` 业务文件 |

**关键跨界约束：**

- **跨域协调：** `operations` 与 `live` 严禁直接互导；需状态互知时，由 `L0 core` 定义轻量协议／接口，或由 `L4 app/lifespan.py` 在装配期注入只读探针与回调。`agent` 访问 `operations` 或 `live` 仅限经 `operations/facade.py` 与 `live/facade.py` 暴露的窄门面。
- **凭据下沉：** B 站账号与凭据仅由 `infra/platforms/bilibili/account.py` 持有；业务层禁止直接访问凭据文件或绕过 `account.py`。
- **单文件上限：** `L3` 与 `L4` 下的每个 `.py` 文件必须严格保持在 **1,000 行以内**；全仓 `L0`–`L4`（含 `L2`）禁止新增超过 **1,000 行**的模块（历史超限模块见 `tests/architecture/test_plugin_boundaries.py` 有界豁免清单，触及即拆）。

### 跨渠道社交状态

[角色的互动判断](../operations/social-interactions.md)与逐人关系归 Persona，Operations 独占公开资源发送预约和回执。通过 Persona 的摘要接口在同一事务复核候选，禁止跨域查询内部表。Chat、语音、工作台是入口。号主身份、私有共享授权和任务工具在路由注册前装配。领域状态的保留期不依赖入口会话或插件启停。见[跨域依赖守卫](../../../tests/architecture/test_social_boundaries.py)、[无路由装配](../../../tests/app/test_headless_social.py)和[双入口回放](../../../tests/operations/test_public_expression.py)。

### 会话原件与工作窗口

所有入口按[上下文与压缩契约](context-and-compaction.md#来源与空闲整理)使用模型实报窗口。禁止按最近轮数、条数或固定字符数裁剪模型历史。展示分页、平台读取批次与推理上下文分别处理。每次请求计量完整输入与输出预留，压缩历史的真实增量不得超过剩余容量的 40%。候选和缓存复用都要重新校验，失败、撤权、过期或修订冲突不安装候选。

原件、承诺、任务和回执归各领域。L2 ContextManager 负责有界投影与修订提交，仍获准保留的原文可定位回读。摘要、索引和冷归档不得扩大受众或刷新原始年龄。L3 只将当前授权的来源交给整理器，L4 注入可选的持久会话适配器。心跳按已提交的变更水位处理，缺少 Chat 装配不影响其他领域。临时会话不创建持久投影。见[预算与冲突回放](../../../tests/persona/test_window_lifecycle.py)、[号主历史撤权回放](../../../tests/agent/test_owner_transcript_maintenance.py)和[社交来源回放](../../../tests/agent/test_social_windows.py)。

## 二、HTTP `/api/v1/*` 契约与 OpenAPI 同步

1. **命名空间：** 全部 JSON / SSE API 收敛在 `/api/v1/{system,persona,operations,account,live,agent,control}/*`，由 `src/tuber_studio/app/openapi.py` 的 `API_V1_DOMAINS` 约束；仅保留 `/`、`/live`、`/overlay`、`/overlay/draw-guess`、`/media/*`、`/assets/*`、`/healthz`、`/ws/admin` 与 `/ws/overlay` 非 API 入口。
2. **统一错误信封：** 非 `2xx` API 响应经 `app/errors.py` 收敛为 `{code, message, details}`（`ErrorEnvelope`）。
3. **契约同步：** 修改任何 Pydantic 请求/响应模型或 FastAPI 路由后，须同步更新 OpenAPI 导出并运行 `uv run --locked python tools/ci/export_openapi.py --check` 与 `pnpm --dir frontend run check:openapi`，生成产物位于 `frontend/src/shared/api/schema.d.ts`。
4. **应用兼容入口：** `tuber_studio.app:create_app` 作为稳定入口保留，供 `python -m tuber_studio` 与 `uvicorn` 调用；所有 WebUI 与 API 经 `WebMount` 支持子路径（如 `/dafeiyu`）与 `<base href>` 挂载。

## 三、前端分层（`frontend/`）

- 顶层 `frontend/` 使用 `pnpm + Vite + React 19 + TypeScript + CSS Modules + TanStack Query + Vitest/RTL`，构建产物输出至 gitignored 的 `src/tuber_studio/web_dist/`（容器构建由 [Dockerfile](../../../deploy/omni/Dockerfile) 的 `web-build` 阶段完成）。
- 由 `frontend/eslint.config.js` 强约束边界：
  - `src/shared` 严禁导入 `src/shell`、`src/features` 或 `entries`；
  - 严禁跨 `src/features/<domain>` 互导内部文件；
  - 严禁绕过 `shared/api/client.ts` 与 OpenAPI 类型契约进行裸 `fetch` 调用。

## 四、测试与评测组织

- **`tests/` 分层镜像：** 按 `conftest.py`、`architecture/`、`support/`、`core/`、`infra/`、`persona/`、`operations/`、`live/`、`agent/`、`app/`、`e2e/`、`fixtures/` 组织；共享测试桩统一放在 `tests/support/`，严禁 `test_*.py` 之间交叉导入。
- **`evaluations/` 约定：** 评测脚本按域放在 `evaluations/{agent,operations,live,infra,memory}/`；**`evaluations/results/` 与 `evaluations/cases/` 路径永久保持稳定**，以保证既有验收报告与文档索引链接长期有效。

## 五、自动化架构守卫

| 检查项 | 门禁命令 / 位置 | 校验内容 |
| --- | --- | --- |
| Python AST 与文件行数守卫 | `tests/architecture/test_layer_boundaries.py` | 根目录洁净度、DAG 分层、域/双管线隔离、凭据边界、无环依赖、测试零互导、`L3/L4 < 1000` 行 |
| Everything Plugin 边界与全仓行数守卫 | `tests/architecture/test_plugin_boundaries.py` | 核心编排器禁止直导具体插件实现、`L0`–`L4` 禁止新增 `> 1000` 行文件、Remotion 模板/Manifest/TS 注册表一致性 |
| 插件运行时契约 | `tests/app/test_plugin_routes.py`、`tests/core/test_domain_plugin_contracts.py` | 装配后的渠道协议、替换及启停、视觉消费者选择、异常降级和控制面读回；其他域扩展沿用各自真实消费者及现有回执测试。 |
| 控制面覆盖守卫 | `tests/architecture/test_control_plane_coverage.py` | 四域核心 Pydantic 配置 100% 注册至 `control_specs.py` 或声明豁免、`*_auto_publish`/`auto_send` 固定 `T2` |
| OpenAPI 契约漂移 | `tools/ci/export_openapi.py --check` / `pnpm --dir frontend run check:openapi` | `/api/v1/*` 域名白名单、`ErrorEnvelope`、前端 `schema.d.ts` 一致性 |
| 代码与脱敏规范 | `tools/ci/check_style.py` / `tools/check_release_privacy.py` | Ruff lint/format 与零私网 IP/主机名/个人路径/UID 泄漏 |

## 六、Everything Plugin 协议注册与面向协议去耦合

全仓可扩展能力统一收敛于 L0 `src/tuber_studio/core/plugins.py`（`PluginMeta`、`PluginRegistry`、`PluginHub`），[PluginDomain](../../../src/tuber_studio/core/plugins.py) 定义可注册的域，[运行时装配](../../../src/tuber_studio/app/plugin_wiring.py)决定当前实例启用的实现。下表用于定位扩展点。

| 扩展域 | 核心协议 / 承载抽象 | 典型实现边界 |
| --- | --- | --- |
| `history_storage` | `HistoryStoragePlugin`（`core/history_storage.py`） | 各域负责[历史载荷的归档与还原](history-storage.md)，恢复时核对原件与授权。 |
| `backup_store` | `BackupStore`（`core/backup_rotation.py`） | 仅管理[托管快照](backup-rotation.md)，与业务历史归档分开。 |
| `resource` | `ResourcePlugin`（`core/resource_plugins.py`） | 领域插件拥有字段、预览、修订、撤销与到期恢复。[控制面](control-plane.md#号主授权的资源设计与编辑) 绑定号主授权和提案，Chat、工作台和 HTTP 共用服务。 |
| `video_topic` | `VideoTopicPlugin` | 以创作者身份与时点读取获准选题。 |
| `article_publisher` | `ArticlePublisher`（`core/articles.py`） | 按账号核实投稿资格、图片与正文提交、专栏回执和评论资源。 |
| `video_feedback` | `VideoFeedbackPlugin` | 验证原投稿与作者，读取公开指标和同稿观众反馈。 |
| `video_experiment` | `VideoExperimentPlugin` | 声明可比较的因素，生成单项变化，应用获选参数。选题、反馈和实验协议见 `core/video_creation.py`。 |
| `replay_media` | `ReplayMediaPlugin` | 录播媒体实测、压缩及截取。与高光候选协议一起定义在 core/replay.py。 |
| `highlight_selector` | `HighlightSelector` | 根据公开时轴提议选段。live/replay 校验实际覆盖区间、维护来源与保存结果。 |
| `activity` | `ActivityPlugin`（核心协议在 core/activity.py） | 探索、互动、直播、制片和高光切片分别报告可用性、资源、最短时间和恢复点。由 app/plugin_wiring.py 注册，调度器按能力调度。 |
| `channel` | `ChannelPlugin`、`VisualChannelProfile`、`ChannelCapabilities`、可选 `SocialChannel` | B 站、QQ 开放平台、QQ OneBot、Telegram、独立微信号及微信 iLink 在 `app/plugin_wiring.py` 注册。原生提及接收、真实提及发送、关联回复分别声明，具体账号和位置仍按授权和实际连接能力裁剪。社交协议在 `core/social.py`，插件执行收发与回查，`agent/social/` 统一管理授权、会话和回执。 |
| `observation` | `ObservationSourcePlugin`（`core/observations.py`） | `agent/observations/*` 常驻与异步观察源 |
| `meme_source` | Pull / Push 素材源协议 | `persona/assets/harvester/sources/*` 与外部推入来源 |
| `image_backend` | `ImageBackendPlugin` | `infra/media/image_backends/*`（如 `omni_gateway`） |
| `video_template` / `video_media_slot` / `video_audio_pack` | 视频模板、媒体槽位与音轨包协议 | `agent/skills/video_plugins/showcase/*` 与 `remotion-studio/src/templates/` |
| `skill` | Agent 技能插件协议 | Agent 工具与技能包注册 |
| `live` | `LivePlugin`（`core/live_plugins.py`） | `live/plugins/*` 直播游戏、互动节目与共存能力 |

平台可通过 `PublicShareChannel.public_share_target` 和 `public_share_target` 能力标签提供公开分享对象。渠道必须声明操作、公开身份查询与回执核验。原生提及还需 `structured_mentions`。其他平台可声明独立分享动作，通过同一渠道预检、发送和核对协议处理。不得从私聊终端反推公开账号。各渠道的公开发现按渠道和资源标识隔离，保留原有 BV 冷却记录。参见[原生分享对照](../../../tests/infra/test_video_comment_channel.py)。

**领域优先、协议化模块：** 领域持有权威状态、规则、权限校验和执行回执；Chat、UI、定时任务和渠道通过同一领域服务执行、从同一状态源读回。可独立替换、停用或扩展的能力使用对应协议和注册表，私有类型、计算算法和领域内普通调用保持简单模块。对注册表的变更以真实消费者重新选择实现及领域状态为准，描述可用能力的元数据不等于已启用或已授权。

**去耦合与隔离铁律：**

- **编排器零直连：** `heartbeat`、`chat`、`dynamics`、`operation_images`、`VisualDirector`、`harvester/kernel`、`remotion_planner`/`remotion_video`、`live/session` 等核心编排器仅依赖协议、Registry 或 Hub，禁止按平台/渠道/角色/基座模型/LoRA/模板/源 ID 硬编码分支或导入具体插件实现子模块。
- **装配集中在顶层：** 具体插件实现仅在 `app/plugin_wiring.py` 或各域 `register_builtin_*` 装配入口注册进 `PluginHub`。
- **单插件故障隔离与外部服务无关性：** 插件调用须经 `run_isolated` 或 `arun_isolated` 隔离执行并维护 `degraded` 健康状态，单插件异常不得影响主链路；`omni-avatar-api` 服务侧保持 100% 角色无关、渠道无关与基座模型无关。

## 七、运营事件与角色生活

- Operations 持有来信覆盖、发送进度、草稿处置、公开表达和发布额度。原任务按队列时间恢复。Agent 通过提交后事件收取[故障信](agent-runtime.md#私有故障信)。启动恢复只补未完成的投递与阅读判断。
- Persona 持有角色的兴趣引用、私人回顾、生活事件和[家园](interactive-home.md)。应用层装配排班结束通知、当期公开事实读取、角色决策和房间资源插件。Chat、工作台、调度器和公开画面消费各自获准的投影，任何一个入口的会话生命周期都不能销毁领域状态。
- 公开素材与图像按用途复核，剧情、礼物附文和私人回顾没有自动公开权。房间采用独立的 Three.js 视图，无需加载 Pets。回归入口见[隔离验收](../../../evaluations/results/20261220-autonomous-life.md)。
