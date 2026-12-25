# 工坊推理服务接入契约

Core 使用一个外部 Omni 网关和按该地址授权的普通应用凭据。模型别名由服务方提供，业务能力按实际调用核验。Core 持有角色、记忆、任务、平台许可和工具回执。服务方负责推理、排队及媒体交付。[独立服务接口](https://github.com/4everWZ/omni-avatar-api/blob/main/docs/api.md)

## 按需启停

工坊只管理自己的使用期限。开启自主运营且当前时段允许工作时，运行实例以独立客户标识向网关申请 120 秒文字服务租约，正常每 45 秒续期。暂停、退出时段、切换网关或关闭工坊时释放，进程意外退出靠到期回收。设置页显示的是工坊的申请状态。实际模型进程由服务方汇总其他应用、排队、执行中请求与媒体会话，最后使用结束十分钟后停止。关闭每日窗口限制表示全天允许，仍遵守总开关与原排班。

检查连接及模型卡不会主动拉起模型。仅将带有网关休眠或启动标记的 503 视为可按需启动，其他异常仍报错。实际生成先等待就绪再读模型卡，不用旧窗口推断新服务的容量。语音识别、合成和通话在推理或签发短期票据前等待对应服务就绪。图片能力缺少快照时只在已获准的生成阶段请求启动，重新读取适配器后再提交。启动失败不绕过提交检查，也不因超时重复发送。配置与其他客户端接入见[网关生命周期协议](https://github.com/4everWZ/omni-avatar-api/blob/main/docs/api.md#按需推理租约)。

## 协议与 Provider 边界

模型更换时先用当前凭据读取各自模型卡，再验证一次实际生成。别名能列出时引擎仍可能正在启动。上下文窗口按实报容量计算。支持时使用工坊选定的思考强度，未声明可用档位时沿用服务端默认值。模型卡声明的可选强度与单次输出额度分别生效。

文本与图文请求优先使用本次调用明确给出的思考设置，再取所属入口的默认值。计量、缓存和生成使用相同的模板开关。显式关闭时不附带正的思考预算。兼容接口继续支持 `chat/prompt_tokens` 和 `responses/prompt_tokens`。工具结果凭原始调用 ID 续交，切换服务后不假设旧内存会话仍存在。

| 能力 | CueHatch Studio 用法 |
| --- | --- |
| 健康与模型发现 | 通过 `GET /healthz` 和 `GET /v1/models` 核对健康与模型，使用配置的别名及模型卡实报的 `max_model_len`。实际模型、版本、窗口和可用模态在设置与诊断可查。 |
| 前台文字与表达 | 号主 Chats、受理承接语与 `DeliveryPacket` 角色化转述使用与后台共用的文本模型 `chat_profile(omni)`（`llm-default` 别名，经 `/llm/v1/chat/completions` 流式运行，默认开启思考），挂在 `OperationTurns` 最高优 `"chat"` 车道（`chat_text_generation()`）且与 Omni 解耦。 |
| 后台任务 | 同网关的 `POST /llm/v1/responses` 承接两类工作：(1) `turn_router` 在 `OperationTurns` 最高优 `"chat"` 车道上以 `parallel_tool_calls=False`、`temperature=0.0`、`store=False` 统一执行 Chats 7 路分流与多轮指代消歧（`route_chat_turn` 原生多轮 `recent_dialogue`，有界思考 `max_output_tokens=640`、`thinking_budget_tokens=160`）以及 `omni.asr.v1` 语音指令分流（`route_voice_utterance` `thinking=True`、`max_output_tokens=256`），并在前台生成前释放车道；(2) 后台长文、带时码的图片输入与多步工具调用，工坊先持久化 `task_id` 再回发前台受理，按 `call_id` 续交实际工具结果。 |
| 实时语音与播报 | Omni（`omni-default`，以当前模型卡及会话协商为准）仅负责私有电话与实时音频/播报交互（Realtime 双工听、说、打断）及通过共享 `runtime.tasks`（`delegate`）转交后台，不与文字 Chats 共享原始通话转录历史。 |
| 离线音频转写 | 无官方 CC 字幕的视频通过 `POST /v1/audio/transcriptions` 调用独立 CPU `faster-whisper` ASR Worker（`verbose_json` 带时间戳段落），转成带时码语音转写块供后台按字幕点选故事板／关键帧；网关未启用 ASR 时自动退回原有视觉扫描，不阻塞取材。 |
| 参考朗读 | `POST /v1/audio/speech` 接收指定台词、模型别名与授权参考音频。工坊核对原文和可播放的音频，记录实际播完。[声音与缓存](models-and-audio.md) |
| 运营配图 | 经 L1 `OmniGatewayImageBackend`（`infra/media/image_backends/omni_gateway.py`，实现 `ImageBackendPlugin`）调用 `GET /v1/images/capabilities` 与 `POST /v1/images/jobs`，探测 `base_model`、`supported_sizes`（`[256..2048]` 多尺寸）与已挂载 LoRA `adapters`（404 旧网关自动降级为 `FLUX.2-klein` `1024x1024` 无适配器模式）；提交 `width` / `height` / `adapters` 与内联角色参考，完成后持久保存校验过的 PNG，服务侧保持 100% 角色无关、渠道无关与基座模型无关。[配图任务契约](../operations/generated-images.md) |
| 原生双工 | Core 向 `POST /v1/browser-tickets` 换取限定路径的一次性票据。浏览器连接 `/v1/realtime?duplex=1`，按实际协商处理语音、打断和播放确认。应用凭据留在业务端。 |

工坊后台每轮提交业务端保存的必要历史，使用 `store: false` 释放引擎侧历史，工具结果和检查点保存在工坊。服务暂不可用时显示等待或原因，恢复后按工坊检查点续接。Chat、Responses 和 Realtime 各自按其实际协议调用工具。[当前计划](../../plans/current.md#待闭环工作与验收项)

后台读帧使用 `llm-default` 的 Responses 图片输入。工坊沿原样本分 P、时码和来源保存观察，后台以视频资料和可用字幕辅助理解。后台自动整理记忆使用同一后台模型，按已核验原话写入原有记忆库。前台和后台各自等待推理，网关分别控制实际容量。运营同楼、同会话和提交顺序继续由工坊控制。

### 推理强度和预算

工坊发起的文字接话、指令路由、委派、运营、视频读帧与直播生成默认开启思考，期望档位为 `high`。模型卡的 `reasoning_efforts` 决定可选档位。Chat Completions 传 `reasoning_effort`，Responses 传 `reasoning.effort`。计量与生成沿用同一选择。结构化 Chat 计量同时带生成使用的输出格式和 Schema，按实际请求区分缓存。网关若将格式渲染成提示文本，分块试算和父轮预占均应包含这部分输入。旧服务未声明档位或新卡不支持已保存的档位时，仅传启用选项并由服务决定实际强度。显式关闭时不传强度和正思考预算。实时回应的开关继续作用于直播等原有场景，原生双工音频解码由外部服务控制。

[号主控制面](control-plane.md) 的 `GET/PATCH /api/v1/control/reasoning` 统一前台对话与子代理设置。前台按对话轮加载 `chat_effort`，涵盖当轮路由和角色接话。持久委派按执行步骤加载 `subagent_effort`，适用于恢复和继续交办。单次改档不打断进行中的调用。独立观察、自动运营等使用默认档位。模型卡暂不可用时保留已存选择，禁止盲写。

强度不扩大上下文或输出限额。一般后台任务的输出上限低于 1024 tokens 时，思考预算取上限的四分之一。其余取一半，最多 2048 tokens。场景可进一步收紧。对话路由使用 640 / 160，视频逐帧观察保留独立预算。触发 `InferenceBudgetExceeded` 时记录脱敏的 `max_output_tokens`、`output_tokens` 与 `reasoning_tokens`，保留检查点及可读提示。前台只接收可见正文。

网关更新后可从隔离环境运行 [计量联验](../../../evaluations/infra/gateway_metering.py)。使用当前配置发送合成文本、色块和工具请求，在临时库中创建预览轮，逐次比对预估、服务实报及预算净变化，关闭重开后复核累计值。该检查消耗真实推理额度，不使用业务库及平台账号。

图文输入在调用前选择可计量的 Responses 客户端。直播画面、聊天图片、运营读帧和分镜评审沿用该入口。文本和实时语音仍使用原有服务。图文窗口、计数缓存和用量取自实际目标模型。工具续交以当次请求的有序内容计量，原地更新历史或工具参数后需重新计量。流式增量和终态正文冲突时保留错误，不将半截结果当作成功。

## 私有电话与直播回执

私有电话只使用 Realtime 语音会话。直播按演出设置使用一只宠物，半身 Avatar 待验。角色资料选择由业务层保存。终端依据时间戳与播放代次呈现音频、字幕及画面，打断时清理旧代次未播内容，渲染不可用时按协商能力继续呈现可用的语音和字幕。

业务历史区分模型生成、媒体传输和客户端确认实际播完。已播台词才凭实际回执加入已说过的历史。节目阶段可把媒体来源接到 OBS，合成、推流和平台直播权限由直播工作区处理。 [播放与回执](../live/live-and-media.md)

<a id="实机准入与切换"></a>

## 接入验收与切换

在配置好的隔离运行环境用 `uv run --locked python evaluations/infra/gateway_metering.py` 主动验收网关。已部署镜像可在一次性 Core 容器内用 `python - --compose` 从标准输入执行同一文件。该脚本会调用真实模型，以合成文本、色块和本地工具结果核对计数、实耗与父轮净扣账。工具首轮使用临时 Responses 续接，脚本不访问业务库或社交平台。另行验证角色表现和真实平台回执。

| 阶段 | 通过条件 |
| --- | --- |
| 共享推理 | 从 Core 与另一获准调用方复用同一服务。核对鉴权、模型卡、计量、普通／流式响应、结构化输出、视觉、真实长文语义、排队、取消、错误和持续可用性。 |
| Agent 与业务 | 在隔离工作台按原入口回放且平台写入为零。验证任务保存、回执、改口、取消、待核对和恢复。更换 Provider 后保持同一任务、记忆和业务授权。 |
| Realtime 与节目 | 直接验证原生输入与输出、插话、静默恢复、关闭与播完回执。OBS 与持续节目共驻随后验收。 |

按验证结果启用能力。网关变更后复核既有任务、授权和声音绑定。业务卷迁移按唯一写入者流程交接。[跨主机验收](distributed-runtime.md#跨主机验收)
