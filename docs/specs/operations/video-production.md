# 自动制片与视频投稿契约

## 验收现状

已实现 6 阶段 Remotion + Code-as-Video 制片管线、`VideoPluginHub` 全域插件化架构（`VideoTemplatePlugin` / `VideoMediaSlotPlugin` / `VideoAudioPackPlugin`，`16:9` 与 `9:16` 竖屏支持）、`Audio-First` 节拍包络、工作台 `#videos` 上传／选题／Contact Sheet 预览及投稿幂等账本，并完成实模 1080p MP4 出片、ASR 回读与浏览器端验收。B 站正式授权单支 `biliup` 投稿 Stage 3 实测仍待按[当前计划](../../plans/current.md)验证。

## 1. 目标与系统边界

本规范定义工坊自动化视频创作与投稿流水线。整体沿用工坊「核心持有状态与授权、推理与媒体服务解耦」原则：

- **频道分流与工坊控制面（`core/editorial.py` + `L3/L4`）：** 区分 `comment`（单视频 1–3 句短评）、`dynamic`（单点心情/轻量随想/成片预告）与 `video`（多镜叙事弧与高视觉信息增益成片，如 LoRA 微调前后对比、看片盘点、开源项目架构与 UI 演示、深度科普），持有选题来源、剧本与分镜 JSON、视频渲染作业状态机、发布模式开关（人工预览审阅 vs 自动投稿）、幂等投稿意图与平台回执。
- **推理与配音（外部 Omni 网关）：** `/llm/v1/responses`（`llm-default`）支持 Two-Stage Director（Stage A 章节大纲 -> Stage B 逐章分镜）输出结构化 Remotion JSON；`POST /v1/audio/speech` 负责生成高质量口播 WAV。
- **独立渲染工作器（Remotion）：** 通过受控本地子进程或专用构建镜像运行 `remotion render`，由 `remotion-studio/` 声明式模板清单（`src/templates/manifest.json`）与组件注册表（`src/templates/registry.ts`）按帧驱动渲染，支持 `1920x1080`（`16:9`）与 `1080x1920`（`9:16` 竖屏）画幅。
- **投稿执行（Web API / `biliup` CLI）：** 作为 `infra/platforms/bilibili` 下的独立受控适配器调用，按单次凭据生命周期复用工作站本地已登录 B 站凭据，仅在状态机完成终态核验后写入平台回执。

## 2. 六阶段流水线与电影级分镜架构

```text
[1. 选题分流与公开深度调研]  ──► assess_editorial_channel + remotion_research.py
        │  (watched_video / public_incident / GitHub 仓库深度抓取 / allowlist 工坊文档 / 本地 UI 截图)
        ▼
[2. Two-Stage Director 剧本策划]  ──► remotion_planner.py (Stage A 章节大纲 -> Stage B 逐镜填充)
        │                              6 种视频模式 × 3 档时长预设 × 12 种插件模板（16:9 / 9:16）
        ▼
[3. 参考音色 TTS、音量包络与音效套件]  ──► /v1/audio/speech + remotion_audio_qc.py + VideoAudioPackPlugin
        │                                     生成 narration.wav, audioEnvelope[], bgm.wav, 5 路 SFX, SRT/VTT
        ▼
[4. Code-as-Video 多镜动效渲染]
        └─► Remotion Studio (`dark_tech` / `aqua_light` / `cinema`, `registry.ts`, 虚拟运镜, 转场层, 节拍步进 reveal_step)
            + 媒体槽位插件 `VisualDirectorMediaSlotPlugin` + 浮动去框 `AquaOverlay` & 自适应 `SubtitleBar`
        │
        ▼
[5. FFmpeg 混音、Contact Sheet 与 VLM 审片]  ──► loudnorm 归一化 + 响度/时长质检 + contact_sheet.png + 可选 VLM 评审
        │
        ▼
[6. 审核/自动投稿分支 (preview_review vs auto_publish)]
        ├─ preview_review: 停留在「视频稿件队列」，等待工作台人工预览后确认发布
        └─ auto_publish:   仅在来源全公开、质检通过且无风控冷却时触发幂等投稿
```

### 2.1 结构化剧本与分镜契约（Code-as-Video Props）

模型仅生成受 Strict Schema 约束的**场景数组**与口播文本，不直接写任意可执行脚本或 shell 命令：

