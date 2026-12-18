---
name: tuber-social-replay
description: Use when investigating Tuber Studio replies, unwanted participation, repeated ideas, leaked memories, stickers or uncertain sends across comments, DMs, live, voice, QQ and WeChat. 用于社交问题脱敏复现与回归，区分模型判断、平台回执和终端播放。
---

# 社交互动回放

从仓库根目录工作。先读 [运营指南](../../../docs/guides/operations.md) 及受影响入口的 [规范索引](../../../docs/README.md)。只读现网或使用本地夹具，不用补发、点赞或投稿探测原回执。

## 还原事件

1. 记录时间窗、时区、应用版本、角色版本、渠道和发送位置。分别找来源事件、首次处理、模型原稿、草稿修改、授权、提交预约、平台结果和接收端证据。用稳定的代号保持同人、同楼和同资源关系，去除真实标识和私聊内容。
2. 还原当时能看到的材料。观看开始、可用字幕或真实帧、分 P 与时码、阅读完成、评论、发布分开计数。按更新时间的评论台和按任务开始时间的视频历史没有共同分母。找不到回执就保留未知。
3. 从 `persona/interaction.py`、`operations/kernel/public_expression.py`、`agent/social/` 和对应渠道的输入适配器沿实际调用查。重点比较提供给模型的最终输入和落库的决策。本人验证、普通联系人关联和逐条私人记忆授权要分别查。[记忆范围](../../../docs/specs/foundation/memory.md)

## 构造能证伪的对照

- 同一段话分别来自直接回复、普通路人、在跟第三人说话、误用同昵称的人。姓名、口吻、设备设定不用于识别机器人。加入新证据或情绪变化，保持其余条件相同。
- 首轮就收尾、双方互相附和、高信息量长聊、未答问题、尚未履约、追问与纠错都应有样例。查看当时判断和实际动作，静默不能扣关系。没有点赞权限时不得替换成文字。
- 同账号、角色和视频并发两楼，覆盖拒绝、回执不明、重启核对和重复事件。换号、撤权、解除关联、改稿后再发，确认旧材料不会泄漏。对照已送达的历史，未发草稿不得算说过。
- 单图要测正文确实为空、媒体原件与预览对应、权限在发送前失效、拒绝后无文字补发。平台受理、已核实送达、终端可播放各自记录。[社交通道](../../../docs/specs/operations/social-transports.md)

## 验证和交付

按改动选以下命令。测试夹具应替换平台写入接口并检查调用次数。模型盲评另用经授权的推理服务，保持平台写入为零。

```powershell
uv run --locked pytest tests/persona/test_interaction.py tests/operations/test_public_expression.py tests/agent/test_social_channels.py tests/app/test_social_identity.py
uv run --locked pytest tests/infra/test_social_transports.py tests/live/test_live_world_state_and_decisions.py
node --test connectors/wechaty/bridge.test.mjs
pnpm --dir frontend run build
uv run --locked pytest tests/browser/social_acceptance.py tests/browser/operation_images_acceptance.py
```

向 `evaluations/results/` 写脱敏结论，说明覆盖了哪些真实入口、哪些是夹具、未验证哪些外部能力。按同一批独立候选分别算无价值参与、同义重复、漏回、夹带汇报与每百条实际 token。没有实际采样就标为未测。
