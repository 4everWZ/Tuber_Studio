# 项目文档

## 从任务找入口

改动涉及哪些技能、主 Agent 如何复核、CI 会检查什么，见[文档校验与交付复核](guides/documentation.md)。

| 现在要做什么 | 先读 | 再核对 |
| --- | --- | --- |
| 接手工作站或判断是否卡住 | [交接与第一轮检查](handoff.md) | [真实运营巡检](../.agents/skills/tuber-operations-audit/SKILL.md) · [切换与恢复](../.agents/skills/tuber-workstation-release/SKILL.md) |
| 继续开发或核对剩余工作 | [当前计划](plans/current.md) · [游戏实机计划](plans/game-livestream.md) | [产品范围与规范归属](specs/tuber-studio.md) · [工程约定](../AGENTS.md) |
| 接入新能力或开关 | [分层架构](specs/foundation/architecture.md) · [插件接入](../.agents/skills/tuber-plugin-development/SKILL.md) | [控制面](../.agents/skills/tuber-control-plane/SKILL.md) · [社交隔离回放](../.agents/skills/tuber-social-replay/SKILL.md) |

## 近期验收证据

- [Aqua 公开分享、搭档识别与四组人格对照](../evaluations/results/20261222-aqua-expression-abcd.md)
- [B 站公开互动时段、自动发布与临时风控](../evaluations/results/20261222-comment-window.md)
- [同账号手动评论接续与自主运营恢复](../evaluations/results/20261222-account-comments.md)
- [每日作息、按需推理、双向提及、互动与尾鳍对照](../evaluations/results/20261222-aqua-window.md)
- [Aqua 评论、长聊与动态的工作站对照](../evaluations/results/20261221-aqua-editorial-ab.md)
- [工作站双仓部署、评论漏接和动态文风实测](../evaluations/results/20261221-workstation-aqua.md)

- [互动分寸、主动联系、通话和直播的联验](../evaluations/results/20261221-aqua-interaction.md) · [动态来源与积累](../evaluations/results/20261221-dynamic-intent-replay.md) · [通话浏览器验收](../evaluations/results/private-video-call-20261221.md)

- 运营与回执 · [带图主评、探索与预览](../evaluations/results/20261221-receipt-recovery.md) · [旧私信、故障信与互动判断](../evaluations/results/20261220-agent-release.md) · [动态选题回放](../evaluations/results/20261220-dynamic-editorial-replay.md)
- 角色与渠道 · [角色卡授权编辑](../evaluations/results/20261219-resource-editing.md) · [表情包整理](../evaluations/results/20261219-meme-curation.md) · [QQ 与微信宿主](../evaluations/results/20261219-social-host.md) · [语音测试范围](../evaluations/results/20261219-voice-workstation.md)
- 工作台与创作 · [首次加载](../evaluations/results/20261220-workbench-loading.md) · [三维家园](../evaluations/results/20261220-home-workstation.md) · [家园浏览器验收](../evaluations/results/home-edge-20261220.md) · [录播空间](../evaluations/results/20261218-replay-space.md) · [Code to Video](../evaluations/results/20261218-code-to-video.md)
- 运行成本与恢复 · [推理与用量](../evaluations/results/20261219-optimized-gateway-operations.md) · [30 天合成负载](../evaluations/results/20261220-history-capacity.md) · [快照清理与轮转](../evaluations/results/20261219-backup-rotation.md)

## 使用指南

- [业务部署、服务连接与数据恢复](guides/deployment.md)
- [对话、视频、评论、私信与动态](guides/operations.md)
- [长期目标、来信与评论跟踪](guides/goal-event-tracking.md) · [交办并接管公开网页阅读](guides/private-browser.md)
- [私有语音电话与直播演出](guides/private-avatar-call.md) · [在工作台交办选定回复](guides/selected-replies.md)
- [角色卡、音色与形象](guides/characters.md) · [LoRA 视觉适配器](guides/lora-adapters.md)
- [角色历史原始语料](../data/whale-persona/README.md) · [大肥鱼形象署名](../third_party/whale-avatar/UPSTREAM.md) · [录音来源与许可](../config/voices.json)
- 直播 · [工作台与点歌](guides/live/workbench.md) · [可选 Live2D](guides/live/avatar.md)

## 产品与技术规范

[产品与系统契约](specs/tuber-studio.md)说明各领域的职责，以下按问题定位。

