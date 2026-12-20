<div align="center">

# Tuber Studio

**大肥鱼工坊：面向创作者的自部署 AI 创作搭档与虚拟直播工作台（Aqua / 大肥鱼）——四支柱元认知 Agent、自主运营、Remotion 制片、OBS 直播舞台与内嵌 Aqua 桌宠（`0.3.0`）。**

[English](README.md) · 简体中文

[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?style=flat-square&logo=python&logoColor=fff)](pyproject.toml)
[![FastAPI](https://img.shields.io/badge/FastAPI-L0--L4_DAG-009688?style=flat-square&logo=fastapi&logoColor=fff)](docs/specs/foundation/architecture.md)
[![React 19](https://img.shields.io/badge/React-19_工作台-149ECA?style=flat-square&logo=react&logoColor=fff)](frontend/package.json)
[![Remotion](https://img.shields.io/badge/Remotion-横竖屏自动制片-0B84F3?style=flat-square)](docs/specs/operations/video-production.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow?style=flat-square)](LICENSE)

![首页的大肥鱼宠物](assets/whale/talking.gif)

[文档索引](docs/README.md) · [工作站交接](docs/handoff.md) · [部署指南](docs/guides/deployment.md) · [架构规范](docs/specs/foundation/architecture.md)

</div>

---

**大肥鱼工坊（Tuber Studio）**是号主与 **Aqua**共同使用的自部署创作搭档。在首页告诉她要调研的内容，你可以一边聊天一边让她去后台看视频、查出处，稍后在任意设备上打开带时码的私有提纲，指定需要微调的地方。工坊独占持有目标、来源、成品版本、记忆、授权与平台回执；独立工作站网关通过标准 API 提供长上下文推理、全双工语音与生图能力。你也完全可以替换自己的角色卡、形象和音色。

> “小鱼，帮我准备下场直播。看看这个视频的 P2，挑两个适合开场的片段，带上时码和出处，先别发。”

## 主要能力

- **四支柱情境元认知 + 可选视觉自锚点**：通过 [self_model.py](src/tuber_studio/persona/self_model.py) 清晰区分自己、对话者、运营账号与外部作品边界，并支持按开关在对话基座前缀中缓存注入 `224 px` OC 参考立绘（`visual_self_anchor_enabled`），避免幻觉编造自身形态与穿搭。
- **Everything Plugin 与 T0/T1/T2 控制面**通过[协议与注册表](docs/specs/foundation/architecture.md)对接扩展能力，在[统一装配入口](src/tuber_studio/app/plugin_wiring.py)注册。单个插件故障独立降级，Chat、工作台和排班共用配置与授权。
- **私有创作任务与可追溯偏好**：支持读取指定分 P 视频与公开网页出处，保存带时码短片供异地核对；号主原话沉淀的长期偏好可按作用域查看、修改与随时遗忘。[运营指南](docs/guides/operations.md) · [记忆设计](docs/specs/foundation/memory.md)
- **双管线社区运营（`discovery` / `inbox`）**：统一协调 B 站视频探索、评论楼对话、私信邀请确认与动态草稿，`VisualDirector` 按渠道选择图库或生图；所有平台写入均受独立审核与发送开关约束并保留完整回执。
- **Remotion 自动制片与 OBS 直播工作台**：支持 16:9 / 9:16 插件化视频模板、OBS 浏览器源舞台、参考音色朗读、点歌歌词口型、私有全双工语音电话，以及随工坊前端内嵌的 **Aqua 共享桌宠（`0.3.0`）**（支持浏览器自选本机 `aqua-sprite-pack`）。

## 系统架构

```mermaid
flowchart LR
    UI["浏览器 / OBS（Aqua Studio React 19）<br/>内嵌 Aqua 桌宠 0.3.0 · 直播舞台"] <--> Core["tuber-core（FastAPI L0–L4）<br/>元认知 Agent · 控制面 · SQLite 业务库"]
    Core <--> Reader["reading-worker<br/>受控离线阅读浏览器"]
    Core <-- "OpenAI 兼容 / Realtime WS / Images" --> Omni["omni-avatar-api<br/>LLM (TP=2) · CPU 双工 · TTS · ASR · Klein + LoRA"]
```

## Aqua 生态仓库矩阵

| 仓库 | 定位 | 运行载体 |
|---|---|---|
| [**Tuber_Studio**](https://github.com/4everWZ/Tuber_Studio) | 自部署 AI 创作搭档与虚拟直播工作台（Agent、社区运营、OBS 舞台、Remotion 制片与内嵌桌宠） | Linux / Windows 工作站与浏览器 |
| [**AquaAvatar**](https://github.com/4everWZ/AquaAvatar) | 独立 Windows Tauri 2 多桌宠宿主、WebGL 2.5D 共享引擎（`0.3.0`）、Blender/WebP 管线与 Jetson 32K 聊天 | Windows 11 + Jetson Orin Nano 8GB |
| [**omni-avatar-api**](https://github.com/4everWZ/omni-avatar-api) | 自部署多模态推理网关（双卡 `TP=2` Qwen4-35B-A3B 262K、纯 CPU 全双工、Qwen3-TTS、faster-whisper、FLUX.2-klein + LoRA） | 双 RTX 3090 Linux 工作站 |

## 快速启动

安装 [uv](https://docs.astral.sh/uv/)（Python 3.12），若需本地构建前端另需 Node 24 与 `pnpm@10.28.1`。在仓库根目录运行：

```sh
uv sync --python 3.12
pnpm --dir frontend install --frozen-lockfile --ignore-scripts
pnpm --dir frontend run build
uv run python -m tuber_studio --port 8020
```

直接打开[本地工作台](http://127.0.0.1:8020)无需管理令牌。工作站 HTTPS 部署、Compose 编排与远程登录见[部署指南](docs/guides/deployment.md)和[Deploy Compose](deploy/omni/README.md)。

开启 B 站运营前，在「设置 → 账号与权限」绑定并核验账号，并在运营设置分别勾选视频、评论、私信、动态的审核与发送权限；在「设置 → 角色与形象」可开启内嵌 Aqua 桌宠，并通过 **角色包 → 选择角色包目录** 挂载本机合规素材包。详见[社区运营指南](docs/guides/operations.md)。

## 部署架构

`tuber-core` 运行工作台与常驻 Agent 并独占持久化 SQLite，统一连接外部 Omni 网关获取文字对话、后台 Responses、视觉看帧、参考音色朗读与生图服务，私有通话通过短时浏览器票据直连实时网关。[API 接入契约](docs/specs/foundation/omni-deployment.md)

## 项目进度

| 方向 | 当前状态 |
| --- | --- |
| 架构与工作台 | React 19 工作台与 L0–L4 后端共用 [T0–T2 控制面](docs/specs/foundation/control-plane.md)。[桌面观察](docs/specs/desktop-perception.md)与[内嵌 Pets](docs/guides/private-avatar-call.md)分别管理权限。 |
| 社区运营 | 探索与收件可独立推进，[待核对提交](docs/specs/operations/comment-operations.md)保留原目标防重。[QQ 与微信](docs/specs/operations/social-transports.md)仍需账号实测。 |
| 创作与投稿 | [长图文](docs/specs/operations/articles.md)与[视频](docs/specs/operations/video-production.md)均支持起稿和审核，各自管理投稿授权。平台实测见[待验收项](docs/plans/current.md)。 |
| 直播与游戏 | 默认使用图片／GIF（OBS 已测可选 Live2D 口型与回退）；星露谷与植物大战僵尸具备离线模拟，真实平台开播、混合负载与实机闭环按当前计划推进。 |

完整规范、测试结论与当前工作站交接状态见[文档索引](docs/README.md)与[工作站交接](docs/handoff.md)。

## 开发与校验

`src/tuber_studio/` 为 FastAPI 后端，`frontend/` 为 React 19 工作台，`components/song_requests/` 为可选点歌组件。提交前使用锁定环境执行校验：

```sh
uv sync --locked --group dev --python 3.12
uv run --locked python tools/ci/export_openapi.py --check
uv run --locked python tools/ci/check_style.py
uv run --locked pytest -q
pnpm --dir frontend test
```

完整 CI 与脱敏检查（`tools/check_release_privacy.py`）说明见[部署指南](docs/guides/deployment.md#提交前检查)。

## 致谢

随附第三方材料的条款见 [Codex 声明](third_party/openai-codex/NOTICE)。

工坊自有代码和文档采用 [MIT 协议](LICENSE)。第三方代码、角色形象和声音各自沿用原许可。

默认六种 GIF 从 [YunYueSama 的图集](https://github.com/YunYueSama/codex-deepseek-pet)裁帧、缩放并重新编码。具体来源和修改见[形象说明](third_party/whale-avatar/UPSTREAM.md)与[素材清单](assets/whale/manifest.json)。[可选 Live2D 模型](assets/whale/community-live2d.json)和[录音](config/voices.json)分别按各自的来源记录条款。

## 大肥鱼的形象与署名

我们认为，仅凭“确立了角色的视觉基础”就要求所有相似作品沿用非商业或相同方式共享条款，缺乏依据。蓝色渐变长发、鲸鳍耳、深蓝白色女仆装等共同特征，本身不能证明使用了某一幅画。判断许可义务时，我们逐项核对实际使用的作品、来源、修改和许可，保留适用的署名与声明。

按美国版权局的说明，[角色的一般构想与具体表达有别](https://www.copyright.gov/comp3/chap900/ch900-visual-art.pdf#page=27)。具体造型的原创表达可能受保护。对于 [AI 辅助创作](https://www.copyright.gov/newsnet/2025/1060.html)，单靠提示词通常不足以确立对生成部分的人类作者身份。人类创作的表达、独创性的编排或修改可单独受到保护。
