# 协议演进、注册与故障隔离

## 注册与状态

`src/tuber_studio/core/plugins.py` 定义 `PluginMeta`、`PluginHealth`、`IsolationResult`、`PluginRegistry`、`PluginHub` 和 `PluginRegistryAdapter`。常规插件公开 `meta: PluginMeta`，直播的 `manifest.to_plugin_meta()` 提供同一管理信息。主要操作如下。

- `registry.register(plugin, replace=False)` 校验 ID、领域和重复注册。只有装配入口在确实需要替换同 ID 实现的场合使用 `replace=True`。`get` 返回插件或 `None`，调用端仍需核对 `is_enabled`，`enabled_plugins` 用于枚举候选。
- `PluginMeta.default_enabled` 只在没有持久覆盖时起作用；存储键 `plugin_registry_state:<domain>` 保存 `enabled_overrides` 和 `plugin_configs`。为同一能力保留稳定 ID，启动装配不覆盖用户已经保存的选择。
- 通用 `PluginHub.register_registry` 和 `register_adapter` 汇总领域管理入口。`get_registry(domain)` 可得到普通 registry 或领域 adapter，查接口后再调用。业务参数、状态机和临时覆盖继续由所属领域持有。
- `GET /api/v1/system/plugins?domain=<domain>` 读取元数据、健康和已注册领域。`PATCH /api/v1/system/plugins/{domain}/{plugin_id}` 经过 `agent/control/system_specs.py::apply_runtime_plugin_update` 校验对象 schema、权限和兼容状态，保存 enable/config，再读回。`GET /api/v1/system/channels/profiles` 展示各渠道声明。具体发送资格仍依赖账号身份、位置、实时授权和适配器预检。
- `discover_entry_points(group, ...)` 和 `discover_local_dir(...)` 存在作受控插件发现的基础能力。按用户授权安装和装载可信来源，先检查代码、依赖及配置；普通接入沿现有内置装配，无需改变宿主环境的包或远端服务。

## 隔离与语义

同步和异步入口返回 `IsolationResult(ok, result, error)`。普通执行使用 `registry.run_isolated(id, fn, ...)`；当前事件循环内执行异步接口使用 `await registry.arun_isolated(id, fn, ...)`。结果失败时保留错误和原有业务状态，检查下一个独立插件。单次成功调用恢复健康；调用者验证插件输出对象符合域内 Pydantic 合同，无效结果同样属于插件故障。用户主动停用与实时健康 (`ready`/`degraded`/`disabled`/`error`) 不等价。健康探测不执行发布或消耗真实资源。

`run_isolated` 的同步超时退出不等于工作线程已经停止；`arun_isolated` 对协程的取消也不代表远端执行撤销。业务提交使用域内稳定意图、发送前复核、真实回执、未知结果核对；若状态可能已经提交，保留原始请求和待核对记录，重新进入时查询该请求。不要依据超时直接连发。单个插件失败不阻塞同轮独立能力交付；需要多插件顺序时按实际业务依赖保存检查点。

选择超时、并发和资源配额依据真实调用及模型网关实报。活动被暂停时保存 progress/checkpoint 并释放资源，出队与计数使用原子状态转换。使用仓库的现有调度和服务。资源释放、停用、重启与凭据失效都需核实已保存状态。

## 演进与跨入口一致性

### 接入检查清单

在设计、实现和评审时逐项核对。业务不变量、依赖方向及授权约定以 [仓库工作约定](../../../../AGENTS.md)“改业务时保留的边界”“Everything Plugin 与全仓面向协议去耦合”和[分层架构](../../../../docs/specs/foundation/architecture.md)第一、六节为准。

- [ ] **状态归属**：列出每项配置、运行进度、授权、来源、待核对状态和最终回执的领域所有者，以及所有读写入口。状态转换与去重由同一服务持有。
- [ ] **入口解耦**：共享业务逻辑和插件实现通过领域协议、Registry/Hub 或窄门面调用。核心及领域服务禁止依赖 Chat Router、对话入口及其入口状态；Chat、API、UI 和自动化各自适配输入并调用公共能力。
- [ ] **授权与隔离**：在领域服务核验可信身份与作用域，插件按已授权动作执行；逐一检查公开、私有和其他独立入口之间仅传递获准的状态、材料和回执。
- [ ] **启停与恢复**：检查已停用插件在所有入口停止执行，已确认和待核对记录仍可追溯；异常、超时、无效输出及恢复后的健康和业务状态可独立验证。复用领域的取消、重启和续跑契约。
- [ ] **守卫与反向验收**：将受影响的行为、依赖边界与字段覆盖对应到[验收流程](verification.md)中的测试入口，验证双向同步、权限撤回和独立插件失败后的实际状态。

### 实施步骤

