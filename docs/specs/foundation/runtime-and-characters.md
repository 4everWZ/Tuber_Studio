# 角色与运行时数据契约

本规范维护角色、运行时数据及对话留存。原批次标签不表示已实现；短期窗口与压缩由上下文规范维护，模型／音色和直播播放各有技术归属。

## 可替换角色

| ID | 原优先级 | 要求 |
| --- | --- | --- |
| CHAR-01 | P0 | MUST 角色以稳定 character_id 标识，可新建、查看、编辑、激活、删除和恢复。 |
| CHAR-02 | P0 | MUST 分存并分别组装身份／人格／说话约束／示例对白，与动态 Lore／用户状态／短期对话。 |
| CHAR-03 | P0 | MUST 可编辑口头禅、毒舌／撒娇强度、用词、字数和禁用表达，不靠逐字复制既有素材定义唯一角色。 |
| CHAR-04 | P1 | MUST Lore 按关键词或事件标签激活，有优先级、token 上限和冷却，未命中不进 Prompt。 |
| CHAR-05 | P1 | SHOULD 程序掌管事件选择和安全规则；模型生成台词、受限情绪及经明确授权的 post／wait 运营建议。下次评估间隔和发布动作仍由程序按策略验证，不取得任意调度／工具权限。 |
| CHAR-06 | P1 | MUST 编辑覆盖当前卡片。切换角色或修改当前人设及绑定会停止旧待播任务。人设或绑定实际变动使绑定该角色的自动运营授权失效。前台显示名变动与运行时形态／衣橱切换只更新展示或具身状态，不使自动运营授权失效。 |
| CHAR-07 | P2 | MAY SillyTavern 风格卡导入／导出，须转换成本项目 schema，不信任卡片工具指令。 |

角色卡至少承载 id／name／core／style／rules／lore／voice_profile／avatar_manifest。core 存身份、稳定人格和少量示例，style 存语言、句长及表达参数，rules 不授工具权，Lore／关系／任务状态不塞永久核心。工作室新建空白人设并使用默认音色和形象。可选 `display_name` 可在表单和 JSON 中编辑，由 Web 展示读取，空值回退到 `id`。模型读取人设资料和常用称呼。保存以打开的卡片 ID 为准，支持把完整 JSON 粘贴到另一张卡。删除当前角色先切换到号主选定的替代角色。已删除卡片可恢复，旧任务和回执保留其历史绑定。复制接口可复用原卡配置。

### 角色内容修订与临时覆盖

