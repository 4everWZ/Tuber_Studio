# Tuber Studio

[English](README.md) · 简体中文

大肥鱼工坊是号主的自部署创作搭档。在首页和大肥鱼说要做什么，可以边聊天边让她取材，稍后打开私有成果，指定一项修改。工坊保存目标、来源、成果版本和平台回执。独立工作站通过 API 提供 Omni 推理和 Avatar。也可使用自己的角色卡、形象和音色。

![首页的大肥鱼宠物](assets/whale/talking.gif)

> “小鱼，帮我准备下场直播。看看这个视频的 P2，挑两个适合开场的片段，带上时码和出处，先别发。”

这是一条典型的工坊委托。大肥鱼可以在后台取材，你可以继续聊天，也可以换台设备再看。打开私有提纲，沿时码回看片段，判断它是否适合自己的观众。评论、私信和动态各有独立的发布权限。

## 主要功能

- **私有创作任务**可以读取指定分 P 的视频和公开出处。完成后从聊天卡查看提纲、播放已保存的取材短片，或回到旧版本核对。关页后可从另一端接续。[使用指南](docs/guides/operations.md)
- **合作偏好**保留号主原话和修订。文字、私有通话和后台编辑按用途读取；号主可到设置查看、更正或忘记一条偏好。[记忆设计](docs/specs/foundation/memory.md)
- **评论工作台**读取或导入 B 站评论，按楼查看对话、生成角色回复、编辑和审核草稿。授权提交后可查看平台回执。
- **社区运营**统一启动视频、评论、私信和动态。观看读取可用字幕和真实抽样画面，私信邀请由程序按原评论与 UID 确认。各渠道分别设置审核和发送权限。
- **角色卡**供运营、私聊与直播共用。可以新建、编辑和激活角色，保存覆盖当前卡片。私信与动态共用表情图库。
- **直播工作台**支持拖拽场景、OBS 浏览器源、语音、点歌、歌词与口型。可以先用 Mock 事件验证本地播放流程。

## 快速启动

安装 [uv](https://docs.astral.sh/uv/)，使用 Python 3.12。在仓库根目录运行以下命令。

```sh
uv sync --python 3.12
uv run python -m tuber_studio --port 8020
```

直接打开[本地工作台](http://127.0.0.1:8020)无需管理令牌。远程登录与网关接入见[部署指南](docs/guides/deployment.md)。

角色卡选择朗读音色，新装默认使用大肥鱼原声参考。固定试听播放录音自带的台词；要听新句，可在工作台输入原文并播放生成的音频。

开始运营时，在「设置 → 账号与权限」添加并验证 B 站账号，在「自主运营 → 运营设置」选择视频、评论、私信、动态及各自的审核／发送权限，再开始运营。各渠道共用一个启停入口，活动按日汇总；手动读取／导入评论、生成和审核在同一工作台完成。设置与恢复方法见[社区运营指南](docs/guides/operations.md)。

## 部署方式

Core 运行工作台与常驻 Agent，持有平台凭据、业务数据、任务和记忆。聊天、后台任务、视觉、参考朗读和配图共用一个外部 Omni 网关和普通应用凭据。私有电话使用短时浏览器票据。[API 接入契约](docs/specs/foundation/omni-deployment.md)

## 项目进度

| 方向 | 当前状态 |
| --- | --- |
| 架构与工作台 | 后端五层单向 DAG、React 19 `Aqua Studio`、P0–P2 统一控制面与 Remotion 自动制片已合入主线并通过工作站实机浏览器验收。 |
| 社区运营 | 探索／收件箱双管线及三渠道配图草稿流程已就绪；授权单支视频投稿、真实来信与多轮平台送达按[当前计划](docs/plans/current.md)验收。 |
| 直播与游戏 | 默认使用图片／GIF（OBS 已测可选 Live2D 口型与回退）；星露谷与植物大战僵尸具备离线模拟，真实平台开播、混合负载与实机闭环按当前计划推进。 |

实测证据和后续验收见[文档索引](docs/README.md)。

## 开发与贡献

`src/tuber_studio/` 包含 FastAPI 后端，`frontend/` 为独立 React 19 工作台工程。在线点歌是 `components/song_requests/` 下的可选组件。使用项目锁定环境进行开发和测试。

```sh
uv sync --locked --group dev --python 3.12
uv run --locked python tools/ci/check_style.py
uv run --locked pytest tests/operations/test_comments.py
pnpm --dir frontend test
```

按改动范围运行对应流程的测试。使用指南、技术规范、架构决策与当前计划见[文档索引](docs/README.md)。

## 致谢

随附第三方材料的条款见 [Codex 声明](third_party/openai-codex/NOTICE)。

工坊自有代码和文档采用 [MIT 协议](LICENSE)。第三方代码、角色形象和声音各自沿用原许可。

内置大肥鱼形象源于 YunYueSama 的作品。来源、许可与修改见[形象说明](third_party/whale-avatar/UPSTREAM.md)、[素材清单](assets/whale/manifest.json)和[音色配置](config/voices.json)。
