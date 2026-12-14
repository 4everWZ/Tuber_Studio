# 直播、演出与音乐契约

本规范维护直播事件、调度、工作台与演出场景、点歌及音画同步。资源与持续运行条件由[资源规范](../foundation/models-and-audio.md)维护，未闭环验收见[当前计划](../../plans/current.md#待闭环工作与验收项)。模板关闭直播，设备由 Operator 显式启用 Mock／live，导航保持当前模式。真实 B 站／抖音直播接入及 OBS 本体按独立条件验收。以下标签保留原优先级。

直播作为[常驻 Agent](../foundation/agent-runtime.md#入口与能力)的公开场景提供事件和实际播放回执，使用当前节目上下文及可授权记忆。复杂取材交给后台任务，台词调度、到期取消、人工控制与播放确认由直播服务执行。

直播 Avatar 已暂停（TBD／暂不可用）。电话使用双工语音。直播台和 OBS 播放页按 Pets 开关显示一只宠物或隐藏角色，继续使用原有节目时钟、字幕、音轨和播放回执。[电话与直播演出](../../guides/private-avatar-call.md)

## 接入与调度

| ID | 原优先级 | 要求 |
| --- | --- | --- |
| LIVE-01 | P0 | MUST Mock可注入弹幕、礼物、点歌、断线等，不需真实开播。 |
| LIVE-02 | P1 | MUST B站Adapter优先使用授权开放平台，认证、心跳、连接／重连封装在内；权限不足明确不可用。抖音另按实际权限适配。 |
| LIVE-03 | P0 | MUST 统一平台、房间、事件ID、用户ID、类型、时间、内容、礼物／金额元数据。 |
| LIVE-04 | P0 | MUST 去重、限流、垃圾过滤、TTL，重复不重复播报。 |
| LIVE-05 | P1 | MUST 有界优先级队列按价值、等待、同用户冷却、预计播报时长安排，不FIFO读完。 |
| LIVE-06 | P1 | MUST 礼物优先但保留普通互动份额，比例及连续抢占数可配置。 |
| LIVE-07 | P1 | MUST 相似话题去重／合并，超限合并或丢弃低价值旧事件，不阻塞到OOM。 |
| LIVE-08 | P0 | MUST 人工暂停／恢复、静音、跳过、清队列及紧急停音。 |
| LIVE-09 | P1 | SHOULD 冷场话题／预制台词／GIF，有最小冷却和最大发言频率，不无限推理。 |
| LIVE-10 | P1 | MUST 断线、超时、模型失败有限重试／降级，错误可见。 |
| LIVE-11 | P1 | MUST 实时展示当前事件、队列、最近播放、耗时及连接状态。 |
| LIVE-12 | P0 | MUST 活动参与明细在入队前分流，房间上下文记录活动及结果。普通弹幕按真实发言者保留。 |
| LIVE-13 | P1 | MUST 按场次共享有界滚动上下文及压缩，提供业务时区的时钟。角色可选一次两秒内的公开 HTTPS 读取或配置地点天气，最多一次最终生成。 |
| LIVE-14 | P1 | MUST 好感度范围为 [-100,+100]，新关系中立，普通观众使用有界场内状态。明确留档、经确认的深度互动或核验过的付费支持可以留存。打赏金额、好感和处罚分别处理。 |

UC-01：选角色连接 → 规范事件 → 去重／筛选／合并 → 调度 → 必要上下文 → 角色台词 → Omni 参考朗读 → 语音／表情／字幕 → 仅写回实际完成互动。

UC-02：礼物经统一礼物语义目录（`GiftSemanticsService`）按规则与插件默认效果解析，执行对应确定性副作用并携带结构化上下文交给当前角色自由按人设回应，不无限抢占普通弹幕。UC-05：冷场按可关闭的频率上限触发话题／口头禅／音乐衔接。UC-06：断线或Provider故障显示错误并有限恢复，不重谢旧礼物、不读过时消息。

冷场开关启用后，在直播队列为空、播放器在线且最近 90 秒没有互动时，可播放一条预制话题。自定义台词优先，留空就在短话题间轮换。两次尝试至少间隔 180 秒，每 10 分钟最多两次。冷场台词沿用正常合成和播完回执，开口前给新互动让位。

### 插件化直播、礼物语义与角色无关表达

1. **可插拔 `LivePlugin` 架构与两层互斥模型**：
   - L0 原语层 `src/tuber_studio/core/live_plugins.py` 定义 `PluginManifest`、`LivePluginSessionConfig`、`PluginActionSpec`、`GiftSemanticRule`、`GiftCatalogConfig`、`GiftResolution`、`MutexConflictItem`、`MutexValidationResult`、`PluginEventOutcome`、`LiveSessionHost` 与 `LivePlugin` 协议；L3 `src/tuber_studio/live/plugins/`（`LivePluginRegistry`、`GameAdapterPlugin` 及内建游戏／互动节目／共存能力插件）负责注册、校验、调度与生命周期管理。
   - **配置期互斥（Config-time）**：依据 `PluginManifest` 声明的 `conflicts_with`、配置互斥组 `config_mutex_groups`、前置依赖 `requires`，以及 `can_rotate=False` 的同槽位冲突，经 `LivePluginRegistry.validate_configuration()`（及 `POST /api/v1/live/plugins/validate`）校验并输出 `MutexValidationResult`。
   - **运行期槽位互斥（Runtime）**：依据 `exclusive_slots`（`stage_activity` \| `canvas_overlay` \| `audio_stage` \| `none`）保证同一互斥槽位最多激活一个插件（`active_slot_plugins`）；支持自由组合纯聊天（`ambient_chat` 等共存能力）、单游戏／单互动节目、多游戏轮换池（`rotation_enabled`、`rotation_pool`、`rotation_trigger` 支持 `manual`/`round_end`/`duration`/`vote`、`rotation_interval_minutes`）及非互斥共存能力（点歌派对、加班能量、冷场导演等）。
2. **统一礼物语义目录（`GiftSemanticsService`）**：
   - 维护于 SQLite `kv`（`live_gift_catalog`）与覆盖层，合并号主自定义 `GiftCatalogConfig.rules`（及兜底语义 `unmatched_default_meaning`）与已启用插件声明的 `default_gift_effects`。
   - 将礼物解析为语义解释（`meaning`）与确定性副作用（`effect_kind`：`sentiment` \| `overtime_extend` \| `overtime_energy` \| `plugin_action` \| `custom`），副作用执行受已启用插件与 `winding_down` 状态门控；解析结果 `gift_context` 与插件执行结果 `live_outcome` 作为结构化上下文交由 `runtime.generate_reply` 生成台词。
   - 停止对 `overtime_extended`、`game_switch`、`draw_guess_start`、`turtle_soup_start`、`roast_radio_debate` 等事件使用固定台词模板跳过 LLM；仅在 `needs_llm_reply=False` 或模型调用失败时回退中性 `fallback_text`。
3. **双脑全双工仲裁与事件驱动快慢脑（`live/session/cognitive_brain.py`、`duplex_arbiter.py`、`voice_bridge.py`）：**
   - **慢脑持久窗口（`LiveCognitiveBrain`）：** 在独立作用域 `live_brain:<game_or_session_scope>` 上通过 `ContextManager` 维护服务实报 `131072` 完整上下文与 90%→40% 两阶段压缩，周期性产出现场叙事简报 `CognitiveBrief`（经 `GET /api/v1/live/brain` 与 `#live` `LiveBrainPanel` 暴露状态、窗口占用率及号主语音连麦桥）。
   - **快脑无历史组装（`build_live_world_state_messages`，`app/live_frame.py`）：** `live:<session_id>` 不再向 `ContextManager` 写入线性历史，也不再保留 `recent_spoken`、否定式 `anti_template_hint` 或旧 `DailyRoutineService` 作息段；提示词按「稳定系统规则与当前角色表达 → 慢变记忆、`CognitiveBrief` 与 `AlwaysOnActivityService` 在途生活态 → `world_state` 快照 → 当前观众消息与（仅限抢占后单次注入的）`interrupted_spoken` → 尾部客观时间锚点（`temporal.py`：`build_volatile_tail`、`VOLATILE_RULE_ANCHOR`）」组装，保留前缀 KV 缓存命中；`last_owner_seen_at` 采用 600s 单调节流更新。
   - **四环路仲裁与实时抢占（`DuplexArbiter` & `/overlay` `preempt`）：** 仲裁器按 `P0_INTERRUPT`（号主语音连麦 `LiveOwnerVoiceBridge` / 紧急事件）→ `P1_INTERACTIVE`（观众互动）→ `P2_GAME_ACTION`（游戏决策路由至 `GameLivestreamService`）→ `P3_PROACTIVE`（受 `live.proactive_commentary_cooldown_seconds` 门控的主动插话）分环调度；打断信号支持向 `/overlay`（`OverlayPlayerApp`）发送 `preempt` 帧秒级中止当前音频并记录单次 `interrupted_spoken`；仅 `ended` 完成播报写入 `GroundedMemory("live:<session_id>")` 与 `EpisodicFtsIndex`（`live_spoken_episode`）。受 `live.duplex_barge_in_enabled`、`live.game_planner_enabled` 与 `live.proactive_commentary_cooldown_seconds`（T0）控制面调节。
   - **单轮原生工具与控制动作（`LiveLookup.generate`）：**
     - 零轮询 `status` 短工具新增 `"account"` 分片（`{"status": "all" | "time" | "plugins" | "schedule" | "music" | "gifts" | "account"}`），`<1ms` 零网络读取 `AccountStatsService.cached()` 账号粉丝／播放／未读快照。
     - 新增零网络本场记忆检索工具 `{"recall_session": "关键词"}`（`RECALL_SESSION_TOOL_SCHEMA` → `recall_session_history`），联合检索 `GroundedMemory("live:<session_id>")` 与本场已完成 `jobs`/`events` 原文。
     - 面向普通 `chat` 弹幕支持单轮静默跳过 `{"skip": true, "reason": "..."}`（`SKIP_DECISION_SCHEMA`），由 `_process` 直接将 `job` 与 `event` 标为 `skipped` 而不送语音合成；在直播态可附带 `LiveReply.plugin_intent`（`plugin_id`、`action`、`params`），经 `LivePluginRegistry` 校验该插件已启用且动作声明 `supports_live=True` 与 `requires_confirmation=False` 后执行，同一 `(plugin_id, action)` 享有 90 秒冷却（`PLUGIN_INTENT_COOLDOWN_SECONDS = 90.0`）并自动记录里程碑与刷新 Overlay 场景。
4. **角色无关（Character-agnostic）直播身份边界与号主优先调度：**
   - 直播引擎与交互插件禁止硬编码任何单一角色名称、口癖或别名纠偏脚本；统一根据当前启用角色卡（`name`、`display_name`、`aliases`、性格与规则）结合直播间上下文由模型自然判断是否在回应自己并按人设接话。
   - 接入统一 6 级身份识别（`resolve_actor_identity`），在 `LiveSessionRunnerMixin.pick()` 中优先调度来自 `bound_owner` 的排队弹幕，其余观众保持礼物与普通弹幕交替及冷却防饿死。

### 不变式

- 人工停止／静音／接管先于自动语音；新礼物默认不打断已开始音频，人工或明确紧急事件除外。
- 受信任的应用装配可通过 `create_app(live_scene=...)` 为指定观众事件提供 `LiveScene`。快照按当前场次和单调时钟核对，最多保留五秒用于本次回复。文字状态进入当前观众输入，网关支持当前图像输入时，角色可在生成回复时一并看图。快照字节只在本次请求中使用；失去视觉准入时可以根据有效状态生成，过期快照由现有文字路径接管。游戏控制继续由游戏适配器仲裁。
- 每个语音事件只有一个有效状态，WS重连／重启不重放旧礼物或已完成任务。
- 礼物和普通消息同样受内容约束，付费不增加工具权限。
- 播报使用有界队列，直播优先于离线评论，推理并发按网关配额调度。

P1可调建议为普通弹幕60%／礼物25%／主动话题15%，以实际音频时长记账；空队列可借余量，结合aging与同用户冷却防饿死。该比例不是未经测试的公平性结论。优先级依次为人工控制、时效反馈／礼物、选中普通互动、冷场／预录、离线分析／维护。

### 直播推理额度

直播按服务实报窗口为台词和思考预留输出额度，台词和语音只读取结构化可见正文。分别验证模型能够完整输出台词和播放器的实际首音。[直播验收](../../plans/current.md#待闭环工作与验收项)

## 事件与播放状态

PlatformConnector.events() → AsyncIterator[NormalizedEvent]。事件至少包含 event_id／platform／room_id／session_id／type／platform_user_id／display_name／timestamp／text／metadata，时间含时区。平台无稳定ID时生成注明来源的组合去重键，不假设绝对唯一；昵称不决定身份。Scheduler.submit(event) → JobID 不承诺每条消息获得Speech Slot。

会话目标：stopped → connecting → ready → live ↔ paused → winding_down → stopped，故障可为degraded／error。paused可收录但不启动后续生成／播放；排班到期、加班耗尽或执行 `control("wind_down")` / `request_wind_down()` 进入 `winding_down`：立即阻止新开局、新点歌与插件轮换，按 `wind_down_timeout_minutes`（默认 `0` 表示等待当前活跃插件任务到达 `graceful_boundary`：`immediate` \| `round_end` \| `song_end` \| `step_end`）完成收尾后触发自然告别（内部 `Event.type="farewell"`，与 `"idle"` 同级内部守卫），再迁至 `stopped` 并执行 `schedules.on_wind_down_completed()`、清理临时覆盖（`live_session_overrides` 与激活的 `persona_session_overrides`）及恢复运营状态。人工 `stop`、`mute`（及 `stopping` 路径）保持立即停音／取消，不等待插件任务边界。

任务语义：received → normalized → filtered/queued → selected → generating → synthesizing → ready_to_play → playing → completed，另有expired／skipped／failed／cancelled，记录状态与时间。仅completed算回应。静音、跳过、停止、切角色／版本取消当前并通知停音，清队列不把任务记播完。

OverlayBus.emit(audio,animation,subtitle) → Ack，以相同播放ID／nonce关联媒体。单一播放者持当前nonce先started再ended才completed；缺播放器、错误、超时、断线、取消、重启不算完成也不重播。第二页待机，断线立即停音／清字幕，忽略过期确认。

Omni 参考朗读将动态直播台词按标点拆成最多四段。首段合成后即可送播，最多预合成下一段。每段使用独立播放 nonce，字幕使用实际音频段对应的台词。最后一段确认结束后，已确认各段的台词合并写入任务和对话记忆。固定录音和点歌使用各自的播放路径。`first_audio_ms` 从服务器接收事件到首段浏览器 `playing` 确认。

持久语义包括events的平台事件键、场次、用户、类型、原始数据、状态；response_jobs的源事件集合、角色版本、状态、台词、情绪、音频引用及耗时。去重与保留期配合，重启取消遗留活动任务并保留完成事实。

## 表情、overlay与音乐

| ID | 原优先级 | 要求 |
| --- | --- | --- |
| MEDIA-01 | P0 | MUST 有待机、说话、开心、生气、困惑、礼物清单，支持PNG／GIF／WebP，无需Live2D。 |
| MEDIA-02 | P0 | MUST 独立/overlay，透明／场景背景、字幕和表情，适于OBS浏览器来源。 |
| MEDIA-03 | P1 | MUST 唱歌时有随实际人声变化的嘴部动画；SHOULD 嘴／眼／特效分层与简单Web动画，减少整图制作。素材和降级规则见下文。 |
| MEDIA-04 | P1 | MUST 有限情绪／动作映射素材，缺失回退待机／说话图，不影响语音。 |
| MEDIA-05 | P1 | MUST 点歌识别、去重、候选确认、排队、跳过、当前曲目及播放／暂停；Mock song不冒充音乐已播放。 |
| MEDIA-06 | P1 | MUST 播放与检索分离，本地曲库有直播许可，网易云仅候选搜索／元数据，会员权不等于直播权。 |
| MEDIA-07 | P1 | SHOULD 讲话时音乐ducking并限制同时音源数。 |
| MEDIA-08 | P1 | MUST 当前点歌正常直接播放现成歌曲，TTS继续说话；保留可替换演唱模型接口，未挂载模型时明确不可用。未来接入后队列区分直接播放／角色演唱，不能把普通TTS朗读歌词算作演唱。 |
| MEDIA-09 | P1 | MUST 独立直播工作台管理可拖拽的场景组件，保存布局并供独立overlay呈现；预览不争抢实际播放权。 |
| MEDIA-10 | P1 | MUST 先盘点复用现有角色与动画，再寻找可用现成素材并做必要适配，确有缺口才生成部分新素材；记录来源、许可、修改和角色版本。 |
| MEDIA-11 | P1 | MUST 当前歌曲、歌词、队列和口型使用实际播放时钟；准备中、暂停、结束、失败与人工停音均有对应状态。 |
| MEDIA-12 | P1 | MUST 在线点歌为默认关闭的可选组件，单个Node辅助进程通过私有协议获取元数据与音源；复用既有队列、鉴权和OBS播放器，不另开代理／模型进程。 |
| MEDIA-13 | P1 | MUST 默认波点→咪咕，优先请求FLAC、允许合格高码率回退；检查实际文件格式／码率、歌手、标题／版本和时长，不把请求目标或第一候选视为匹配事实。 |
| MEDIA-14 | P1 | MUST 在线缓存有容量、时长、下载大小与时限，最多预备当前及下一首；关闭取消在线当前／待播／准备并退出组件，保留缓存、配置、本地歌曲与TTS。 |

素材记录ID、角色、事件标签、路径、版本及许可；music_queue记录请求事件、曲目、来源、授权、模式、演唱声音／模型版本（适用时）及状态。未授权歌曲不公开播放。礼物可按档位映射专属音效／动画，不靠无限竞价抢占。

仓库内置的默认示例图集（`third_party/whale-avatar`）采用统一比例与独立清单保存素材版本与逐项来源，署名与修改说明随镜像分发。运行时通过当前角色卡及其 `avatar_manifest` 独立引用立绘与表情，不把任何默认角色的 GIF 写死到播放器。

## 点歌的两种模式

| 模式 | 行为与输入边界 |
| --- | --- |
| 直接播放 | 播放有相应用途许可的现成歌曲文件／已获准媒体源；无需调用LLM或TTS重新生成歌曲，标明实际演唱者／音源，不冒称当前角色合成演唱。 |
| 角色音色演唱（预留接口） | 当前不挂载演唱音频模型，不要求说话TTS唱歌；请求须明确返回模型未接入。后续通过独立Provider挂载能唱歌的模型，沿用当前角色声音身份与播放契约。具体能力由[声音规范](../foundation/models-and-audio.md#说话与演唱能力)约束；真实模型仍须另做音质与资源验收。 |

Operator在WebUI维护曲库、音乐音量、队列限额／同歌去重／同用户冷却，默认直接播放；未挂载演唱模型时该模式禁用，也不能保存为默认。后续挂载后可在默认设置与单次点歌选择演唱模式。默认模式只作用于新确认项，已入队项保留原模式和声音身份，改变时须显式操作，不在播放中偷换。未来模型配置和资源切换须沿用资源规范，不借接口预留擅自换声或切云端。

点歌流程：识别请求 → 检索候选 → 同名歧义确认 → 检查来源／用途许可与模式能力 → 有界入队 → 准备媒体或生成演唱 → ready → 实际播放。队列显示歌曲、点歌者、模式、准备进度／失败原因，支持跳过、移除和人工调整顺序。缺引导素材、后端不支持、资源不足或超时须明确失败／不可用，不能静默改为直接播放、换声、读歌词或调用外部服务；Operator可显式改模式重新准备。

生成和下载都在有界任务中进行，不阻塞停止／静音；整曲生成须有独立可取消的时限和进度，不能无限延长短句TTS超时来掩盖瓶颈。歌曲／歌词／伴奏、声音模型与生成结果分别检查用途许可。网易云等检索结果仅供候选与元数据，不因此成为获准音频源；模型和观众只可提出歌曲文本或合法曲库ID，不能提交任意URL／路径用于下载或执行。

可选在线点歌复用工作台的独立开关与现有队列。指定NeteaseMusic-API仅供元数据／歌词，指定UNM仅通过波点／咪咕库接口解析；不调用元数据API内的第二解析器或UNM的远端兜底。来源优先时完全移除`SELECT_MAX_BR`，FLAC请求与实际流格式分开记录。保留原始FLAC／MP3及正确媒体类型，不逐首转码。默认320000 bit/s回退、禁止更低码率、音乐池最高15 GiB（新安装默认15 GiB，兼容已有缓存限额）、单曲96 MiB／600秒、下载90秒；当前／下一首及本地曲库引用的缓存不能被淘汰。地址过期后重新解析，任务不持久保存签名URL。请求缓存命中仍须验证文件身份和媒体信息。

在线点歌明确区分broadcast与local_test用途，已有配置默认broadcast并继续要求直播用途确认。本机／OBS技术测试须由Operator显式选择并记录说明，只接受工作台／Mock点歌，不据此填写直播或商业授权；来自真实平台的点歌仍须使用已确认的直播用途。部署时选择online环境安装Node及固定依赖，并持久保存环境选择，普通程序更新不得丢失已安装的组件；依赖不变时复用基础和在线扩展镜像。

在线搜索用规则识别`点歌 歌名`，唯一精确候选入队，同名／歌手／版本歧义返回候选。序号选择仅属于原平台、房间和稳定用户ID，候选120秒过期；主播可确认。标题、所有歌手、版本标记必须一致，有候选时长时先检查；下载后实际时长差不得超过3秒。主LRC缺失时尝试备用歌词接口，仍缺失明确显示未同步。组件未安装、缺咪咕凭证、解析／下载／质量校验失败与进程退出均显示具体状态，可人工重启；不自动调用其他源、降低被禁止的音质或触发演唱。

播放延续单一播放者、播放ID／nonce和started／ended确认契约：准备好、入队、合成结束都不算播完。歌词与进度以播放器实际currentTime为准，有时间轴则逐行同步，无时间轴则显示静态歌词并注明未同步，不伪造逐字高亮。歌曲播放暂停冻结当前进度／歌词并闭嘴，恢复从同一有效播放位置继续；该控制与阻止后续任务启动的会话暂停分别展示，不混用。结束、跳过、停止、断线或失去播放权后停止关联音轨与动画，不重播已取消歌曲。只有收到ended且此前有效started的完整播放才计完成，跳过和取消分别记录。

歌曲人声／伴奏属于同一播放任务，统一暂停／停止和音量控制；讲话、礼物音效和歌曲按配置共享音频预算，限制叠加音源。歌曲与互动语音须有明确仲裁，默认礼物不直接打断已开始歌曲；需要穿插短句时按配置duck或暂停，不能两条未协调的人声同时播出。管理区试听与预览不得向正式overlay提交播放任务或伪造ACK。

## 直播工作台与场景编排

直播工作台以节目播控、点歌队列、弹幕与对白为主要区域。场景编排、曲库和互动设置在直播内分区。独立窗口与主工作台使用同一直播台。进入页面、编辑布局与打开预览保持当前直播启停状态。场内列表带真实来源，按场次切换并限制显示条数。只有管理会话可读任务与接收状态，OBS 播放凭证继续用于节目所需的画面、音频和播放确认。

参考默认深海直播间排版拆分视觉元素，默认角色居中偏左、歌曲与队列在侧边、歌词靠近角色下方、弹幕及礼物信息在底部或空余区；这是可调整的初始构图，不把整张截图当不可拆背景。默认深海主题配合当前角色立绘/Q版素材呈现，避免装饰遮住歌曲、歌词和互动文字。

| 场景组件 | 内容与交互边界 |
| --- | --- |
| 背景与装饰 | 海底／房间背景、灯光、唱片、贝壳、气泡等独立装饰层；支持场景或透明输出。 |
| 角色与表演道具 | 现有Q版形象、表情、唱歌嘴部动画，以及可独立摆放的麦克风等道具。 |
| 当前歌曲 | 歌名、实际音源／演唱模式、点歌者、封面、播放进度和状态。 |
| 歌词／说话字幕 | 歌词与互动台词可分开摆放，随对应播放任务更新，避免叠字。 |
| 点歌队列 | 待播歌曲、点歌者、模式与准备状态；空队列显示占位，不捏造点歌。 |
| 弹幕互动 | 有界滚动展示消息与昵称；画面展示不表示每条都已生成回复。 |
| 礼物与陪伴 | 礼物提示／本场心意、感谢效果、陪伴信息；来访／点赞／关注等可选指标仅展示实际可用数据，缺数据用空态。 |
| 标题与状态 | 直播间标题、活动文案、当前演出状态及必要AI标识；平台本身的关注／点赞按钮不照搬为本地控件。 |

角色、信息面板、道具和装饰都应独立定位；背景可锁定。编辑模式支持鼠标拖拽、缩放、图层顺序、显隐和锁定，并提供选中组件的数值位置／尺寸调整，便于精确布置。保存布局至少覆盖画布尺寸、组件ID／类型、位置、尺寸、层级、可见性、锁定与素材引用，刷新／重开可恢复；提供默认布局和重置确认／撤销，避免误操作丢失布局。以明确画布坐标保存并在预览／OBS按比例映射，不依赖管理页窗口像素；初始以16:9桌面横屏为基准，预留画布尺寸调整。

WebUI承担编辑与配置，`/overlay`承担只读演出输出。场景布局与播放会话分离；拖拽、保存和切换预览不重启当前音频或产生额外播放者。工作台预览默认静音，只镜像播放状态／时钟；正式音频仍由获得播放权的单一overlay输出，第二个输出页继续待机。OBS画面不出现拖拽手柄、管理令牌、配置面板、后台日志或启停按钮。

## 素材复用与唱歌动画

素材优先级：仓库现有六套GIF与其上游图集／分层源 → 可用于目标场景的现成图片、口型帧和动画 → 基于既有素材裁切、拆层和简单Web动画 → 仍有缺口时才生成所需局部图片／动画。不先整套重画形象、背景与动作。优先寻找与当前造型兼容的张嘴／闭嘴、眨眼、唱歌／麦克风动作；保持发色、服装、比例、鲸尾和透明边缘一致。来源／许可不清的候选保留待核实状态，不直接当作已获准素材分发。

现有`talking.gif`是招呼动作，不表示口型同步。唱歌至少具有随实际可听人声变化的开／合嘴，优先使用已有嘴型或可拆层帧，不强制Live2D／3D或精确音素级嘴型。口型采用人声音轨包络或与成品对应的人声活动时间轴；前奏／间奏只有伴奏时闭嘴，不能仅靠队列状态或整曲循环张嘴。直接播放也可驱动角色做跟唱视觉，但歌曲卡保留真实音源与模式标识。

图片／GIF 为默认演出素材，Live2D 可按角色安装。Live2D 包按文件完整性、动作映射和 SDK 兼容性校验，来源与许可标签作为素材元数据展示。 [安装与验证](../../guides/live/avatar.md)

暂停、静音、失去播放权、结束、跳过、取消时停止口型并回待机。嘴型／动画资产缺失或加载失败时回退现有完整角色／说话GIF，音频仍可播，工作台明确提示视觉降级，该情况不能算唱歌口型验收通过。新资产继续按角色manifest引用，附来源链接、原许可、修改方式和版本；沿用[上游素材边界](../../../third_party/whale-avatar/ASSET_LICENSE.md)，参考截图与社区角色参考不自动获得额外再分发权。

## 验收

| 验收 ID | 通过条件 |
| --- | --- |
| AC-04 | 同一Mock事件两次注入日志可见，仅一次有效入队。 |
| AC-05 | 混合100条弹幕／10条礼物，队列有界，无无限重播，普通互动不永久饿死。 |
| AC-06 | 播报中静音／停止立即停止当前及后续自动音频，断线恢复不重播旧礼物。 |
| AC-09 | OBS浏览器来源显示角色／GIF／字幕，缺图不影响语音；浏览器确认不能代替OBS本体验证。 |
| AC-10 | 未许可音乐不公开播放，合法曲库可点歌、跳过和看队列。 |
| AC-15 | 默认直接播放真实完成，未挂载模型时演唱请求被明确拒绝，界面禁用未接入模式；注入接口测试Provider可验证声音／模型身份、缓存隔离、超时与取消，但不冒充真实音质通过。未来真实模型须另做同曲演唱与人工试听验收。 |
| AC-16 | 工作台可独立进入；角色、弹幕、歌词、当前歌曲、队列、礼物及装饰可拖拽编排，缩放／层级／显隐／锁定有效；保存刷新后恢复，重置有保护。预览与OBS画面按同一画布布局，管理控件不进入输出。 |
| AC-17 | 打开工作台预览与第二overlay不重复发声／争抢ACK；歌曲实际开始／结束才推进播放事实，暂停／恢复、跳过、静音、断线与取消的歌词、进度、音轨和状态一致。 |
| AC-18 | 有人声时嘴部开合，前奏／间奏、暂停／静音／停止时闭嘴／待机；缺素材回退且提示降级，不影响音频，不以招呼GIF代替口型通过。 |
| AC-19 | 新增或改造素材可追溯来源、许可和修改；先完成现有／现成素材盘点，生成仅补未覆盖部分，整体角色造型一致。 |

真实B站接入按 [直播开放平台](https://open-live.bilibili.com/) 实际权限。交互与调度参考 [Open-LLM-VTuber Web Mode](https://docs.llmvtuber.com/en/docs/user-guide/frontend/web/) 和 [LiveStream-Agent](https://github.com/tian-xiu/LiveStream-Agent)，不直接继承其代码、行为承诺或素材许可。
