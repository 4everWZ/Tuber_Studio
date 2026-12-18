# 2026-12-19 QQ、微信、身份授权与视频配音回放

本机隔离运行，未登录真实平台、未实发，未连接工作站语音服务。账号能力与平台限制见[接入说明](../../docs/specs/operations/social-transports.md)。下列数字是分批结果，测试文件有重叠。

| 检查 | 结果与证据范围 |
| --- | --- |
| Python 相关回归 | 开发期间选定的回归 234 项通过。收尾重跑渠道、控制面、依赖边界和协议测试 43 项通过，另跑关系、授权、号主身份、直播和社交测试 58 项通过 |
| 传输 | QQ 签名、重放、主动与被动请求、回复目标、结果不明只提交一次。iLink 绑定、游标、会话过期和地址限制。普通微信使用本机 Python 到 Node 的 HTTP 请求，Wechaty 宿主为替身 |
| 权限与记忆 | 核对本人私聊验证、同文字不同消息 ID、撤销再授权、换号、普通联系人关联与逐条共享、群聊与转发隔离、明确委派和低风险设置。待审稿再次核对最初的授权，未知结果不能重发 |
| 前端 | 前端回归 49 文件 253 项通过，补充联系人共享后重跑社交组件，类型、静态检查、OpenAPI 一致性与构建通过。Node 测试 12 项通过，包含微信桥接 |
| Edge | 社交会话、视频创作、号主委派、世界状态 4 项联合通过。验证连接、授权、收发、沉默、草稿、刷新恢复和撤权。视频页从 1.25 倍改为 1.5 倍，刷新后工程沿用该速度，原声切片仍按原时间编辑。配音使用测试模式 |

## 可重复检查

在仓库环境构建前端后运行。浏览器用本机 Edge 和独立的测试库，平台由测试适配器代替。

```powershell
uv run --locked pytest -q tests/agent/test_social_channels.py tests/app/test_social_identity.py tests/architecture/test_control_plane_coverage.py tests/architecture/test_layer_boundaries.py::test_real_repo_no_unexpected_cycles tests/app/test_plugin_routes.py::test_runtime_plugin_hub_wiring_and_channel_profiles tests/infra/test_social_transports.py
node --test connectors/wechaty/bridge.test.mjs
pnpm --dir frontend run check:openapi
pnpm --dir frontend run build
uv run --locked pytest -q tests/browser/social_acceptance.py tests/browser/video_creation_acceptance.py tests/browser/owner_comment_assignment_acceptance.py tests/browser/world_state_acceptance.py
```

## 实机待验

1. 分别核对 QQ 机器人和 Aqua 普通微信专号身份。使用已获准对象核实双向私聊、新会话、主动触达、已加入群、群提及和非提及事件。普通微信需另验好友关系与受邀加入已有普通群，iLink 单独验扫码者私聊。
2. 用同一人两端与无关第三人验证授权边界。验证仅号主私聊原话能委派，检查群聊、转发、错误账号、换绑和撤权。验证重启后继续收件且不重复提交。
3. 分开记录平台受理、原回执查询与接收端实际显示。回执不确定时保留原提交，禁止重发取证。未核验的能力继续关闭。
4. 工作站 TTS 使用同一段文本核对默认与自定义速度、时长和字幕同步，直播原声另验。
