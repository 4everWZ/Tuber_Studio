# 私有语音电话与直播演出

电话始终使用原生双工语音。点击开始才签发限定到 `/v1/realtime` 的普通应用票据。电话的 Avatar 发现接口兼容旧客户端，固定返回空列表；服务端已移除电话媒体绑定与 WHEP 订阅路由。当前角色的历史验收录像仍由已登录的号主通过原录像入口播放。

设置页的「直播 Avatar（TBD／暂不可用）」已禁用。Pets 可独立开关，已登录的工作台与通话共用一只宠物。工作站通过 `GET /api/v1/system/settings/performance` 提供持久偏好，默认值为 `{"pets_enabled":true,"avatar_enabled":false}`。设置页只更新 `pets_enabled`。历史保存的 Avatar 偏好不会启动媒体会话。

点击宠物可以换表情。系统开启「减少动态效果」时，默认大肥鱼以静态睡姿显示。打开电话后，同一只宠物移到通话窗口中央。选择「最小化通话」后可切换工作台页面，通过停靠栏恢复窗口、静音或挂断。退出登录、身份失效、切换角色或离开工作台文档会释放通话。选择「更多对话操作 → 隐藏角色宠物」会同步到设置，语音仍可使用。

点宠物旁的「角色包」选择本机目录。基础素材须包含 `q/png/01.png` 至 `06.png`（1752×2336）与 `mature/png/01.png` 至 `06.png`（1664×2496）。Q 版还可附带 `q/sprite/manifest.json` 和清单中声明的 PNG 或 WebP 图集，不接收清单以外的文件。预览显示两组素材的首帧，可暂停动态效果或移除角色包。角色包按当前号主账号和工作台挂载位置存于此浏览器的 IndexedDB。账号未识别时暂不开放安装。本机包只提供图像和清单，不能载入脚本。退出登录时释放画布和图片临时地址。

Q 版默认女仆装与本机包匹配时，宠物可随聊天与实际语音播放活动。成女默认衣装使用同形态的基础动态女仆装，宠物旁会提示这个差异。可以关闭提示，或在「角色包」里暂停动态。自定义衣装没有对应动态素材、已选表情、系统开启减少动态效果或引擎不可用时，宠物使用原有图片。语音回执仍由实际播放器生成。

动态宠物使用 Aqua Avatar 0.3.0，版本和来源修订见[本仓运行包清单](../../frontend/public/aqua/version.json)。鼠标在画布内短暂扫过时，宠物会先看过去。停在一侧时，头部跟进，随后肩膀和腰身转向。移出后回正。基础素材使用正面分层立绘，转向范围有限。成女正站时尾鳍在双腿后方展开。工坊只接收画布内的指针事件，不读取系统光标，也不依赖独立桌宠进程。

部署通过同源挂载前缀下的 `/static/aqua/characters/dafeiyu/index.mjs` 提供动态引擎，Vite 开发入口使用 `/aqua/characters/dafeiyu/index.mjs`。两者都解析为同源完整 URL，让浏览器直接加载公开目录中的模块。衣橱重新核对期间显示静态宠物。引擎提供 `setForm` 时，同一画布和引擎实例可切换已匹配的形态。口型使用输出设备已播放的最近 20 毫秒 PCM，跨音频包连续采样。隔离浏览器验收入口 `tests/browser/run_private_call.py` 使用本机回环夹具，截图和预览可用测试生成的 PNG。

