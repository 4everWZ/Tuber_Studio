# Tuber Studio 仓库工作约定

本仓库交付号主与大肥鱼共同使用的创作工坊。工坊持有角色、记忆、任务、作品、授权和回执，推理通过同一外部 Omni 网关接入。服务方管理模型、资源调度和 Avatar 媒体。[文档索引](docs/README.md)

## 改业务时保留的边界

- 自主运营共用一个调度器。批次、视频观看、视频主评、评论游标和私信各自保存进度。候选和观看按 BV 合并，主评按账号、角色、BV 和话题去重，楼内回复按目标评论去重。同题补充核验原回执和新证据后续原楼，独立新题才可另发主评。历史依据不明或仍在提交时先核对。回访先检查新增，再沿保存的游标往下翻。
- 每账号单轮推进，直接互动按等待时间优先。后台可执行时，两次直接互动的模型调用后让给后台一步。同楼和同一私信会话有序，独立任务按网关调用配额并发。观看计数与发布计数以数据库事务和回执为准。用户填写的 `0` 表示不限，适用于已定义支持不限的额度。资源控制放在实际调用、并发和超时上，自动批次保持无隐藏累计上限。
- 程序按真实 UID、作者、父评和提及关系认人。公开回应模型只拿公开行动。对本账号的明确私聊邀请由程序绑定原话和收件人后入队，条件约定等到实际结果。来信按同一会话合并，核对号主已回复的来源。提交结果不确定时核对原回执，同一次发送只结算一次。
- 只有平台确认送达的正文或播放器确认播完的台词进入「我说过」的历史。未发稿、拒绝稿和私聊保留各自的作用域。公开动态讲清一件事的起因和后续，互动来源跟随草稿保留原评论或链接。清理运行库前盘点记录并备份，保留已发送回执、待核对提交、原来源、观看和评论进度。
- 观看取可用字幕和真实帧，保留分 P、时码和来源。日常取帧走当前视觉 Provider，部署压测独立进行。画面失败时有字幕则继续，并在该条详情记录原因。补读和续跑优先复用已读材料、工具结果与已校验候选。
- 每项可由号主管理的业务能力在 UI 和 Chat 提供同等粒度的读取、修改和结果核对。两个入口调用同一领域服务，复用权限、风险分级、校验和审计。验收从任一端修改后在另一端读回，覆盖重启、撤权和临时设置到期。渠道只声明自身支持的能力。
- 新增或修改业务开关、配额、预设、场次或排班配置时，必须在所属域的 control_specs.py 声明 ControlFieldSpec（含 T0/T1/T2 风险分级、支持的作用域与 Pydantic 绑定），禁止在 Chat Router、路由层或前端私自维护分散字段表；支持临时生效的配置须接入对应域的 overrides 与 schedules 生命周期清理，自动发布/凭据/登录/清库固定标 T2 并经架构覆盖守卫测试校验。

## 领域优先、协议化模块架构（Everything Plugin）

