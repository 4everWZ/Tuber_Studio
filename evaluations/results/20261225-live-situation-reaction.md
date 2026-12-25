# 直播情境与反应统一路径：隔离验收（2026-12-25）

基线：`c785b313e00fd0419679a30f239527b86a8eb9c4`。独立 Windows 开发分支 `codex/aqua-studio-live-calendar`；未覆盖主工作区、未部署、未提交外部平台操作。所有测试由隔离数据库、现有本地 OfflineChat/受控模型回包、模拟 Overlay 播放器和原创 PCM 测试信号执行。没有使用用户私人语音或真实直播间身份。

## 结果

- 共享的角色情境：真实普通 Chat HTTP、动态日历取材、直播文字及双工状态快照使用同一当地日期、日历 ID 与来源 URL。既有日历中的圣诞、冬至和无节日日期分别回放，不从图片反推真实生活。角色设定、故事与自主选材仍可自由发挥。
- 观众状态：本场同一可信身份只提供一次问候机会，真实 mock entry 和首次 chat 区分；同名新 UID、无 UID、断线重放、跨日排队、角色替换均有反例。不能把 mock 声称为真实平台事件。
- 舞台：真实 `POST /api/v1/live/plugins/situational_stage/action` 写入既有 scene decoration，读取同一项并通过模拟 Overlay 状态发送；重复相同装饰无新动作回执，跨日和下播恢复基础场景。默认角色画稿和布局保持不变。
- 礼物：唯一事件先持久化，才调用域动作；重复事件、暂停、新旧场次、失败/无变化及跨场取消均按实际结果处理，不为未完成效果制造成功回执。普通礼物描述、角色语气及私有/公共关系来源保持原机制。
- 非语言反应：默认参考/演示音没有自动候选。角色 manifest 明确授权的测试 WAV 由现有 live 模型候选规划为 SFX（普通对话亦可静默加反应动作），从真实源事件 ID 与当前角色、场次绑定原字节证据。两种情绪/动画在模拟播放器读回，PCM 字节相同，`started/ended` 有实际 token 回执。准备音频后撤销授权的样例被源证据阻止，无播放；音效、歌曲及旧媒体错误标签不进入口述、关系、回忆或 FTS，恢复时不重读媒体标签。

## 定向验证

| 验证集 | 已观察结果 |
| --- | --- |
| 最终原生 context/gift/reaction + live world/action + 架构/插件/隐私守卫 | 116/116 通过 |
| 扩展后端：上述与 live runtime、双脑、动态日历、owner 对话、persona world | 174/175；唯一失败为 `test_heartbeat_runs_dreaming_and_goals_respecting_toggles`。当前独立单测与原始 c785b313 独立工作树均复现 `dream_calls=set()`（期待 owner/public），不是本次新增失败。 |
| 实际 PCM 媒体回执、歌曲与正常语音对照（原 SFX 分支测试） | 6/6 通过 |
| 前端 ReplayStudio 组件交互 | 9/9 通过 |
| OpenAPI 生成和同脚本 `--check`、TypeScript、Ruff | 通过；Corepack 在线下载 pnpm 无进展，使用同 lockfile 已安装依赖直接执行 repo 的 `frontend/scripts/openapi.mjs`（即 codegen 命令实际脚本）。 |

## 仍待真实平台验证

`LiveFacade.submit_event` 是既有统一接入点，但当前注册的 native entry provider 仅 mock。官方 [B 站 OpenLive Unity SDK 固定修订](https://github.com/bilibili-openplatform/OpenLive_UnityDemo/blob/5cbe081371b8e2d8f499db57c3e7d5f0c1fa8462/Assets/OpenBLive/Runtime/BLiveClient.cs) 的弹幕、礼物、进房、舰长、点赞聚合等需要具备项目与房间授权的适配器；本版本未见单独关注分派。gift_num/paid/price 必须显式归一化，open_id 是项目范围身份而非真实站内 UID，不能凭昵称跨平台合并。实际房间消息能力、真实 OBS 舞台显示、直播延迟与真实用户确认的反应素材另行验收。当前仅为已验证的通用领域闭环，不声称真实平台已经连接。
