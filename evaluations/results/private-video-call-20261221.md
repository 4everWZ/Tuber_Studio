# 私有双向视觉通话与主动来电验收记录（2026-12-21）

分支：`feat/aqua-video-calls`

## 1. 模拟输入与隔离协议验收（已通过）

### 后端单元测试与架构守卫
- 命令：`uv run --locked pytest tests/agent/test_private_call.py tests/agent/test_call_world_guard.py tests/agent/test_private_playback.py tests/architecture/test_layer_boundaries.py tests/architecture/test_plugin_boundaries.py tests/architecture/test_control_plane_coverage.py`
- 覆盖行为：
  - `PrivateCallPolicy` 全部字段与 `PRIVATE_CALL_CONTROL_SPECS` 覆盖、风险分级（`incoming_enabled`/`allowed_channels` 为 T2，`allowed_types`/`allow_urgent_during_quiet_hours` 为 T1，免打扰与暂停为 T0）。
  - 获准来电完整状态机（`ringing` -> `active` -> `ended`；`ringing` -> `rejected`；`ringing` 超时转 `missed`；策略暂停或角色/作用域切换立即转 `cancelled` 并触发 `CallGuard` 失效）。
  - C 联系判断桥接（`CallContactPolicy`）与 D 授权桥接（`CallAuthorizationPolicy`：免打扰时段、紧急来电覆盖、渠道与类型校验、授权版本校验）。
  - 外部渠道原生通话能力门控：未声明原生通话能力的渠道返回 `accepted=false, denied_by="capability_missing", fallback_prohibited=true, join_link_sent=false`（不拨号、不发接听链接、不跨平台追呼）。
  - 受理、送达、本人回应、挂断、事项完成（`/calls/{call_id}/matter`）分别记录，不落盘私密转写正文。
  - 授权拨号与接听来电默认 `camera.enabled=false`、`screen.enabled=false`。

### 前端纯逻辑、组件与契约检查
- 命令：
  - `node --test frontend/src/features/chat/call/PrivatePlayback.node.test.mjs frontend/src/features/chat/call/visualCoordinator.node.test.mjs`（10/10 通过）
  - `node frontend/node_modules/vitest/vitest.mjs run --root frontend src/features/chat/call/`（5/5 通过）
  - `node frontend/scripts/openapi.mjs --check`（OpenAPI TypeScript schema 同步通过）
  - `node frontend/node_modules/typescript/bin/tsc -p frontend/tsconfig.json --noEmit`（0 错误）

### 真实 Chromium 浏览器 + 回环夹具 + 刷新与重启验收
- 命令：`uv run --locked python tests/browser/run_private_call.py --visual`
- 输入说明：**模拟输入**（Chromium 内 `<canvas>.captureStream(10)` 合成可辨别纯色块测试流：摄像头 `red`、屏幕窗口 A `blue`、切换窗口 B `green`、静默变化 `amber`；麦克风使用可调增益合成振荡器测试静默与插话打断；后端为真实 `tuber_studio` 进程，Omni 网关为本仓回环夹具 `tests/browser/private_call_visual_fixture.py`）。
- 实测证据：
  - `decoded_colors`: `["red", "blue", "green", "amber"]`（夹具真实解码浏览器上传的 JPEG 字节）
  - `received_frame_count`: `7`，`clear_events_count`: `6`，`visual_triggers_count`: `1`
  - 来电在 `#settings` 页面弹出横幅，拒接落盘为 `rejected`；接听来电时零 `<video>` 元素且后端 `camera.enabled=false, screen.enabled=false`，工坊 Pets 正常挂载（无需独立桌宠进程）。
  - 覆盖摄像头单开、摄像头与屏幕同时开启（`active_visual_source="both"`）、切换共享窗口（旧轨道 `ended` + `screen_switched` 清理）、浏览器停止共享、设备断开、权限拒绝（`NotAllowedError`）后语音与宠物保持可用。
  - 静默模式下 `proactive` 触发 `response.create` 并播放配对字幕 `看到画面变化：amber。`；`quiet` 模式不主动触发。
  - **打断与播放证据**：真实声学插话（提升麦克风增益触发 AudioWorklet VAD）立即清空实时字幕与本地播放并发送 `["response.cancel", "output_audio_buffer.clear"]`；停止共享后服务端缓存帧清空（`post_stop_cached_frame: null`），注入旧 `visual_epoch` 的迟到回应被前端在播放前拦截（`stale_response_dropped: true`），再提问不复现旧画面。
  - 挂断释放全部音视频轨道并关闭 `AudioContext`；刷新页面与重启 `tuber_studio` 进程后核验持久化策略与 `final_call_state: "ended"`（`restart_verified: true`）。

## 2. 真实设备验收（待工作站人工核验）
- **状态**：未测（隔离自动化环境无物理摄像头、真实多显示器窗口选择器与真实扬声器回声链路）。
- **待测项**：真实摄像头设备拔插、系统/浏览器原生「停止共享」悬浮条、多窗口切换与真实耳机/扬声器回声消除下的插话打断。

## 3. 真实视觉理解验收（待外部 Omni 网关升级与联调）
- **状态**：未测（不把回环建连与像素解码算作模型看懂画面）。
- **依赖**：外部 `omni-avatar-api` 仓库 `feat/duplex-visual-input` 分支完成 `services/omni/duplex.py` 画面清理与元数据支持后，在真实 Omni 模型上验证：区分摄像头与屏幕内容、静默变化开口与保持安静判断、停止共享后追问不幻觉旧画面。
