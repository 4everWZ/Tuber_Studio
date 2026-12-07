# 直播工作台与点歌

从侧栏进入「直播工作台」。直播台集中显示节目与播控、歌曲队列、弹幕与礼物、播报记录。场景编排、曲库与点歌、直播设置和互动玩法在直播内切换。同一服务的 `/live` 提供独立窗口，与主工作台使用同一直播台。本机直接访问无需管理令牌，远程访问遵循[部署认证设置](../deployment.md)。打开页面后须显式开始场次，编排场景时保持预览静音。

新装默认关闭直播。号主启用 `features.live_enabled` 后，可在隔离场次用新句核对当前角色朗读和独立播放器回执。[部署指南](../deployment.md)

## 编排画面

在画面或左侧图层选择组件，鼠标拖动移动、拖右下角调整大小；方向键微调1px，Shift＋方向键微调10px。右侧可输入位置、尺寸和层级，设置显示／锁定。背景可选深海场景或透明；标题、角色、当前歌曲、歌词、队列、弹幕、礼物和装饰独立编排。

点击「保存布局」才持久保存并更新overlay；刷新后恢复已保存布局。未保存时可「撤销布局修改」，「恢复默认布局」会先确认，再作为未保存修改呈现。预览静音，编辑或保存不会重新播放音频。

在直播台展开「OBS 输出与运行工具」，打开播放器或复制 OBS 浏览器源地址。链接含独立播放凭证，请勿公开分享。一个输出页面获得播放权，其余待机。工作台始终静音，节目字幕以实际播放的音频段为准。播报记录等播放器确认整条播完才显示台词。OBS 输出不含编排手柄和管理控件。

## 曲库与正常点歌

1. 导入16-bit PCM WAV、FLAC或MP3歌曲，每个文件最多96MiB、时长0.05至600秒、单／双声道。原始文件直接缓存与播放，使用对应媒体类型，支持范围请求。填写歌曲名、演唱者、来源与用途说明；未确认目标直播用途的条目可保存，不能播放。商业模式另检查商业用途。
2. 可同时提供独立人声用于开／合嘴；未提供时提示口型降级，保持待机，不以伴奏振幅驱动张嘴。仓库内置示例图集（`third_party/whale-avatar`）提供默认嘴型，任意角色卡均可通过 `sing_open`／`sing_closed` 标签提供专属口型。可选伴奏作为后续演唱接口的素材预留，当前直接播放仍使用完整歌曲文件。
3. 可提供带时间戳的LRC歌词，如`[00:12.00]第一句`。歌词以实际播放器时钟逐行更新，未提供时显示无同步歌词。
4. 显式开始Mock直播并打开播放器，从曲库点歌即可正常播放现成音频，不经过TTS唱歌。TTS继续用于互动说话。`song`事件可用`metadata.song_id`明确曲目；纯歌名只接受唯一精确匹配，同名须在曲库确认。

歌曲队列可上移、下移、移除。歌曲调整保留其他待播互动的位置。「清空全部待播」包含歌曲和互动，当前播放继续。点歌设置可修改音乐音量、队列上限和同用户冷却。同曲排重。歌曲与互动串行播出，歌曲中穿插讲话的音量降低仍待接入。

「暂停歌曲」冻结当前音频／歌词／口型，「继续歌曲」恢复同一位置；「暂停队列」只阻止后续任务开始。跳过、紧急静音、停止或播放器断线会取消当前任务，已取消内容不自动重播。只有实际开始并正常结束才记为完成；歌曲播放不写入角色对话记忆。

## 可选在线点歌

先按[组件安装说明](../../../components/song_requests/README.md)安装 Node.js 22+ 与本目录锁定的依赖，再开启工作台「在线点歌 → 启用点歌」。默认关闭，不随进入工作台启动。普通程序安装／镜像不携带 Node 或这部分依赖；可单独构建带组件的镜像。记录音源与目标用途说明并确认使用范围，沿用本地曲库的用途检查。

开启后可搜索歌名／歌手并确认专辑和版本，再加入现有队列；音频由原有 OBS 页面播放。弹幕 `点歌 歌名` 按规则识别，唯一精确匹配自动入队，有歧义时工作台展示候选。持有稳定平台用户 ID 的观众可在同一房间、120 秒内回复序号，主播也能点击确认；昵称不作为身份。没有匹配时不会擅自选首条或让 TTS 念歌词。当前可从 Mock 入口验证规则，真实直播平台 Adapter 仍后置。

