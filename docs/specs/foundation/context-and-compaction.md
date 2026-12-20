# 上下文与压缩契约

## 分层和真实窗口

本规范维护通用上下文树（`ContextNode Base -> Branches`）、每个会话的活动窗口和压缩。跨会话长期记忆从[记忆服务](memory.md#用户身份与长期记忆)按当前作用域（`owner` / `public`）与上限（`100`）取用，进行中的任务从[持久检查点](agent-runtime.md#常驻任务与恢复)恢复。窗口摘要仍绑定原会话与来源。

### ContextNode Base → Branches 通用上下文树

`src/tuber_studio/persona/context/tree.py`（配合拆分的视频分段模块 `src/tuber_studio/persona/context/video_segments.py`）为私聊、视频主评、评论楼层与平台私信统一构建标准 OpenAI 多轮消息树（支持直接渲染为 Chat Completions `messages` 或 `Responses` `input`）：

- **不可变 `Base` 节点（`build_base_node`）：** 固定包含由 `PersonaPromptCompiler` 编译的 `Layer 0` 静态核心身份 + `Layer 1` 当前场景/关系层级挂载技能（经 `persona/self_model.py` 薄适配接入）、当前作用域获准的 Layer 1 长期记忆列表、可选私聊 224px 视觉自锚图（`visual_anchor_blocks`）以及渠道共享基座材料（如刷视频场景下的 `Video Base`：投稿元数据、UP 主、覆盖标识、首观印象与有界字幕／帧观察摘要，默认基础文本上限 `DEFAULT_VIDEO_BASE_TOKEN_LIMIT = 24_000`）。**高频易变字段（`speaker`、`actor_identity`、`operating_account`、`activity_state`、`local_clock`、瞬态情绪投影等）严禁放入 `Base`**，确保同视频与同会话分支共享完全一致的稳定 KV 前缀。
- **轻量 `Branch` 分支（`fork_owner_chat_branch` / `fork_top_level_comment_branch` / `fork_comment_floor_branch` / `fork_dm_session_branch`）：** 从 `Base` 分叉出独立对话线，保留按真实时间顺序排列的楼内／私信／私聊消息（并将 `[人工接管 · ...]` 作为 `user` 轮次明确保留）、当前任务目标，以及轮内原生 `assistant` `tool_calls` 与 `tool` 执行结果（`append_assistant_tool_calls` / `append_tool_result`），并在推理分支尾部注入 `Layer 2` 瞬态 `<runtime_directive>`；渲染多轮历史（`render_openai_messages`）时自动调用 `PersonaPromptCompiler.strip_runtime_directives()` 剥离历史轮次残留的 `<runtime_directive>` 块。

### 三层前缀缓存友好型上下文编译器（PersonaPromptCompiler）

`src/tuber_studio/persona/runtime/compiler.py` 实现三层前缀缓存（Prefix-Cache）友好型提示编译管线，彻底替代旧版整卡 JSON 序列化与尾部防御条款拼接：

| 层级 | 编译入口与典型体积 | 组成内容与缓存语义 |
| --- | --- | --- |
| **Layer 0：不可变核心** | `compile_core_identity(character)`（`< 300 tokens`） | 从当前激活角色卡提取角色名、别名、定位、声线/常用词与 3 条精简硬边界；零动态变量、零时钟、零账号/发言人信息、零禁用词表，跨轮次与跨渠道前缀保持字节级稳定。 |
| **Layer 1：挂载技能 + 不可变 Base** | `compile_mounted_skills(character, scene_key, tier, channel)` + `Base` | 由 `resolve_scene_skill_name()` 与 `fsm_rules.json` 解析并仅按需挂载 1 份 `skills/scenes/<scene>.md` 与 1 份 `skills/tiers/<tier>.md`（支持按角色 ID 覆盖）及角色卡可选的精简 `core.stance` 声明，后接不可变 `Base` 中的长期记忆、视觉自锚与 `Video Base`。实际全部内容均计量。 |
| **History：已剥离指令的历史** | `strip_runtime_directives(messages)` | 剥离过往回合消息中的 `<runtime_directive>...</runtime_directive>`，防止瞬态时钟、账号状态或已过期情绪提示污染后续轮次上下文与 KV 缓存。 |
| **Layer 2：瞬态运行指令** | `compile_ephemeral_directive(...)`（`~60–80 tokens`） | 仅在本次推理紧邻最新 `user` 消息前动态挂载单块 `<runtime_directive>...</runtime_directive>`，汇总离散关系策略（`tier` 中文标签与 1–2 句提示，**零原始浮点分值**）、`AffectProjection` 阈值提示与覆盖标签、发言人及核验身份、运营账号状态、分钟级本地时钟 `local_clock`、近期活动状态 `activity_state` 及 `unreadable_media` 不可读媒体提示；推理结束后不作为持久历史回灌后续前缀。 |

实时私有语音与直播语音桥接通过 `PersonaPromptCompiler.compile_voice_instructions()` 按同一 `Layer 0` + `Layer 1` + 离散关系/语气/已核实线索规则编译精简语音会话指令。

| ID | 原优先级 | 要求 |
| --- | --- | --- |
| MEM-05 | P1 | MUST 有会话摘要和活动窗口，将过期对话压缩／按留存规则清理，不能无限增长；当前首版已提前要求真实长窗口和模型压缩。 |
| MEM-06 | P1 | MUST 真正token预算，固定核心与系统规则优先，其余按相关度／重要性／新鲜度取舍，不截断关键安全规则。 |

上下文窗口以认证网关模型卡实报的容量为准。输入、系统规则和预留输出共同受此上限约束。

Omni 使用认证网关模型卡实报的 `max_model_len`，纯文本通过同一 Chat 模板计量，计量请求不执行生成。图像等多模态输入采用实际请求用量。模型卡表示推理服务报告的窗口，接近该窗口的实际执行与质量分别实测。 [Omni API](omni-deployment.md)

语义组装顺序为 `Layer 0` 不可变核心 → `Layer 1` 挂载场景/关系技能与不可变 `Base`（含获准记忆、视觉自锚与 `Video Base`）→ 已剥离 `<runtime_directive>` 的会话历史/分支消息 → `Layer 2` 瞬态 `<runtime_directive>` → 最新用户消息与本轮输出协议。角色设定读取[当前角色卡](runtime-and-characters.md#角色生成方式)，历史与任务的权限、证据和计量沿用同一契约。角色句长作为表达指导，交付体积与结构化字段由接口校验。明确的私聊邀请先由程序路由。具体chat template角色封装按模型适配，消息来源与角色层级保持。

业务历史窗口以 90% 触发压缩，硬边界采用模型卡的完整窗口。Omni Chats 每次带入完整 OC、当前身份、获准记忆和当前原文。普通私聊、后台委派和运营原生工具保留整轮上下文，接近容量时将较早的已确认轮次整理成可续接的摘要，再按实际输入复核余量，压缩目标为 40%。Responses 按实际请求计入工具定义、工具调用与输出配对和输出预留。摘要绑定角色版本、账号、会话或任务修订以及源轮次指纹。来源变更后由获准的现存原文重建，执行检查点和原始回执继续保留。

固定核心、Lore／关系、活动历史、当前任务和输出约束分别组装。直播慢脑在 `live_brain:public:v2:<session_id>` 按角色版本保留公开实况、已播回执与 `CognitiveBrief`。快脑使用当前简报、直播间状态、客观时间和单次打断残片。历史原文按需检索，号主在私有导播通道内的原句与公开召回隔离。评论按账号、平台、视频、对话楼、角色 ID 与版本隔离。评论草稿保留在任务和审核记录，成功发布的助手正文按有效回执进入对应评论楼，原观众来文仍作为同楼来源。SQLite 保存逻辑消息、源 ID、压缩代数和诊断，重启可从原件与检查点恢复。

评论历史、事实索引及转入私信的公共上下文共用真实发布来源校验。压缩前排除未发送助手正文，新的摘要保留逐来源回执与正文身份链，后续使用时再次核对；旧来源不可验证的摘要不进入模型或再次压缩。被替换原件留在不参与召回的审计中，沿原留存期限及窗口删除一并清理，不重置年龄或保留时长。

接近窗口上限时，分别验证服务能接收请求，以及模型能根据指定来源给出正确答案。[接入验收](omni-deployment.md#接入验收与切换)

评论楼窗口缺失或因[留存规则](runtime-and-characters.md#对话留存)失效时，从该平台／视频／楼的本地现存评论原文重建，仍按角色ID＋版本隔离；不读其他楼、不把旧草稿当成已发言，不重新生成被清理的角色故事或从旧摘要恢复事实。没有原文须提示重新读取／导入，不能凭空宣称恢复。

自动回复在下一次真实生成中重新prefill；人工“重建上下文”在容量／token检查和必要的完整Codex压缩后，执行真实模型prefill，再原子安装候选窗口。模型失败、取消或超窗不安装半份上下文；已有非空窗口不直接覆盖。重读保留数据集是新会话输入，保留原始来源标识，不延续已清理的摘要年龄。

## Codex公开local核心

固定参照 [openai/codex f021168bde5357009fceb0477835ad90bd54c17c](https://github.com/openai/codex/tree/f021168bde5357009fceb0477835ad90bd54c17c)，保留Apache-2.0归属。compaction.py拥有算法，context.py拥有本项目集成；不得用简单截断／关键词摘要替代核心。

| 上游归属 | 必须保留的行为 | 本地适配边界 |
| --- | --- | --- |
| core/src/compact.rs：run_compact_task_inner_impl | 克隆原历史、追加摘要提示、模型生成完整摘要、成功后重建并安装。 | 使用本地或兼容API完整HTTP响应及finish_reason；无远端Responses压缩会话。 |
| 同上重试循环 | 中断／不完整输出立即失败，其余可重试错误有界退避，各次输出隔离。 | 本地适配在超窗时按来源分段，保留最早工作项，固定核心在独立 prefix 重建，不对平台写请求重试。 |
| backoff.rs | 200ms×2^(attempt−1)，±10% jitter，按毫秒取整；重试次数限制，不自行添加固定延迟上限。 | 本地async等待，transport错误映射到相应分支。 |
| collect_annotated_user_messages | 只保留真实用户文本，排除旧summary和系统上下文。 | 本项目text-only，保留源事件／评论ID及完整性标记。 |
| build_compacted_history_with_limit | 从新到旧按预算选用户消息，最旧不足时保留头尾，再恢复顺序，追加summary prefix＋模型摘要。默认128K及更大窗口保留上游20000预算。 | Operator调小窗口时，保留预算按floor(窗口×20000/131072)缩放，上限20000；选择／截断算法不变。UTF-8字节数÷4向上取整仅用于此预算，不冒充真实tokenizer。 |
| utils/string/src/truncate.rs | UTF-8边界对半头尾截断，…N tokens truncated…标记在保留预算外，来源标为不完整。 | 单文本消息及相应来源元数据。 |
| insert_initial_context_before_last_real_user_or_summary | 规范上下文插到最后真实用户前；无真实用户则摘要前，均无则追加。 | 当前核心prefix和Lore／权限在相同渲染边界重建，不在逻辑窗口复制旧配置。 |
| protocol/src/openai_models.rs | 90%触发、95%有效窗口，压缩后重算token。 | 本地tokenizer或API usage计数，手动／自动压缩共用算法。 |

业务侧实现上表列出的文本历史压缩步骤，保留消息来源、预算和计量。网关负责模型执行。

摘要只整理历史话轮里的话题、事件、已确认要求和来源。常驻角色、账号资料和检索出的记忆在生成时重新组装。旧摘要在读取时使用工坊标题，历史正文原样保存。保留窗口预算、超窗恢复、退避和原子安装；小窗口缩放保留预算，仍超窗时保留原数据并报告结果。

## 压缩历史的硬预算与原子安装

窗口 W 取模型服务实报的可用容量。用同一模板和工具定义计量本轮不可压缩的输入 B，包括必要指令、最新原文、当前工具定义和图像、音频等材料。输出与思考预留合计为 R，已包含在输出上限中的思考额度只计算一次。任何请求都要求完整输入 I 加 R 不超过 W。计量不可用或 B + R 超窗时停止，保留原文并明确报告。自动整理在含预留的请求接近 90% 时触发。正常长对话不按条数或轮数裁切。

压缩安装时，历史上限为 `floor((W − B − R) × 0.40)`。旧原文、摘要、引用及格式开销一并按 I − B 实测。W 为 100,000、B 为 45,000、R 为 10,000 时，可安装 18,000 个历史 token，18,001 个即超出预算。对话后续新增的原文允许自然增长。重新装载缓存时，在有无已安装历史的两次计量中保持所有新增原文不变，仍用当前 B、W、R 核验历史上限。即使未达自动整理线，旧摘要也不能绕过复测。

业务窗口依据事实密度和待办估算摘要预留，默认基准 2,048、上限 6,144，并受剩余历史空间约束。两次候选构造共享整理预算。单次摘要含预留不能超过可用窗口，每次时限沿用 `compaction_timeout_seconds`。整次操作最多使用两份该时限，累计请求按实测输入与输出预留扣减，最多使用 4 个窗口加每次可用重试 1 个窗口。传输重试共享 `compaction_max_retries`。超窗时按来源边界分段，前段结果带入后段，任一段不可处理均保留原始记录并停止。完整工具调用与输出作为一组，未闭合的批次留在本轮。最多两轮重建，第二轮仍超标时不安装。

每次保存按窗口键和修订条件提交，更新、清空、删除后重建都会更换修订。消息新增、来源或授权发生变化时，旧候选不得进入推理。允许合并追加的直播窗口需先验证原前缀、重测追加后的完整输入，再按最新修订提交。候选压缩和失败都不改变原始来源的留存年龄。临时 Chat 在窗口内保留原文，两条推理路径均计入当前指令，关闭时清空，不持久化摘要。

## 来源与空闲整理

号主主线按当前会话隔离分页、路由、对象引用、摘要和草稿来源。`GET /api/v1/agent/chat/source/{request_id}` 从当前获准对话按来源读取消息与回复，返回位置、前后来源、修订和下一段位置。续读须同时带回 `revision` 与 `offset`。换会话、旧修订、历史关闭或来源不再可见时返回不可用。时间跨日不切换会话。清空是显式删除操作，不用于切换会话。

同一来源、同一修订的重复投影只计一次。不同来源的相同措辞仍保留。来源版本冲突时要求重新准备。对话和工具批次用来源位置、标识和当前原文指纹绑定摘要。业务窗口沿每代摘要传递原始事件与角色索引，已被摘要覆盖的保留摘录不重复送去整理。窗口退出或去重不删除原件。精确续读以获准原文和修订为准，旧修订及已撤回来源不可用。

公开评论楼和持久号主对话按窗口合并待整理标记。号主对话在原件写入事务中标记变更。心跳沿既有后台准入优先处理较早变更的一处窗口，等待前台、直接互动、通话和直播让出资源。低压力时只计量，有压力才生成摘要。提交前若有新消息，保留新水位，下一次从已提交版本继续。已检查且无新增的窗口不重复计量。此过程不整理私聊长期记忆，不改变冷归档和删除时限。

[号主会话适配器](../../../src/tuber_studio/agent/chat/maintenance.py)只接受当前号主、角色版本、账号与会话中允许前台读取的历史。预计算处理稳定前缀，最近一次交流保留原文。下一轮加入新问题、动态指令和获准资料后重新计量并复核来源。整理途中撤回历史权限、删除来源或切换会话均不得安装旧结果。临时 Chat 与通话来源不进入后台号主整理。见[号主会话回放](../../../tests/agent/test_owner_transcript_maintenance.py)。

[QQ 和微信会话](../operations/social-transports.md)由原会话按当前授权实时投影。话题回看沿原消息 ID 及关联回复重建。判断时保留可验证的明确引用，投影仅供当次推理，未接入持久后台摘要。通知与公众号等非对话来源不作为可回复原文。

工作台的存储与维护、个性化和评论页读取同一上下文状态。记录窗口、预留、历史用量与上限、去重与保留项、摘要请求预留和失败原因。累计预留用于准入，实际消耗以服务用量为准。

## 失败与验收

没有完整 stop、空摘要、取消、超窗、无效计量或条件提交失败时，不能安装中间结果。接近窗口的真实服务容量、实际召回质量和延时需另行实测。离线回放入口包括 [来源覆盖和二轮回滚](../../../tests/persona/test_compaction.py)、[预算重载与修订冲突](../../../tests/persona/test_window_lifecycle.py)、[原生工具轮次及撤权](../../../tests/persona/test_front_chat_context.py) 和 [临时会话浏览器验收](../../../tests/browser/temporary_chat.py)。