| 字段 | 说明 |
| --- | --- |
| `title` / `summary` / `tags` | 投稿标题（<=80 字）、简介（附公开来源 URL）、分区与标签。 |
| `video_mode` / `duration_preset` | 6 种创作模式（`commentary` / `daily_vlog` / `watched_roundup` / `project_showcase` / `explainer` / `self_intro`）、3 档时长预设（`short` 4–6 镜 / `standard` 8–12 镜 / `deep_dive` 12–18 镜）与画幅预设（`ASPECT_PRESETS`：`landscape_1080p`、`landscape_720p`、`portrait_9_16_1080p` `1080x1920`）。 |
| `scenes[]` | 有序场景列表（支持 1–24 镜），每项指定由 `VideoPluginHub` 注册的模板（10 个内置模板：`TitleCard`、`CodeWalkthrough`、`ChartCompare`、`MemeCutaway`、`QuoteSpotlight`、`TimelineSummary`、`ChapterBumper`、`ArchitectureFlow`、`UIShowcase`、`KineticStatement`，以及展示插件模板 `SocialThreadCard`、`UpdateSpotlight`，或运行期动态注册的 `VideoTemplatePlugin`），以及 `chapter_title`、`theme`（`dark_tech` / `aqua_light` / `cinema`）、`transition`、`camera_motion`、`avatar_layout`。 |
| `scenes[].visual_props` | 支持扩展结构：`chapter_number`、`stat_callout`、`diagram_nodes[]`、`diagram_edges[]`、`code_steps[]`、`ui_focus_regions[]`、展示插件字段（`thread_items[]`、`before_after`、`spotlight_points[]`、`extra_props`）、上传图片 `uploaded_image_file` 与上传短视频片段 `uploaded_video_file`（每任务最多 12 份上传媒体，图片 `<=8MB`，`.mp4`/`.webm` `<=30MB`）。 |
| `scenes[].lines[]` | 口播台词（每镜最多 16 句），含 `avatar_cue`、`emphasis[]`、`reveal_step`、`visual_focus` 与逐句音效 `sfx`（`none` / `pop` / `whoosh` / `chime` / `chapter_hit`）。 |
| `sources[]` | 引用的公开来源标识（含 `observation` 公开非虚构观察记录、`brief_text` 最多 30000 字、`reference_urls` 最多 6 条与 `include_workspace_docs` 白名单仓库文档）；所有扩展视觉字段（含插件自定义字段、节点、代码步进、标注与焦点区）均经过 `assert_public_video_sources` 隔离校验，严禁引用 `owner` 记忆、凭据或 `dm_inbox` 私聊原文。 |

### 2.2 Audio-First 节拍同步、包络闪避与视觉质检

1. **Audio-First 对齐与包络提取：** 逐句调用 TTS 合成 WAV，读取实测帧数并填充气口停顿；随后通过 `extract_audio_envelope` 计算逐帧平滑语音包络 `audioEnvelope[]`，在 Remotion 中驱动 BGM 自动闪避（说话时压低至 `~0.07`，停顿/章节过门升至 `~0.22`）与浮动 `AquaOverlay` 声纹光环。
2. **多音效与 BGM 套件：** `prepare_bgm_and_sfx_kit` 优先通过 `VideoPluginHub.audio_packs`（如 `FilesystemAudioPackPlugin` 读取 `assets/bgm/<pack_id>/pack.json` 并经符号链接校验）加载自定义套件，缺失或未配置时复用 `assets/bgm/*.wav` 或合成 Lo-fi 和弦铺底与 5 路短音效（`transition`、`whoosh`、`pop`、`chime`、`chapter_hit`）。
3. **媒体槽位与 Contact Sheet / VLM 审片：** 工程生成阶段通过 `VideoPluginHub.media_slots`（如 `VisualDirectorMediaSlotPlugin` 以 `video_asset` 渠道生成 `1344x768` / `768x1344` 封面或 B-roll，并在未启用生图或后端不可用时无阻塞跳过）；渲染后处理阶段调用 `extract_scene_contact_sheet` 为每个分镜截取 45% 位置代表帧并拼合 `contact_sheet.png`（通过 `/api/v1/operations/videos/{job_id}/media/contact_sheet` 提供预览），支持触发非阻塞 `POST /api/v1/operations/videos/{job_id}/visual-review` 检查版式与单调性风险。

### 2.3 工作台辅助接口与本地 UI 截屏

- `POST /api/v1/operations/videos/pitch-ideas`：结合已看视频、公开记忆与输入提示，产出跨 `video` / `dynamic` 渠道的选题建议（`VideoIdeaPitch[]`）。
- `POST /api/v1/operations/videos/{job_id}/capture-ui`：仅限本机回环地址（`127.0.0.1` / `localhost`）的 Playwright Chromium 1920x1080 截屏，直接存入任务的 `public/uploads/` 供 `UIShowcase` 聚焦高亮。
- `POST /api/v1/operations/videos/{job_id}/uploads`：支持上传公开参考图片（PNG/JPEG/WebP）与 `.mp4`/`.webm` 录屏片段（Magic-byte 校验，`<=30MB`），并在生成工程时自动绑定未手动指定的视频片段。

### 2.4 运营时段复盘

