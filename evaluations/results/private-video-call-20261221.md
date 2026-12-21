# 私有双向视觉通话与主动来电验收记录（2026-12-21）

分支：`feat/aqua-video-calls`

## 1. 模拟输入与隔离协议验收（已通过）

### 网关协议适配核对
- 能力协商严格依赖 `session.created.session.capabilities.supports_video_frames` 与 `supports_video_source_switch`；旧网关缺失任一能力时自动禁用摄像头与屏幕共享，保留语音通话与工坊 Pets。
- 画面帧随 `input_audio_buffer.append` 发送 `video_frames` 与组合来源生成的稳定 `video_source` 字符串（如 `v2:camera=... +screen=...`），摄像头与屏幕同时开启交替发帧时不互相取消；切换或停享时立即发送空音频清缓存包（`type: "input_audio_buffer.append"`, `audio: ""`, `format: "pcm16"`, `sample_rate_hz: 16000`, `video_frames: []`）取消旧视觉代际。
- 静默触发仅发送现有 `response.create`（`modalities: ["audio", "text"]`，不附加自造 `metadata`），完全按 `response.created` 的 `response.id` 跟踪并在停享/切换/插话打断后拦截迟到分片。
- 模拟网关夹具强制断言零自造字段（拒绝 `input_video_buffer.clear`、`video_clear`、`video_frame_meta`、`visual_epoch`、`response.metadata`）。

### 后端单元测试与架构守卫
- 命令：`uv run --locked pytest tests/agent/test_private_call.py tests/agent/test_call_world_guard.py tests/agent/test_private_playback.py tests/architecture/test_layer_boundaries.py tests/architecture/test_plugin_boundaries.py tests/architecture/test_control_plane_coverage.py tests/architecture/test_doc_guard.py`
- 覆盖行为：
  - `PrivateCallPolicy` 全部字段与 `PRIVATE_CALL_CONTROL_SPECS` 覆盖及风险分级（T2/T1/T0）。
  - 获准来电完整状态机（`ringing` / `active` / `rejected` / `missed` / `ended` / `cancelled`）、C 联系判断与 D 授权桥接、外部渠道原生通话能力门控（缺失时不拨号、不发接听链接、不跨平台追呼）。
  - 受理、送达、本人回应、挂断与事项完成分别记录，不落盘私密转写正文；授权拨号与接听默认摄像头、屏幕共享关闭。

### 前端纯逻辑、组件与契约检查
- 命令：
  - `node --test frontend/src/features/chat/call/PrivatePlayback.node.test.mjs frontend/src/features/chat/call/visualCoordinator.node.test.mjs`
  - `node frontend/node_modules/vitest/vitest.mjs run --root frontend src/features/chat/call/`
  - `node frontend/scripts/openapi.mjs --check`
  - `node frontend/node_modules/typescript/bin/tsc -p frontend/tsconfig.json --noEmit`

### 真实 Chromium 浏览器 + 协议对齐回环夹具 + 刷新与重启验收
- 命令：`uv run --locked python tests/browser/run_private_call.py --visual`
- 输入说明：**模拟输入**（Chromium `<canvas>.captureStream(10)` 合成可辨别纯色块测试流：摄像头 `red`、屏幕窗口 A `blue`、切换窗口 B `green`、静默变化 `amber`；麦克风使用可调增益合成振荡器测试静默与插话打断；后端为真实 `tuber_studio` 进程，回环夹具 `tests/browser/private_call_visual_fixture.py` 对齐真实 `duplex.py` 协议）。
- 验证项：
  - **旧版网关兼容**：未通告 `supports_video_frames`/`supports_video_source_switch` 时，摄像头与屏幕共享按钮禁用且不发任何 `video_frames`，语音与 Pets 正常。
  - **组合来源稳定代际**：摄像头（`red`）与屏幕（`blue`）同时开启交替上传时共享同一组合 `video_source` 字符串，`source_switches` 为 0；切换共享窗口（`green`）后立即发出空音频 `video_frames: []` 清缓存包并切至新 `video_source`。
  - **静默视觉触发与打断**：`proactive` 模式发送无 `metadata` 的 `response.create`，字幕对齐输出时钟显示 `看到画面变化：amber。`；声学插话（AudioWorklet VAD）立即清空字幕与本地播放并发送 `response.cancel` + `output_audio_buffer.clear`；`quiet` 模式不主动触发。
  - **停享后清理与迟到响应拦截**：浏览器停止共享、设备断开、权限拒绝均保留语音与 Pets；停享后立即发出空音频 `video_frames: []` 清空服务端缓存（`post_stop_cached_frame: null`），对已取消 `response.id` 的迟到音频与转写分片在播放前被拦截（`stale_response_dropped: true`），`protocol_violations` 为空列表。
  - **挂断、刷新与重启**：挂断释放全部音视频轨道并关闭 `AudioContext`；刷新页面与重启 `tuber_studio` 进程后持久策略与 `final_call_state: "ended"` 保持一致（`restart_verified: true`）。

## 2. 真实设备验收（待工作站人工核验）
- **状态**：未测（隔离自动化环境无物理摄像头、真实多显示器窗口选择器与真实扬声器回声链路）。

## 3. 真实视觉理解验收（待连接真实 Omni 服务联调）
- **状态**：未测（不把回环建连与像素解码算作模型看懂画面）。