工作台通过 [PetRuntime](../../frontend/src/shared/avatar/dafeiyuPet.ts) 以响应模式运行。画布只传活动状态和口型强度。引擎必须支持 `setActivity`、`setPose` 和 `dispose`。没有可选的 `setForm` 时，切换形态会重建实例。挂载或绘制失败时退回静态图片，通话仍可继续。未来的[浏览器动作接口](../specs/foundation/interactive-home.md#浏览器动作接口)尚未接入，独立桌宠的身份、记忆、授权和运行状态不会随引擎进入工作台。

从「更多对话操作 → 私有语音通话」直接开始，默认不接续文字对话。拨号前展开「指定通话话题」可手写话题，也可勾选「接着聊刚才的私聊话题」。勾选后，工坊按授权核对当前角色和号主最近 30 分钟内的可见普通私聊原话，仅用来检索对应记忆。关联任务只带入获准的工作摘要。未连接文字对话或没有合适的来源，仍可直接通话。临时通话始终只使用当次上下文。

普通通话中展开「本次已播完」可核对角色实际播完的句子。声音排进队列、生成结束或出现文字都不能证明已经播放。工坊将转写和对应音频配对，等浏览器输出设备的播放时钟越过句末后才计入。缺少可靠分句边界时，等该项音频确认成功并全部播完后再分句。打断、静音或重连时，未确认的部分不计入。设备播放回执不能证明听者实际听见。挂断后清空正文，开启历史引用时仅保留不含正文的私有回执。临时通话不写此回执。

实时电话依据浏览器输出设备的实际播放时钟 `getOutputTimestamp().contextTime` 更新口型。时钟不可用时不推算嘴形或已播进度。静音、打断或断线后只保留已确认片段，未播音频不能在重连后补记为已播。系统减少动态效果仅改变画面。

工坊的语速按入口生效。[社交语音](../specs/operations/social-transports.md)按 1.25 倍编码，[视频讲述](operations.md)默认 1.25 倍，可调至 0.5–2 倍。实时电话沿用自身协商的音频时序。已变速的音频按实际成品时长播放，画布不再乘一次倍率。

通话中可以直接交代一项工作，说清目标后自然停顿。工坊收到已签名的最终转写，识别出明确交办后，在原对话留下任务卡，通话可以继续。完成时同一张卡显示结果，通话还开着时也能当场看到。点击「朗读结果」可以在停顿时听一段结果摘要。挂断后可从原对话继续查看、改口或停止。普通闲聊的转写只在本次通话待选，挂断清空。「查看通话转写」可手动交办，也可核准保存或更正记忆。

拨号时，角色使用当前卡片的名字、简短身份和说话风格，以及工坊号主与角色的关系。要聊某段角色经历，可以在拨号前写下具体问题，也可以沿用刚才的私聊话题。普通通话在建连时只带入与话题匹配的角色背景原文和获准的私有记忆。临时通话只带入简短角色与参与者资料。[Realtime 实际协商记录](../../evaluations/results/private-call-background-20261119.md)

## 获准来电、双向视觉与屏幕共享

工坊通过 `GET /api/v1/agent/private-call/state`、`GET /api/v1/agent/private-call/events`、`GET/PUT /api/v1/agent/private-call/policy` 与 `POST /api/v1/agent/private-call/incoming` 管理主动来电状态机（`ringing`、`active`、`rejected`、`missed`、`ended`、`cancelled`），并与联系判断接口（`CallContactPolicy`）和身份/时段/类型/渠道授权接口（`CallAuthorizationPolicy`）解耦桥接。配置字段统一声明于 `src/tuber_studio/agent/voice/control_specs.py`（`incoming_enabled` 与 `allowed_channels` 为 T2，默认关闭）。请求受理、送达、号主回应、挂断与事项完成（`POST /calls/{call_id}/matter`）分字段持久化，不写入私密转写正文。外部渠道仅在已注册渠道插件具备原生通话能力（`native_call` / `native_voice_call` / `native_video_call`）且获准时才允许发起；能力缺失时不拨号、不发送接听链接、不跨平台追呼。

授权拨号或接听来电均默认仅开启语音，摄像头与屏幕共享保持关闭。通话建连时核对网关 `session.created.session.capabilities.supports_video_frames` 与 `supports_video_source_switch`；旧网关未同时声明明确画面清理能力时不启用摄像头与屏幕共享，保留语音通话与工坊 Pets。能力就绪后，号主可在已接通通话内分别开启/停止摄像头与屏幕共享（支持单开、同时开启及切换共享窗口），界面显示当前来源与采集状态。摄像头与屏幕同时开启时共用由当前组合来源生成的稳定 `video_source` 字符串随帧附带于 `input_audio_buffer.append`，避免双源交替互相取消。浏览器停止共享、切换窗口、拒绝权限、设备断开、角色/授权变更或挂断均立即释放对应媒体轨道、清空待发队列并立即发送 `input_audio_buffer.append`（`audio: ""`、`format: "pcm16"`、`sample_rate_hz: 16000`、`video_frames: []`）清理网关缓存并取消旧视觉代际，同时按 `response.created` 的响应 `id` 拦截已失效视觉触发的迟到分片；语音与工坊 Pets 角色表现保持可用，不依赖独立桌宠进程。

画面发送严格限制单源积压（仅保留最新 1 帧并丢弃过期帧），WebSocket 背压时优先丢弃画面以保全音频。号主可切换「静默时画面明显变化主动开口」或保持安静；静默触发仅发送现有 `response.create`（不附加自造 metadata），并由 `response.created` 返回的 `id` 跟踪生命周期。开口插话或点击「打断当前播报」立即清空本地播放与字幕并取消在途生成。通话字幕与口型同样对齐输出设备实际播放时钟 `getOutputTimestamp().contextTime`。[视觉通话隔离浏览器验收记录](../../evaluations/results/private-video-call-20261221.md)

`/api/v1/live/view` 与 `/api/v1/live/studio` 同时返回 `performance` 和 `lip_sync`。本次工作站 Ditto 验收未通过，`lip_sync.provider` 为 `ditto`，`status` 随 Avatar 开关返回 `off` 或 `tbd`，`renderer` 随 Pets 开关返回 `pet` 或 `none`。播放器复用既有 play 消息的音频包络 `activity.envelope`、采样间隔 `activity.step` 和实际音频时钟；工作台可读 `playback.started/paused/mouth`。静音、暂停和结束时收口。演出开关不改变播放回执。[工作站 Ditto 复核](../../evaluations/results/live-ditto-oc-20261119.md)