- 领域服务持有权威状态、业务规则和回执；Chat、UI、调度器与授权渠道共享领域契约。协议和注册表用于独立替换、启停或扩展的能力边界，域内算法和辅助函数保持普通模块。遵循[架构规范](docs/specs/foundation/architecture.md#六everything-plugin-协议注册与面向协议去耦合)。

- 所有可扩展能力必须通过 L0 `core/plugins.py`（`PluginMeta` / `PluginRegistry` / `PluginHub`）声明协议与元数据并注册到对应扩展域：
  - `channel`（含 `ChannelPlugin` 与 `VisualChannelProfile`，保证后续 QQ / 微信等渠道零核心改造即可插拔接入）
  - `observation`（常驻/异步观察插件）
  - `meme_source`（Pull / Push 表情与素材来源）
  - `image_backend`（配图与生图后端）
  - `video_template` / `video_media_slot` / `video_audio_pack`（视频模板、媒体槽位与音轨包）
  - `skill`（Agent 技能插件）
  - `live`（直播互动能力与游戏插件）
- 核心编排器（`heartbeat`、`chat`、`dynamics`、`operation_images`、`VisualDirector`、`harvester/kernel`、`remotion_planner`/`remotion_video`、`live/session`）严禁按具体平台、渠道、角色卡、基座模型、LoRA、视频模板或素材源 ID 编写硬编码分支，也严禁直接导入具体插件实现子模块（仅允许依赖协议、Registry 或 Hub）；具体插件仅在 `app/plugin_wiring.py` 或 `register_builtin_*` 装配入口完成注册组装。
- 全仓 `L0`–`L4`（含 `L2`）禁止新增超过 1,000 行的上帝文件；触及既有超限历史模块（如 `meme_harvester.py`）时必须先拆分再扩展。
- 改动扩展边界时，对实际装配后的消费者复测实现替换、停用和故障降级以及健康状态或领域回执；用该边界已有的运行时回归作为验收入口，静态分层检查和行数守卫作为补充。
- 所有插件执行必须做单插件故障隔离（通过 `run_isolated` 包装，异常降级为 `degraded` 健康状态，禁止单插件故障拖垮主链路或同轮其它插件）；`omni-avatar-api` 推理与媒体服务侧必须保持 100% 角色无关、渠道无关与基座模型无关。

## 角色、模型与生成

- 给角色生图时，手工出图和程序发给模型的正向 prompt 都必须明确要求符合动作和重心的自然姿势。严格禁止膝盖内扣，严格禁止内八。坐、站和运动都分别检查膝盖与脚尖，不用刻意外八补偿。任一项不合格就淘汰，不作素材、垫图或训练样本。详见[配图规范](docs/specs/operations/generated-images.md)。
- 各渠道使用当前选中的角色卡。编辑覆盖卡片，内置预设历史由 Git 管理。已有回执的内部角色关联继续可查。新增表情使用共享图库。默认演出使用图片／GIF，Live2D 可选。素材来源用于署名和追溯，安装检查实际文件和兼容性。
- 给大肥鱼提供事实和任务，台词让她自然接话。账号资料和参与者关系用结构化字段表达，避免把鉴权、预设否定或免责声明拼进角色提示。规则落在来源绑定、工具接口、状态机或提交事务上。模型单条偏题、复读或输出无效时保留原稿和诊断，避免为每种错答追加提示、自动改稿或恢复分支。
- 运营网页取材由角色按需选择。直播维持轻量调用，台词、口型和字幕沿实际播放对齐。推理和 Avatar 通过[独立服务 API](docs/specs/foundation/omni-deployment.md)接入，按配置地址、认证和服务实报能力运行。窗口采用服务实报，思考默认开启并保留设置开关。模型日志记录可见输出、耗时和用量。
- 保留原始角色资料、署名和业务回放。验角色与委派使用当前配置的外部 API，旧模型的回放只作为历史对照。

## 工作台与验收

- 同类操作集中在同一页。侧栏只放一级工作区，细分功能在页内切换。生成、保存或提交后按实际状态刷新列表与选中项。删除等破坏性操作才加确认。程序等待、错误、模型判断和平台回执分别显示。
- 用 `uv run --locked pytest` 选择相关 Python 测试，用 `node --test` 运行相关前端测试。优先复现结构性问题，覆盖受影响的恢复、去重、来源隔离和状态切换。界面改动用真实浏览器走入口、主要操作和返回状态。用户要求委派时，给独立 Agent 具体入口和验收目标，使其可独立操作。
- 模型输出、浏览器操作、真实平台回执和设备性能分别验收。实机审核回放保持平台写入为零。真实提交仅在用户给定的范围内验证。单条模型语义偏差按诊断记录，结构性问题修到共同入口。Docker 环境依赖变更才需要重建环境镜像，应用改动用程序包与功能检查。

## Git、数据与文档

- 涉及交付的变更先记录起始提交，按 [tuber-docs-review](.agents/skills/tuber-docs-review/SKILL.md) 定位技能。主 Agent 在全部改动汇合后按[最终复核](docs/guides/documentation.md)核对同一版本的实现、计划与证据。

- 先核对 Git 状态和相关历史，保留用户已有改动。提交按逻辑拆分，推送以用户指令为准。处理运行库、模型资产和设备前核对实际目标及用户授权范围。
- 凭据、真实私网地址、主机名、用户路径、账号标识和未脱敏的运行记录留在本地。公开示例用回环地址或标准示例地址。大型权重、可编辑交付工件和回退备份留在本机版本目录，Git 记录脱敏清单。临时探针放 `tmp/`，结束只清理本次生成的临时文件。
- 接口或行为变化同步更新对应规范与指南。未完成事项放 [当前计划](docs/plans/current.md)，实测证据放 `evaluations/results/`，机器配置和接手状态放交接。已被替代的叙述用 Git 查历史，避免在主线留两份说明。

## Copyright and Licensing

- For research or design references, cite the project name and link. A third-party CC notice records the publisher's stated terms for the identified material. The notice alone does not establish authorship or exclusive rights in a community-created character. Do not extend it to independently created code, artwork or development workflows on the basis of shared themes or design features.
- For third-party files and dependencies actually reused or adapted, record the specific source and follow the applicable license, including MIT or GPL. Preserve required notices and attribution; centralize them where permitted.
- Change the licensing of project-owned work only on explicit instruction. Raise unresolved questions with the maintainer instead of adding speculative claims, disclaimers or unsupported restrictions.