| 领域 | 规范 |
| --- | --- |
| 架构与接入 | [工程边界](specs/foundation/architecture.md) · [控制面](specs/foundation/control-plane.md) · [跨主机与数据](specs/foundation/distributed-runtime.md) · [桌面状态观察](specs/desktop-perception.md) |
| 角色与 Agent | [常驻任务](specs/foundation/agent-runtime.md) · [角色和运行数据](specs/foundation/runtime-and-characters.md) · [记忆与关系](specs/foundation/memory.md) · [上下文与压缩](specs/foundation/context-and-compaction.md) · [互动家园](specs/foundation/interactive-home.md) |
| 推理与存储 | [模型与声音](specs/foundation/models-and-audio.md) · [Omni 接入](specs/foundation/omni-deployment.md) · [历史归档](specs/foundation/history-storage.md) · [备份轮转](specs/foundation/backup-rotation.md) |
| 社区运营 | [自主浏览](specs/operations/autonomous-browsing.md) · [社交判断](specs/operations/social-interactions.md) · [评论](specs/operations/comment-operations.md) · [私信](specs/operations/private-messages.md) · [QQ 与微信](specs/operations/social-transports.md) · [任务续跑与回执](specs/operations/operation-continuations.md) |
| 创作与投稿 | [动态](specs/operations/dynamic-operations.md) · [共享选题与长图文](specs/operations/articles.md) · [制片与投稿](specs/operations/video-production.md) · [表情包](specs/operations/memes.md) · [生成配图](specs/operations/generated-images.md) |
| 直播与游戏 | [演出与播放](specs/live/live-and-media.md) · [游戏模拟与实机](specs/live/game-livestream.md) |

## 架构决策

- [全仓分层重构与双管线演进决策](design/2026-11-22-layered-architecture-design.md)

## 历史实测记录

以下记录保留当时的版本和测试条件。查找其他样本可浏览[验收目录](../evaluations/results/)。

- [全仓分层重构与阶段二运营双管线 M0–M5 总验收](../evaluations/results/20261122-layered-refactor-dual-pipeline-acceptance.md) · [工作站阶段四统一切换验收](../evaluations/results/20261123-stage4-workstation-cutover.md)
- [27B 工作站全面回归实测](../evaluations/results/27b-overhaul-workstation-20261129.md) · [B 站评论指纹与出口代理 A/B 实测](../evaluations/results/avalon-fingerprint-egress-ab-20261129.md)
- [工作站正式 IP 入口](../evaluations/results/workstation-studio-ip-20261119.md) · [业务库迁移](../evaluations/results/workstation-business-cutover-20261119.md) · [工作站至桌面的媒体传输](../evaluations/results/workstation-whep-ip-20261119.md)
- [获选 Q 与 mature 成图绑定](../evaluations/results/approved-oc-rigs-20261119.md) · [原稿工作站实测](../evaluations/results/inochi-whep-master-rigs-20261119.md) · [真实 Omni 私有通话回归](../evaluations/results/private-rig-omni-voice-20261119.md)
- [三渠道配图与正式入口](../evaluations/results/operations-images-three-channels.md) · [后台生成与参考图](../evaluations/results/operations-artwork-20261119.md)
- [跨端记忆](../evaluations/results/owner-memory-20261119.md) · [按当时的选材理由回看原稿](../evaluations/results/private-task-history-20261119.md) · [P2 归档场 r6 结案](../evaluations/results/creative-memory-p2-20261119.md)
- [工作站参考朗读与播放器回执](../evaluations/results/omni-reference-reading-20261119.md) · [OBS 口型与 GIF 回退](../evaluations/results/live2d-community-obs-20261111.json)

## 历史归档

按原项目阶段查实现、复现步骤和当时的评估。

- 设备与语音 · [Jetson 本地语音](https://github.com/4everWZ/Tuber_Studio/tree/archive/jetson-local-speech) · [分布式 Gemma](https://github.com/4everWZ/Tuber_Studio/tree/archive/distributed-gemma)
- 角色与训练 · [MiniCPM 角色实验](https://github.com/4everWZ/Tuber_Studio/tree/archive/minicpm-grounded-oc) · [大肥鱼动漫角色训练](https://github.com/4everWZ/Tuber_Studio/tree/archive/dafeiyu-anime-training)
- 主线演进 · [Omni 接入前的 9B 版本](https://github.com/4everWZ/Tuber_Studio/tree/archive/pre-omni-9b) · [创作 Agent 改版前](https://github.com/4everWZ/Tuber_Studio/tree/archive/pre-creative-agent)

## 关联仓库

- [AquaAvatar](https://github.com/4everWZ/AquaAvatar)（Windows 桌宠与共享 2.5D 角色引擎） · [omni-avatar-api](https://github.com/4everWZ/omni-avatar-api)（独立多模态推理与生图网关）