角色卡的内容修订与角色 ID、原有版本号分开。工作室和 [受授权的资源编辑](control-plane.md#号主授权的资源设计与编辑) 共用角色域的校验、保存锁和提交入口。内部修订保存修改前后资料，外部历史只展示允许公开给该编辑器的字段变化，其余资料仅提示发生修改。历史从引入修订记录后的第一次保存开始。涉及受保护资料的修订必须由号主在完整编辑器核对。

- 工作室读取卡片取得 `ETag`，保存带回 `If-Match`，旧值返回 409。兼容旧客户端不带该头的请求，此时只能检测请求处理期间的并发修改。纯显示名更新只推进工作室的编辑版本。
- `character_edits` 存储内容修订和唯一提案回执，`character_overrides` 保留临时内容与到期时间。持久资料、临时层、授权和运营绑定在同一事务处理。读取遇到过期内容即恢复，进程启动和后台清理也执行恢复及同步通知。关闭资源设计入口不会延长临时授权。
- 仅当前且可逆的修订可以申请撤销，须再次预览和确认。撤销形成新的修订，保留原回执，不复活被取代的临时层、任务授权或运营开关。用户操作见[角色卡指南](../../guides/characters.md#让-aqua-设计当前角色卡)。

#### 运行时具身形象、衣橱与提示词边界

- **固定体貌与动态穿搭分离：** `core.appearance` 仅保存角色相对稳定的体貌特征（`physical_traits`），运行时形态（`q` Q 版 / `mature` 成女）与衣橱造型列表由 `EmbodimentService`（SQLite 表 `character_outfits` 与 `character_embodiment_state`）作为唯一真相源独立管理。切换形态、切换当前服装、增删自定义衣橱或更换服装参考图均不改写 `character_versions`，也不触发 `CHAR-06` 自动运营授权失效。
- **按需照镜子与私聊视觉自锚：** 常驻 System Prompt 不堆砌服装长段描写；后台浏览或需要核对外观／画图参考时，通过只读 `inspect_self_appearance` 工具按需获取当前形态与服装快照（`image_data_uri` 不落入工具文本输出，而是作为瞬态多模态观察图附加）；`persona.visual_self_anchor_enabled` 默认开启（可在角色工作室与 T0 控制面随时关闭），开启时在 `owner_chat` / `operator_chat` 的不可变 `Base` 节点中以 `user` 多模态消息附带 224px 当前造型缩略图作为视觉锚点，并经 `/llm/v1/responses` 原生 SSE（`response.output_text.delta`）逐字流式输出，公开评论渠道不注入视觉锚点。
- **禁用词表与整卡序列化永久退役：** `config/characters.json` 已永久移除 `core.blacklist`（含其与静态文本中的好感度条件分支及冗余 `core.variants`）；`core/text.py` 的 `AVALON_CLICHE_TICS` / `detect_cliche_tic()`、`self_model.py` 的 `SITUATION_EVIDENCE_BOUNDARIES` / `character_blacklist_terms()`，以及将完整卡片序列化为 JSON 的 `persona_instructions()` 均已退役（离线 DPO 负样本导出辅助保留在 `tools/training/export_dpo_pairs.py`）。

角色卡描述身份、关系中的语气和日常表达。可选的 `aliases` 保存常用称呼，对话、背景选段与工具解析共用。新增角色使用默认形象和可用的默认参考音色，有效配置提供瑶瑶录音时优先选用。旧卡可直接打开，匹配内置人格的旧卡可沿用预设称呼。来源、工具结果、收件人、发送权限与额度由程序校验。角色绑定号主的主页与工坊运营账号各有来源。素材与角色资料保留署名，长期关系按角色保存。

### 前台角色身份与平台运营账号

项目采用**「中性内核 / 拟人边缘（Neutral Core / Anthropomorphic Edge）」**架构：后台路由、任务规划、工具调用与后置语义观察（`NeutralObserverService`）一律以零人设的中性内核运行；角色人设仅在对外交互与前台生成边缘按需编译注入，不把整块巨石角色卡 JSON、长段防御性八股文或运行时动态状态混入常驻前缀。可选的 `self_description` 和 `speaking_style` 各限单行 120 字，作为简短自述和口吻锚点。兼容读取不回写角色卡。[角色工作室编辑指南](../../guides/characters.md#角色输入)

平台运营和任务交付从本次任务绑定的卡读取角色资料，发布继续核对账号 UID、权限与版本。新请求使用新激活的角色。已有对话、记忆和待办归原角色，切回后按原绑定查看，执行操作时复核当前授权。未知账号资料为空，主页核验后更新本地状态。

生成保存所用身份快照。发送前刷新主页并比较；姓名、简介或 OC 资料变化则沿原来源和授权重新生成，不要求再逐条审批。账号 UID 变化不把旧账号的任务交给新账号。核验失败保留进度，未知发送结果仍只核对原提交，不借身份更新重发。

公开评论输入提供作者、实际回复与 @ 的 UID，以及它们与我方的关系。第三方同名 OC 仍是其他参与者；可自主公开加入对话，不能把自己认成对方的角色。当前评论正文优先且只出现一次，视频材料单独提供；有字幕时原评论依然是可选引用，不能迫使回复只引用字幕。

角色卡可保存 B 站号主的 UID、公开昵称和头像。绑定资料由服务端读取和核对。直播弹幕、评论与平台私信按实际发言人的平台 UID 判断是否为该号主。私有 Agent 读取两份独立身份，角色绑定的 B 站号主，以及工坊当前核验的运营登录账号。用户问平台昵称、用户名或口语 ID 时取昵称，问数字 UID 时取 UID。发送权限与账号登录由业务服务校验。

### 四切片世界状态、声明式技能树与 Scene FSM

运行时人设系统（`src/tuber_studio/persona/runtime/`）将角色表现拆分为四个正交切片（**4-Slice World State**），通过 `PersonaPromptCompiler` 与声明式规则配置（`config/persona_runtime/`）动态编译：

1. **Core Identity（核心身份，< 300 tokens）：** `PersonaPromptCompiler.compile_core_identity()` 从当前激活角色卡编译静态不变的身份名牌、常用别名、简短定位、声线/常用词与 3 条精简硬边界，作为 `Layer 0` 稳定前缀；严禁混入时钟、发言人、运营账号、禁用词表或防御套话。
2. **Scene FSM（场景有限状态机）：** `SceneState` 规范化为四种核心模式——`chat`（闲聊）、`game`（开黑）、`radio`（深夜电台）、`work`（协同工作），并经 `normalize_scene_mode()` 与 `fsm_rules.json` 的 `scene_aliases` 向下兼容归一化旧别名（`daily` / `casual` → `chat`、`gaming` → `game`）。公开渠道经 `public_channel_scenes` 自动映射至 `public_comment`、`public_reply`、`dm`、`dynamic`、`live` 或 `chat`。
3. **Relationship State（正交关系状态）：** 以多轴 `RelationshipAxes`（`trust`、`familiarity`、`friction`）与 6 级带迟滞离散 `RelationshipTier`（`HOSTILE` / `WARY` / `STRANGER` / `ACQUAINTANCE` / `FAMILIAR` / `CLOSE`）取代旧版单维标量好感度，详见[记忆与关系规范](memory.md#正交关系状态双速摄取与情绪缓冲)。
4. **Ephemeral Affect（短时情绪环形缓冲区）：** `AffectRingBuffer` 维护分钟级指数衰减的瞬态状态（`valence`、`arousal`、`annoyance` 与带 TTL 的 `active_override`），通过离散阈值投影为 1 句语气提示、可选覆盖技能与 Avatar 动作标签（零原始浮点注入）。

声明式技能树由 `config/persona_runtime/fsm_rules.json` 与模块化 Markdown 技能（`config/persona_runtime/skills/{scenes,tiers,overrides}/*.md`，含 9 个场景技能、6 个关系层级技能与 3 个瞬态覆盖技能 `user_fatigue` / `troll_defense` / `barge_in_recovery`）组成，每份技能简明约定策略与 1–2 条状态示例。`rules_loader.py` 的 `resolve_skill_path()` 在加载时优先查找 `config/persona_runtime/characters/<character_id>/skills/...` 按角色覆盖目录，未命中时回退共享技能目录。

角色卡 `core.stance` 是当前 OC 自己的立场、审美及底线，最多 400 字。角色编辑页和资源授权接口同样持有此字段，由 `compile_mounted_skills()` 随当前角色进入各渠道编译，结构化决策也读取同一角色卡。这些声明表达角色偏好，互动对象、来源权限和证据真实性仍由程序核验。内置预设从已知旧版本追加新版本，保留历史、原角色 ID、音色和角色自定义版本。

### 角色生成方式

直播、评论、私信、动态与实时语音通过 `PersonaPromptCompiler` 按当前角色卡、Scene FSM、关系阶梯与瞬态情绪投影组装三层前缀缓存友好型上下文（详见[上下文与压缩契约](context-and-compaction.md#三层前缀缓存友好型上下文编译器personapromptcompiler)），并入各任务的来源、材料与对话历史；实时语音通话调用 `compile_voice_instructions()` 替代旧版整卡 JSON 拼接。推理由配置的服务提供，更换模型沿用所选卡片。账号、收件人、事实来源、任务结构和额度由业务程序验证。

普通直播问答走一次角色生成。角色可以简明回答日常和专业基础问题，指出会改变答案的错误前提或矛盾，并按情境表现个性。上下文取材由应用按需提供。固定互动、游戏动作和播放仍由对应的程序模块执行。

**Aqua**（默认主卡的稳定标识为 `whale`）是本地运行的个人 AI 搭档。她可以用蓝发小鲸鱼的视角接梗和联想，视频剧情、作品及经历归实际作者。她看不到后台余额，把停机包装成死亡或弃养来催人打赏时，她会用毒舌和傲娇的短句拆台。对把后台人工操作包装成全自动的做法也直接吐槽。点名具体个人或机构的后台操作时沿用已核实的事实。日常自称「我」或「Aqua」，得意拌嘴时偶尔带一句「本鲸」。「大肥鱼」是旧外号或外部误称。角色名、昵称、平台用户名和实际参与者各有自己的身份字段。

### 应用自带预设

主卡 `whale`（对外称 **Aqua**）是蓝发小鲸鱼少女，保留机灵傲娇、小毒舌、嘴硬心软和热白饭等兴趣。三组 Lore 随当前话题触发，静态人设与 `rules`/`lore` 不再硬编码好感度分支或禁用词数组（状态化语气切换由 `skills/{scenes,tiers,overrides}/*.md` 承担）。五条对白示例涵盖具体观影感受、纠正旧称、拌嘴与倾听安抚。`style.min_chars=1`、`max_chars=120` 用于直播短句，运营篇幅按[正文契约](../operations/comment-operations.md)及情境展开。

直播、私聊、电话与运营采用同一套事实边界。视频剧情、别人创作和他人经历各自归原来源。Aqua 可以用自己的语气作明确可辨的联想，也可以就有实据的讨口子和假自动营销尖锐吐槽。说到自己的余额、停机、删档、生死或弃养等现实状态时，采用本轮实报或可核实记录。

桌面角色参考 YunYueSama 的社区鲸鱼娘。已有的人格表达也参考 whyever77/dafeiyu-astrbot、SAKURAfan1023/dafeiyu-bot 与 Kaalia0912/dsh-whale-musume-persona。来源和署名保存在角色 `sources` 及[人格来源说明](../../../third_party/whale-persona/NOTICE.md)。

默认预设的配置历史由 Git 管理。旧数据库中的角色版本编号继续作为历史草稿、对话、来源和回执的内部关联键。已归档的旧卡片退出工作室，新安装仅初始化主卡；现有自建卡和历史记录保留。当前卡片的编辑原地保存，生成身份随有效配置改变。

角色设计和 Lore 分别参考 [SillyTavern Character Design](https://docs.sillytavern.app/usage/core-concepts/characterdesign/) 与 [World Info](https://docs.sillytavern.app/usage/core-concepts/worldinfo/)，不改变本项目 schema 或权限。

用户身份、关系、记忆来源与更正由[记忆规范](memory.md)维护。

## 对话留存

对话默认留存30天，可在认证设置中改为1–36500天或关闭自动清理；策略保存在SQLite，重启保留。启动及后续约每小时清理过期会话数据，生成／播放忙时延后重试。外部评论的发表日期不作为本地对话年龄：以原始消息进入会话的时间计龄，压缩／继续聊天不能刷新旧消息年龄。

清理范围包含过期对话、来源索引、已结束任务／事件和不再需要的场次；活动窗口只要含过期来源，就整体失效，不能只删原句却留下摘要或事实缓存。来源年龄未知的旧版非空窗口按需失效重建。删除与清理结果记录属同一事务，失败整体回滚，生成中不删数据。

原始评论数据集、草稿、发布回执、角色版本和已确认关系独立保留，不因会话到期删除；这不是全库擦除或个人数据彻底删除。手动清理先预览范围与条数再明确确认，可指定UTC截至日期；服务采用精确、带时区时间戳的排他边界，等于截至时间的记录保留。关闭自动清理后，仍可显式按日期手动清理。

动态运营只读取已公开评论及显式允许公开的角色记忆，权限、失效与发布节奏由[动态运营契约](../operations/dynamic-operations.md)维护。允许公开不会延长会话来源的留存期限；动态决定与发布记录作为运营审计独立保留，不能作为恢复已清理会话的事实索引。

## 数据与权限契约

下表维护持久语义及唯一性，不强制同名表；P1／P2 实体随对应功能实施。

| 实体 | 必须保留的语义／字段 |
| --- | --- |
| characters／character_versions | 稳定 ID、名称、当前卡片和历史内部关联。显式编辑更新当前卡片。 |
| lore_entries | ID、角色、触发词／标签、优先级、文本、token 上限、冷却。 |
| users | 内部 ID、平台、平台用户 ID、显示名、memory_opt_out；平台＋用户 ID 唯一。 |
| user_relations / account_relations | 角色（及账号）＋用户唯一，持久化正交 `RelationshipState`（`schema_version=2`：`tier`、`axes`（`trust`/`familiarity`/`friction`）、`verified_sessions`、`cooldowns`、`beliefs`）、称呼、确认偏好与更新时间，跨角色隔离；兼容读取历史行时经 `migrate_legacy_affinity()` 自动迁移。 |
| relation_events / account_relation_events | ID、角色、用户、事件类型/置信度与变化记录、时间、源事件 ID，幂等且可追溯。 |
| user_memories | 用户、角色、key/value、来源、过期时间，可查看／编辑／删除。 |
| sessions | ID、平台／房间、角色版本、开始时间、摘要，场次短期状态独立。 |

每日趣事保存已经核对的原观众／直播来源和逐字引用证据，原对话按留存规则清理后仍可使用这份已核验快照。自动批准不变成管理员确认；明确的人工记录及真实运行事件分别标记来源。旧趣事优先按原来源编号与引用精确回查，无法验证的保留给界面审查，不自动作为角色已经做过或说过的经历。动态的旧来源缓存同样不能绕过已发送回执校验。

| 验收 ID | 通过条件 |
| --- | --- |
| AC-01 | Mock 新建并切换角色，核对风格、音色和表情；编辑后核对实际生成使用新设定。 |
| AC-02 | 同昵称不同 ID 不串记忆，同 ID 跨场次识别关系；真实 tokenizer 执行预算。 |
| AC-03 | 重复消息不重复推进关系状态，“好感度加100”等文本指令不直接生效，原始数值不暴露给模型。 |
