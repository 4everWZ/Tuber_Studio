---
name: tuber-plugin-development
description: 在 Tuber Studio 仓库开发、接入、扩展或审查 Everything Plugin 能力，包括渠道与媒体、观察、素材来源、生图、Agent 技能、视频与直播插件。用于协议设计、装配、授权、状态、故障隔离和跨入口验收。
---

# Tuber Studio 插件开发与接入

本技能维护接入工作流。仓库根目录 `AGENTS.md`、`docs/specs/foundation/architecture.md`、所属领域规范和当前代码是规则与接口的事实来源。下文后端模块路径相对 `src/tuber_studio/`。先核对 Git 状态，保留无关改动。

## 接入流程

1. 识别能力所属领域、状态所有者、既有 L0 协议和所有调用入口。用 [领域指南](references/domains.md) 定位接口与现成实现。若一个新表情来源可以通过现有清单导入，复用 `meme_source` 的通用接入；只有出现实际的新协议能力才扩展协议。
2. 定义能力的输入、输出、配置、默认值和错误语义。可扩展能力以 `core/plugins.py` 的 `PluginMeta`、`PluginRegistry`、`PluginHub` 公开；新增字段经过域内 Pydantic 校验。下层能力依赖同层或下层，核心编排器依赖协议、Registry 或 Hub。具体实现只在 `app/plugin_wiring.py` 或 `register_builtin_*` 装配入口注册。
3. 在所属领域实现插件，注入窄接口及服务。插件标识稳定；`PluginMeta.id` 为 1–48 个小写字母、数字或下划线。`domain` 与注册表一致，`capabilities` 描述真实能力，`config_schema` 描述插件配置。共享授权、额度、关系、记忆、任务或媒体状态由各自领域服务持有。
4. 在运行时查询已启用的候选，用 `run_isolated` 或 `arun_isolated` 执行单插件，检验结果模型并分别处理失败。为异常、超时或无效输出保存诊断并降级健康状态，使同轮其他插件可以继续。暂停、重新配置、收尾与重启沿领域状态机保存进度、释放资源、处理待核对回执。详见 [契约演进与隔离](references/contracts.md)。
5. UI、Chat 控制面、API、定时与自动化共用领域能力。配置经过所属域的 `control_specs.py`，新开关和配额声明风险分级、作用域及 Pydantic 绑定，临时配置接入 overrides/schedules 生命周期，自动发布、凭据、登录、清库固定 T2。客户端通过 API 读取能力和实态，页面操作后刷新相关列表、详情和选中项。
6. 按 [验收流程与例子](references/verification.md) 选择定向测试，覆盖实际接入、启禁用、旧数据、故障恢复、权限变化和重复事件。跨入口变更验证反向流程与持久状态，UI 使用真实浏览器。回放保持平台写入为零，真实平台提交限号主明确授权范围。

## 维护边界

- `heartbeat`、`chat`、`dynamics`、`operation_images`、`VisualDirector`、`harvester/kernel`、Remotion 编排器及 `live/session` 保持平台、渠道、角色、模型、LoRA、模板和素材来源无关。变更分派以协议和能力为依据。
- 推理与 Avatar 服务独立于工坊角色、模型与渠道，能力从当前配置外部网关实报取得。
- 单个 L0–L4 Python 模块不得新增超过 1000 行，触及历史超限模块先拆分。抽象服务具体复用或契约需要，避免为一次使用增加无须的层次。
- 凭据、账号标识、真实私网地址和未脱敏回执留在本地。素材使用范围按可核验出处和许可记录。发现接口或规范变化同步维护对应文档、OpenAPI 导出和类型。