自然收尾冻结截至运营结束时的七天公开记录，并单独标出触发收尾的本轮活动。角色从实际观看内容、互动回执和待审选题中挑具体片段，为动态和视频写一份共同的剪辑稿。画面有片名、作者、原话或阅读证据与出处，待审选题保留待审状态。投稿简介用角色自己的话介绍本片，投稿标签包含「大肥鱼」与「deepseek」。自动与手动制作均沿用现有配音、时间轴、渲染和投稿入口。同一账号、角色与定时任务键重复准备时复用已有稿件，并保留第一次冻结的事实、剪辑稿与之后的人工修订。

数据图显示传入原值。零值没有柱形，负值从零基线向左延伸，不同单位仅列原值。普通策划降级时可用文字呈现来源已有的观察点。渲染节点使用安装在本地的 Remotion CLI，生成工程带有模板组件、锁文件和素材目录，可在仓库依赖版本下编辑与重渲。干跑可用于工程预检，取得实际成片后才能投稿。[Remotion 命令文档](https://www.remotion.dev/docs/cli/render) · [Mux 的数据视频实例](https://www.mux.com/blog/visualize-mux-data-with-remotion)

## 3. 凭据复用与发布控制开关

### 3.1 凭据隔离（不落仓库、不进提示词）

- 沿用本地秘密存储中的 B 站登录凭据（`SESSDATA`、`bili_jct`、`DedeUserID`），优先走原生 Web 投稿接口；调用 `biliup` CLI 时仅在受限临时目录现生成一次性 `cookies.json`（权限 `0600`）并在 `finally` 中立即清理，日志严格脱敏。

### 3.2 发布模式与幂等回执

- 策略开关 `video_production.publish_mode` 默认 `preview_review`。模型工具只能把成片排入审核。号主明确确认或服务端视频发布窗口授权后，复核公开来源、成片质检、真实登录 UID 及角色绑定，再进入提交。定时授权由服务端提供，窗口可在常规运营停止后独立生效，仍核对急停、验收模式、账号写入额度及平台冷却。
- Web 上传分片完成后，写入账本和 `publishing` 状态在同一事务内预约一次 `add/v3` 提交。`canonical_intent("bilibili", "video_publish", content_hash, character_id)` 按账号和成片去重。明确拒绝可经人工确认重投。提交结果不确定时置为 `publish_uncertain`，回查原提交，保留禁止重复投稿的状态。
- 正确的 BV 或 AV 回执将本地任务置为 `published`，`platform_state=submitted` 表示创作中心已受理。`POST /api/v1/operations/videos/{job_id}/publish/recheck` 只读核对原编号与作者，确认匿名可见后才记录 `public_visible` 和公开地址。

## 4. 模块布局与验收入口

- `POST /api/v1/agent/digest/{day_key}/promote-video`：将日报中的公开非虚构 `ObservationItem` 转为带 `"observation"` `PublicSourceRef` 的结构化制片简报（严格拒绝 `scope="owner"` 或 `fictional=True`）。
- **L0 频道分流与视频插件契约：** `src/tuber_studio/core/editorial.py`、`src/tuber_studio/core/video_plugins.py`
- **L3 技能模块化拆分与插件中心：**
  - `src/tuber_studio/agent/skills/video_plugins/`（`hub.py`、`builtin_templates.py`、`showcase/{social_thread,update_spotlight,visual_director_slot,audio_packs}.py`）
  - `src/tuber_studio/agent/skills/remotion_assets.py`（严格 Schema、素材暂存、上传校验、公共文本隔离收集）
  - `src/tuber_studio/agent/skills/remotion_research.py`（GitHub 深度抓取、白名单仓库文档、回环 UI 截屏）
  - `src/tuber_studio/agent/skills/remotion_planner.py`（Two-Stage Director、6 模式电影级兜底、选题 Pitch、场景默认值规范化）
  - `src/tuber_studio/agent/skills/remotion_audio_qc.py`（逐帧包络、Lo-fi BGM + 5 路 SFX 套件、Contact Sheet、可选 VLM 审片）
  - `src/tuber_studio/agent/skills/remotion_video.py`（状态机编排与 `TaskRuntime` 工具注册）
  - `src/tuber_studio/agent/skills/remotion_publication.py`（投稿授权、幂等事务与回执核对）
- **L4 HTTP 路由：** `src/tuber_studio/app/routes/video_production.py`（`/api/v1/operations/videos/*`）、`src/tuber_studio/app/routes/observations.py`（`/api/v1/agent/digest/{day_key}/promote-video`）
- **回归测试：** `tests/agent/test_video_plugins.py`、`tests/agent/test_remotion_cinematic_pipeline.py`、`tests/agent/test_heartbeat_and_remotion.py`、`tests/agent/test_video_rich_inputs.py`、`tests/agent/test_remotion_dynamic_memes.py`、`tests/app/test_video_production_routes.py`、`tests/architecture/test_layer_boundaries.py`、`tests/architecture/test_plugin_boundaries.py`
