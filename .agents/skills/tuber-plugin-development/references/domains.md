# 领域、协议与装配入口

下表后端模块路径相对仓库的 `src/tuber_studio/`，前端及文档路径相对仓库根。打开对应协议文件和当前实现，按实际接口扩展。`core/plugins.py` 中的 `PluginDomain` 是可注册领域的完整定义，`app/plugin_wiring.py` 是运行时装配的来源。

| 领域 | L0 入口 | 实现、装配和调用位置 |
| --- | --- | --- |
| `backup_store` | `core/backup_rotation.py` 的 `BackupStore` | `app/plugin_wiring.py` 装配。存储端只管理指定目录的锁、校验与文件操作。预览和自动任务共用[轮转计划](../../../../docs/specs/foundation/backup-rotation.md)，验证保护、撤权、中断和保留点复验。 |
| `history_storage` | `core/history_storage.py` 的 `HistoryStoragePlugin` | 所属域维护冷热投影、事务处理、还原和清理范围。`app/plugin_wiring.py` 统一装配。对照[历史存储](../../../../docs/specs/foundation/history-storage.md)验证禁用可读、跨入口一致、清理授权和回退。 |
| `resource` | `core/resource_plugins.py` 的 `ResourcePlugin` | 领域 `control_specs.py` 与修订存储，`app/plugin_wiring.py` 装配。Chat、工作台和管理 API 复用 `agent/control/resources.py`。按[资源契约](../../../../docs/specs/foundation/control-plane.md#号主授权的资源设计与编辑)核对字段投影、授权代次、回执与到期回收。 |
| `channel` | `core/channel_plugins.py` 的 `ChannelPlugin`、`VisualChannelProfile`、`ScopedVisualChannel`、`ChannelReader`、`ChannelWriter`、`ChannelResult`、`ChannelPluginRegistry` | `infra/platforms/bilibili/channel_plugin.py`、`infra/platforms/qq/`、`infra/platforms/weixin/` 的 `register_builtin_*`。对话收发的 `SocialChannel`、`SocialAdapter`、`SocialProfile`、`Inbound`、`Outbound`、`Delivery` 位于 `core/social.py`。公共社交及账户服务位于 `agent/social/`，运营持有各自发布状态和审批。 |
| `observation` | `core/observations.py` 的 `ObservationSourcePlugin.collect(ctx)`、`ObservationItem`、`ObservationContext`，可选 `CalendarSource`、`OwnerExperienceSource`、`CapabilityObserver` | `agent/observations/registry.py`（`ObservationPluginRegistry`、`register_builtin_observation_plugins`）；记录归 `persona/memory/observations.py`，定时与主动表达通过 Agent。 |
| `meme_source` | `core/meme_plugins.py` 的 `MemeSourcePlugin`、`MemeCandidate`、`MemePullResult`，Pull `pull(source_cfg, cursor=...)` 与 Push `normalize_push(payload)` | `persona/assets/harvester/sources/` 的 `register_builtin_meme_source_plugins`；`kernel.py`、`vlm_screener.py` 收录和审核，`memes.py` 持有正式图库及使用回执，`gallery_search.py` 负责共享检索。 |
| `image_backend` | `core/image_plugins.py` 的 `ImageBackendPlugin.capabilities()`、`submit_job(req)`、`poll_job(id)`、`fetch_result(id)`、`cancel_job(id)`、`ImageGenerationRequest`、`ImageJobReceipt` | `infra/media/image_backends/` 的 `register_builtin_image_backends`；调用经 operations 的图像任务和 `persona/assets/visual_director.py`，外部 Omni 网关按实际能力运行。 |
| `video_template` | `core/video_plugins.py` 的 `VideoTemplatePlugin.build_props(context, preset=...)`、`VideoTemplateManifest`、`AspectPreset` | `agent/skills/video_plugins/` 的 `register_all_video_plugins` 和 `VideoPluginHub`，Remotion composition 对接 `remotion-studio/`。 |
| `video_media_slot` | `VideoMediaSlotPlugin.resolve_media(request)`；需原片审查时用 `OriginalMediaSlotPlugin.describe_clip(...)` | 同上。素材原始信息、来源、剪辑边界和实际媒体验证贯穿规划与渲染。 |
| `video_audio_pack` | `VideoAudioPackPlugin.list_tracks()`、`resolve_track(track_id)` | 同上。音轨与场景参数和授权由插件声明。 |
| `video_topic`、`video_feedback`、`video_experiment` | `core/video_creation.py` 的 `VideoTopicPlugin`、`VideoFeedbackPlugin`、`VideoExperimentPlugin` | `agent/skills/creation/sources.py`、`infra/platforms/bilibili/video_feedback.py`、`agent/skills/creation/factors.py`，在 `app/plugin_wiring.py` 注册。 |
| `skill` | `core/skill_plugins.py` 的 `SkillPlugin`（`tool_names` / `register_tools`）、`OwnerCommandPlugin`（`match_owner_command` / `handle_owner_command` / `current_receipt`）及服务器签发的 `OwnerTurn` | `agent/skills/comment_command.py`、`agent/control/owner_command.py` 在 `app/plugin_wiring.py` 注册；Agent 任务工具与号主指令入口各按授权契约执行。 |
| `activity` | `core/activity.py` 的 `ActivityPlugin.inspect/advance/pause/close`、`ActivityContext`、`ActivityOffer`、`ActivityYield` | `operations/agenda.py`、`live/session/agenda.py`、`agent/skills/video_activity.py`、`live/replay/activity.py`，由 `app/plugin_wiring.py` 注册。调度归共享 Agenda，插件提供资源需求、阶段和断点。 |
| `replay_media`、`highlight_selector` | `core/replay.py` 的 `ReplayMediaPlugin`、`HighlightSelector`、`ClipSpan` | `live/replay/extensions.py` 与 `live/replay/highlights.py`，在 `app/plugin_wiring.py` 注册；服务保存原始时码与实测媒体。 |
| `live` | `core/live_plugins.py` 的 `LivePlugin`、`PluginManifest`、`PluginActionSpec`、`LiveSessionHost` | `live/plugins/registry.py` 的 `LivePluginRegistry` 及 `LivePluginRegistryAdapter`，后者由运行时 Hub 装配；会话、互斥槽位、礼物效果、事件和轮播由直播领域管理。待播内容依赖可撤回来源时，使用同协议文件的 LiveSourceProof 和可选 LiveSourceValidator，经直播注册表隔离校验。 |

以下是各领域容易漏掉的边界。

### 渠道

`ChannelPlugin` 只要求 `meta`、`visual_profile()`、`health()`。读、写可选协议和 `SocialChannel` 扩展按明确 capability 挂载。实现新的消息渠道时复用账号、逐人关系、共享社交决策、发件箱和回执的流程。`VisualChannelProfile` 与 `ScopedVisualChannel` 区分发送位置、账号实时报出的静图/GIF/原生表情/点赞、单发、图文和大小限制。通用服务根据 `allows_image` 和实际账号授权判断。传输只执行指定的获准动作，返回 verified/accepted/uncertain/rejected，按业务契约区分平台确认和接收端播放。

接入[语音消息](../../../../docs/specs/operations/social-transports.md#语音消息)按位置分别声明接收、发送及编码。插件核验事件、来源与传输结果，共用社交服务持有授权、转写、配音、去重和回执。用 `tests/agent/test_social_voice.py` 检查撤权、凭据隔离和未知提交，用各适配器回放核对原生消息类型。

新增 `meme_source` 时按[图库授权契约](../../../../docs/specs/operations/memes.md#采集授权与整理)提供来源证据和用途上限，禁止用插件 ID 或标签可信度授予外发权。登记、重试和提交都要复核授权。以 `tests/architecture/test_meme_acquisition.py`、`tests/app/test_meme_curation.py` 和 `tests/browser/gallery_curation_acceptance.py` 验证无 Chat 的领域边界、撤权、同图跨会话隔离和回执幂等。

`ChannelWriter.preflight/submit/reconcile` 由 `ChannelPluginRegistry` 隔离调用；社交传输 `send(session, message, before_send)` 遵循 `BeforeSend(upload=...)`，媒体准备与最终发送分别复核。凭据留在 `infra/platforms`，导入公开来源不扩大账号权限。公共回应的模型只读公开行动。身份以实际 UID、目标来源和授权为准。参见 `docs/specs/operations/social-transports.md`、`private-messages.md`、`comment-operations.md`、`dynamic-operations.md`。

### 媒体与素材

共用图库 asset_id、来源/许可、原始字节、内容完整性与使用范围。Push/Pull 只归一化真实候选，交给 `MemeHarvester.ingest_candidate()` 等现有入口审核。记录作者、原始出处和修订，动态图采样覆盖动作全过程，保留人工修订和相似冷却。生图后端提交、轮询、取回、取消及健康报告走统一 receipt/asset 工作流；生成品来源、角色参考和临时资源的验证仍由上层持有。模板在主 manifest 中声明 composition ID、预设、props schema 和槽位；核心 Remotion 规划依据 manifest 选择并查询媒体与音轨插件。参见 `docs/specs/operations/memes.md`、`generated-images.md`、`video-production.md`。

### 观察、记忆与能力需求

`ObservationItem` 绑定 source_plugin_id、id/dedup_key、account_id、character_id、occurred_at/observed_at、scope 和 surface_policy。事实与虚构按 `kind/fictional` 校验，私有状态不扩大公开作用域；`ObservationPluginRegistry.collect_all` 按项校验结果，再由 ledger 去重并记录。新主动活动由 `ActivityOffer` 声明阶段、资源、断点与可暂停性，恢复先读已保存进度，不另起后台调度器。参见 `docs/specs/foundation/memory.md`、`agent-runtime.md`、`control-plane.md`。

### Agent 与直播

模型工具的参数结构跟随所属域规范与风险面。`OwnerTurn` 是服务端核验的上下文，不进入模型或客户端自报的参数。号主委派与自主技能各自核验授权和回执。直播能力用 manifest 声明独占槽、冲突、动作、默认效果、设置 schema，按 `LiveSessionHost` 窄接口访问播放器与配置；激活、停用、事件和动作要保存、清理对应会话状态。已有直播 registry 通过 adapter 接入 Hub，历史部分路径有专门的异常处理；扩展时核验每个新增调用的单插件故障隔离及可观测健康降级。参见 `docs/specs/live/live-and-media.md`、`game-livestream.md`。