默认按波点 → 咪咕顺序，先请求 FLAC，再尝试该音源的高码率，随后才换下一音源。高码率默认要求320 kbps，不接受更低音质；可在设置修改阈值并显式允许低码率。咪咕需要服务环境变量 `MIGU_COOKIE`，界面显示是否配置，不回显内容。实际文件的格式、采样率／位深或码率在播放信息中显示，不把上游声明当作实测音质。

只预备当前及下一首歌曲。音乐总缓存新安装默认15 GiB、最高15 GiB，已有上限保留，单曲默认96 MiB／600秒，下载最长90秒；源地址使用前重新解析，缓存不存签名 URL。缓存音频完整下载后检查实际流时长，与已确认版本相差超过3秒即拒绝。歌词取逐行LRC，主接口缺失时尝试另一歌词接口，仍缺失则显示无同步歌词。检索记录和播放任务保留歌曲ID、歌手、专辑、版本标题与时长。

关闭、重新配置或重启组件会停止当前在线歌曲、取消在线待播及准备，并退出旧 Node 进程；缓存与配置保留，本地歌曲和 TTS 互动不受关闭动作清理。组件故障时查看错误并点击「重启点歌组件」。准备失败的队列项会显示原因，可移除后重新点歌；不会静默降低到被禁止的码率或替换其他版本。

## 后续挂载演唱模型

当前没有默认演唱模型，WebUI显示「模型待接入」并禁用该模式；不能将它设为默认，也不会自动下载模型、转换音色或修改现有说话TTS。

开发者从 `tuber_studio.live.music.singing` 导入 `SingingProvider`、`SingingRequest` 和 `SingingResult`，在应用构造时通过 `create_app(..., singing_provider=provider)` 挂载。Provider 声明 `id`、`version`、有界 `timeout_seconds`，实现异步 `prepare(request)` 和 `close()`。框架提供已验证的歌曲／可选人声／伴奏路径、歌词、当前音色配置／可选参考及受控输出目录。模型返回 `SingingResult`，声明声音 ID、Provider 身份、音频和可选人声轨。接口定义见[歌声实现](../../../src/tuber_studio/live/music/singing.py)。