1. 先列出协议上的所有实现与调用点、实际持久状态、前端/API/Chat/自动任务的对应工作流。对于新增可选能力，用明确版本、capabilities、专门扩展协议或有默认值的字段表达，现有插件应能沿已有合法调用工作。
2. 在 L0 定义跨层公共输入输出型别，使用 `StrictModel` 及域内校验。领域服务处理审批、授权、风控、数据绑定和状态迁移，插件作为适配器返回明确可核验结果。程序集只在装配入口依赖具体实现。避免维护与协议并行的字段表、裸 `dict` 跨入口默认值或调用端按具体 ID 回退。
3. 修改已持久化模型、settings 或 registry 配置时，考虑老行/default、用户覆盖、未执行/正在执行/等待回执任务。用可重复的迁移保留数据与身份，显式操作才扩大作用域；源许可、已确认回执和角色关联可以追溯。
4. 领域控制字段复用 `src/tuber_studio/core/control_plane.py::ControlFieldSpec`，所属域 `control_specs.py` 为开关的权威目录，按 T0/T1/T2、支持的作用域和 Pydantic 绑定声明。插件 `config_schema` 描述插件自身配置，业务控制权限继续由控制面负责。生命周期包括 overrides/schedules、授权撤回和失效后的真实状态，不在前端或 Router 私建分散表。
5. API 入口采用 `app/routes` 中的统一鉴权和错误信封。改变 Pydantic 或 API 合同后重生 OpenAPI 及 `frontend/src/shared/api/schema.d.ts`；前端从该类型与 `shared/api/client.ts` 适配输入，长任务/发送后按服务实态刷新。
6. 针对协议新增字段和多入口能力，在 `tests/architecture/`、`tests/core/` 或所属域测试加入轻量契约守卫，验证所有实现仍接受合法输入，所有入口保存、读回的状态一致。不要仅靠对源码字符串的匹配来证明运行时行为。

## 接入骨架示例

以下为一个只有本地只读观察能力的最小示例，使用真实协议名称。把 `read_fact` 注入该领域的已核验只读服务，按实际来源补上 `evidence`、去重键、账号/角色和时间。它说明接入面，无须将示例插件纳入生产注册。

```python
from tuber_studio.core.observations import ObservationContext, ObservationItem
from tuber_studio.core.plugins import PluginHealth, PluginMeta


class LocalFactSource:
    meta = PluginMeta(
        id="local_fact", domain="observation", name="本地事实观察",
        default_enabled=False, capabilities=["collect"],
    )

    def __init__(self, read_fact):
        self.read_fact = read_fact

    def health(self):
        return PluginHealth(plugin_id=self.meta.id, domain="observation", enabled=True, status="ready")

    async def collect(self, ctx: ObservationContext) -> list[ObservationItem]:
        fact = self.read_fact(ctx.character_id, ctx.account_id)
        if fact is None:
            return []
        identity = f"local_fact:{fact['id']}"
        return [ObservationItem(
            id=identity, source_plugin_id=self.meta.id, kind="system_evolution",
            scope="owner", title=fact["title"], plain_fact=fact["text"],
            evidence={"source_id": fact["id"]}, self_relevance=0.6, novelty=0.4,
            surface_policy="silent_store", dedup_key=identity,
            occurred_at=fact["occurred_at"], observed_at=ctx.now_ts,
            account_id=ctx.account_id, character_id=ctx.character_id,
        )]
```

真实注册在 `register_builtin_observation_plugins` 或 `app/plugin_wiring.py`，从已有 runtime 注入只读依赖。模型读取事实经过 `ObservationPluginRegistry` 与 ObservationLedger 的范围和安全校验。下列执行骨架用于普通 registry 的新分派；有 `collect_all` 等业务方法时复用该方法。

```python
for implementation in registry.enabled_plugins():
    outcome = await registry.arun_isolated(
        implementation.meta.id, implementation.collect, context,
        timeout_seconds=20.0,
    )
    if outcome.ok:
        # 在拥有结果契约的领域方法验证每项模型并记录。
        consume_observations(outcome.result)
    else:
        record_plugin_failure(implementation.meta.id, outcome.error)
```

如果接入的是已有 ZIP、清单、GitHub 目录等素材来源，先检查 `persona/assets/harvester/sources` 提供的能力。一个可复用的已核验图包清单可写为：

```json
{
  "sources": {
    "pack": {
      "author": "素材作者",
      "revision": "release-v1",
      "license": {"name": "实际许可名", "url": "https://example.com/license"}
    }
  },
  "entries": [
    {
      "file": "wave.gif",
      "title": "挥手",
      "emotions": ["cheerful"],
      "credit": "pack",
      "source": "https://example.com/assets/wave.gif",
      "usage_scope": "interaction_only"
    }
  ]
}
```

真实文件、来源和许可需核对后使用。工作台 ZIP 导入或 `POST /api/v1/persona/memes/import-pack` 的 `auto_approve=false` 会保留审核流程；已核验清单可采用 `trust_manifest`，其他用多帧视觉重标。新增媒体来源类型才实现 `MemeSourcePlugin`，仍沿统一收件箱和校验。