模型只负责生成音频，不自行播放。服务统一校验输出路径、格式、非静音、声音／模型身份并隔离缓存，沿用原播放者与ACK；取消／超时会传播到Provider，具体实现须释放自身推理／子进程资源。接口测试不证明音质通过，未来模型须另做人工试听与设备资源验收；详细契约见[声音规范](../../specs/foundation/models-and-audio.md#说话与演唱能力)。

在「直播设置」或主工作台「设置 → 存储与维护」可查看实际容量、受保护与可回收大小，设置各池上限并清理。导入曲库与在线歌曲共用音乐额度，曲库引用和播放／待播素材受保护，需先移除曲库条目才可回收其原文件。


## 插件组合、礼物语义与优雅下播

### 插件组合与互斥规则

1. 在「互动与玩法 → 插件组合与互斥」可自由勾选已注册插件，支持纯聊天（仅启用 `ambient_chat` 等共存能力）、单游戏／单互动节目、多游戏轮换池及共存能力（点歌派对、加班能量、冷场导演等）任意组合。
2. 启用多游戏轮换时，可设置 `rotation_enabled`、轮换池 `rotation_pool`、触发方式 `rotation_trigger`（`manual` 手动 / `round_end` 回合结束 / `duration` 定时 / `vote` 观众投票）及间隔 `rotation_interval_minutes`。
3. 系统按两层规则实时校验配置（`/api/v1/live/plugins/validate`）：
   - **配置期互斥**：检查插件声明的 `conflicts_with`、`config_mutex_groups`、前置依赖 `requires` 及不支持轮换（`can_rotate=False`）插件在同一槽位的配置冲突，存在错误时阻止保存并展示具体冲突原因。
   - **运行期互斥槽位**：同一 `exclusive_slots`（例如主舞台 `stage_activity`）在运行期最多激活一个插件；同槽位多个已启用插件可通过界面按钮（`/api/v1/live/plugins/{plugin_id}/activate`）或轮换策略即时切换。
4. 工作台中的游戏／互动控制按钮由当前激活插件的 `manifest.actions` 动态渲染，无需为新增游戏手工改动页面枚举。

### 礼物语义映射

1. 在「礼物与语义规则」管理 `GiftCatalogConfig`（`/api/v1/live/gifts/catalog`），可新增、编辑、启停和删除自定义规则（匹配 `gift_names`、电池区间 `min_coin` / `max_coin` 与优先级 `priority`），并设置未匹配礼物的兜底语义 `unmatched_default_meaning`。
2. 每条规则可配置语义含义 `meaning` 与确定性副作用 `effect_kind`：
   - `sentiment`：仅记录情感与语义上下文；
   - `overtime_extend` / `overtime_energy`：在启用加班插件且未进入下播收尾时按 `extend_minutes` 或 `energy_bonus` 增加加班时长或能量；
   - `plugin_action` / `custom`：触发指定 `target_plugin_id` 的 `action`（附 `action_params`）。
3. 已启用插件声明的 `default_gift_effects` 会自动并入目录（操作者自定义规则优先级更高）。礼物副作用执行后，结构化结果（`gift_context` / `live_outcome`）会交由当前角色卡驱动模型自然回应，不再使用固定套话跳过生成。

### 优雅下播（`winding_down`）

1. 在「直播设置 / 排班与选项」配置 `wind_down_timeout_minutes`（默认 `0` 表示等待当前活跃插件到达任务边界再结束；`> 0` 表示最迟等待指定分钟数）。
2. 当排班到期、加班时间耗尽或号主点击「任务结束后下播（`wind_down`）」时，会话状态进入 `winding_down`：
   - 顶栏显示 `winding_down` 徽标与当前阻塞任务（`blocking_tasks`，如等待一局游戏 `round_end`、当前歌曲 `song_end` 或动作步 `step_end`）；
   - 系统停止接收新开局、新点歌与插件轮换，同时保留正在收尾的当前任务直至自然结束或超时；
   - 任务结束后由当前角色生成自然告别台词并迁至 `stopped`，同时自动清理临时覆盖（`live_session_overrides` / 激活的 `persona_session_overrides`）并恢复运营任务状态。
3. 需要立即中断演出时，请使用「立即停止（`stop`）」或「紧急静音（`mute`）」，二者保持即时生效而不等待插件任务边界。

## 如何接入新游戏插件

新增游戏插件无需修改核心对话路由（`agent/chat`）或直播主循环枚举，按以下步骤即可同时接入直播与号主对话双链路：

1. **实现游戏适配器或插件类**：
   - **适配现有接口（推荐）**：继承 `tuber_studio.live.games.game_livestream.BaseGameAdapter`，声明 `name`、`display_name`、`actions`，实现 `get_status()`、`decide_and_step()` 与 `execute_action(action, params=None)`，随后通过 `GameAdapterPlugin`（`src/tuber_studio/live/plugins/builtin_games.py`）包装。
   - **原生插件协议**：直接实现 `tuber_studio.core.live_plugins.LivePlugin` 协议并提供 `PluginManifest`（设置符合 `^[a-z0-9_]{1,48}$` 的 `id`、`category="game"`、`exclusive_slots=["stage_activity"]`、`graceful_boundary` 如 `"round_end"`/`"step_end"`、声明带 `supports_chat` / `supports_live` / `requires_confirmation` 的 `PluginActionSpec` 列表、可选 `default_gift_effects` 等）。
2. **注册到插件注册表**：在装配阶段调用 `LivePluginRegistry.register(plugin)` 注册实例。
3. **自动联动能力**：完成注册后，新游戏将自动获得：
   - 直播工作台「插件组合与互斥」中的启停／轮换／动态动作面板；
   - 礼物语义规则编辑器中的 `target_plugin_id` / `action` 可选目标；
   - 直播模型按需查询 `status` 短工具（`section="plugins"`）与 `winding_down` 边界等待支持；
   - 号主对话链路通过 `live_facade(runtime).available_chat_games()`、`available_plugin_actions()` 与 `execute_plugin_action()` 提供的动态发现与执行能力。

## 房间活动与可选 Q 版 Live2D

独立直播工作台可开启房间投票和结束投票。已识别的参与明细不进入回复队列，结果留在本场共享上下文。网页取材、天气和冷场短句均可在直播工作台设置。天气需填已授权公开的地点；免费天气接口限非商业用途并展示归属。冷场沿用已有播放队列。

本机默认使用现有图片／GIF，沿用同一个 OBS 浏览器源和播放器。社区「DS 鲸鱼娘」适配包作为可选素材留存，需要时再安装到角色运行目录。 [Q 版大肥鱼 Live2D 接入](avatar.md)
