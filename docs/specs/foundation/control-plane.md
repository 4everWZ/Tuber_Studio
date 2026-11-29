# 统一控制面与风险分层规范（Control Plane）

本文档定义 Tuber Studio 面向对话控制、工作台界面与定时排班的统一控制面（Control Plane）架构、风险分级（`T0` / `T1` / `T2`）、Base + Override 临时覆盖生命周期、两阶段路由编译（Stage-1 / Stage-2）以及防漂移架构守卫。

## 一、四层架构职责

控制面沿全仓单向分层 DAG（`L0 core -> L1 infra -> L2 persona -> L3 {live, operations, persona, agent} -> L4 app`）组织，严禁在路由层、Chat Router 或前端私自维护分散的字段白名单：

| 分层 | 模块定位 | 核心职责 |
| --- | --- | --- |
| **L0 原语层** | `src/tuber_studio/core/control_plane.py` | 定义零内部依赖的契约类型：`RiskTier`、`ControlScope`、`ControlDomain`、`ControlKind`、`ControlFieldSpec`、`ControlOp`、`ControlBatch`、`ControlDiffItem`、`BlockedT2Item`、`ControlPlanPreview`、`ControlExecutionReceipt`、`ControlUndoResult`、`DomainControlProvider` 协议，以及 `compute_scope_hash` / `merge_effective_dict`。 |
| **L3 领域声明与覆盖层** | 各业务域 `control_specs.py`（经 `<domain>/facade.py` 暴露）与 `overrides.py` / `schedules.py` | 各业务域声明 `ControlFieldSpec`（含风险分级、允许作用域与 `model_binding`）及 `*_INTERNAL_ONLY_FIELDS` 说明；管理 `Base + Override` 叠加读取、预设宏展开与场次/排班自动清理。P0 率先覆盖 `live`（`LiveControlProvider`）与 `system`（`SystemControlProvider`）。 |
| **L3 控制引擎与路由层** | `src/tuber_studio/agent/control/` 与 `agent/chat/` | `ControlRegistry` 聚合各域 Provider；`ControlPlaneEngine` 负责宏展开、T2 拆出拦截、Pydantic 校验、乐观锁校验、批内失败逆序回滚、`control_audit` 落库与防漂移撤销；`compiler.py` 负责 Stage-2 按域按需编译。 |
| **L4 HTTP 与前端同步层** | `app/routes/control.py`、`app/routes/live.py`、`frontend/src/` | 暴露 `/api/v1/control/*` 与 `/api/v1/agent/chat/turns/{request_id}/control-confirm`，返回融合后的生效状态与 `active_overrides`；前端渲染 `ControlBatchCard`、`SessionOverrideBanner`，并通过 SSE `control_updated` + `tuber:control-sync` 同步各工作台。 |

> **依赖边界提示：** `agent/` 仅通过 `live.facade`（及后续 `operations.facade` / `persona.facade`）获取 `DomainControlProvider`，禁止直接导入其他 L3 域内部的 `control_specs.py`。

## 二、T0 / T1 / T2 风险分级

所有控制项必须在所属域的 `control_specs.py` 中显式声明 `risk_tier`（必要时可由 `resolve_risk_tier(target, value, params)` 按值动态升级）：

| 等级 | 语义边界 | 执行方式 | 前端卡片与操作 |
| --- | --- | --- | --- |
| **T0（安全可逆）** | 场景布局、OC 变体、展示开关、点歌音量/限流、小游戏微调参数、场次预设等只影响局部表现或可无损撤销的配置。 | 预览校验后立即落库并记录 `control_audit`。 | `control_receipt`：展示作用域徽标（`仅本次有效` / `永久设置`）、Before → After 差异表、被拦截的 T2 跳转链接，以及带漂移校验（409 提示）的「撤销本次改动」按钮。 |
| **T1（高影响 / 启停 / 排班）** | 启动直播会话（`session.start`）、创建定时排班（`schedule.create`）等触发真实会话状态切换或定时任务的动作。 | 生成 `ControlPlanPreview` 并绑定 `optimistic_scope_hash`，暂停等待号主确认。 | `control_confirmation`：支持双作用域切换（`仅本次有效` / `永久设置`）、逐项勾选框、Before → After 差异列表、「确认执行所选项」与「刷新状态」按钮。 |
| **T2（高危 / 凭据 / 自动发布 / 清库）** | 所有 `*_auto_publish` / `auto_send` 自动外发开关、Gateway/API 凭据、B 站登录、号主绑定、清库、全局记忆/历史主开关。 | **严禁经聊天自动或半自动执行**；混合批次中将 T2 操作拆入 `blocked_t2_ops`，附带跳转入口；纯 T2 请求直接拦截。 | 在 `control_receipt` / `control_confirmation` 中以未执行提示展示，或渲染独立 `control_t2_blocked` 卡片，引导前往 `#settings` / `#automation` / `#accounts`。 |

## 三、Base + Override 生命周期

为区分「今晚这场临时改一下」与「以后默认都这样」，控制面将持久配置（**Base**）与临时覆盖（**Override**）隔离：

1. **三类作用域（`ControlScope`）：**
   - `persistent`：直接写入领域持久配置（Base）。
   - `session`：写入 SQLite `live_session_overrides`（或其他域对应的 overrides 表），重启后仍可从 SQLite 恢复；若当前尚未开播则暂存（staged），在 `control("start")` 开播时激活。
   - `schedule`：随 `live_schedules.session_override` 保存（校验时拒绝未知键与 T2 键）；在排班窗口进入激活期时自动写入 Override 层。
2. **生效读取与工作台编辑规则：**
   - 读取状态接口（如 `/api/v1/live/status`、`/scene`、`/scene/layout`、`/rundown`、`/interactive-rules`、`/fine-settings`）统一返回 `merge_effective_dict(base, overrides)` 后的生效状态，并附带 `active_overrides`。
   - 当 `active_overrides` 非空时，工作台页面发起的常规变更默认写入当前激活的 Override 层（不污染持久 Base），除非调用方显式指定 `scope="persistent"`。
   - 工作台顶部挂载 `SessionOverrideBanner` 显示「当前处于临时覆盖模式（仅本次直播 / 排班有效，不影响默认配置）· 已覆盖 N 项 · [恢复默认]」，点击可调用 `DELETE /api/v1/control/overrides/{domain}` 立即恢复默认配置并广播 `control_updated`。
3. **自动清理与撤销边界：**
   - 直播结束（`control("stop")`）或排班窗口结束时，自动清空 `live_session_overrides`，刷新 Overlay 场景并同步 `online_songs` / `rundown`。
   - Undo（`POST /api/v1/control/audit/{batch_id}/undo`）仅还原可逆的配置/覆盖变更，且逐项校验 `current_value == recorded_after`（发生漂移返回 HTTP 409 冲突，绝不强行覆盖）；开播、建排班等不可逆动作拒绝经 Undo 停播或删排班。

## 四、Stage-1 / Stage-2 两阶段路由与编译

1. **Stage-1 保持窄路由集（工具数 ≤ 7）：** 前台路由模型仅感知统一的控制入口（如 `configure_control`）以及领域概览，不把几十个细粒度配置项塞入 Stage-1 schema，避免工具膨胀和跨分支误路由。
2. **Stage-2 按域编译（`agent/control/compiler.py`）：**
   - 仅提取目标 `domains` 的精简字段目录（`registry.domain_schema(domains)`）与当前生效快照（`registry.snapshot(runtime, domains, scope=...)`）。
   - 当 `scope_hint == "auto"` 时，根据时效线索（如「今晚」「这场」「这次」「临时」「等会」）推断 `session` / `schedule`，否则回落到 `persistent`。
   - 产出严格校验的 `ControlBatch`，交由 `ControlPlaneEngine.preview_batch()` 展开预设宏（例如 `chat_only` / `karaoke` / `game`，预设置前、同批显式字段覆盖预设）并完成分级拆包。

## 五、新增或修改配置项检查清单（防漂移守卫）

每次新增或修改业务开关、配额、预设、场次或排班配置时，必须按以下清单同步完成：

1. **模型与绑定：** 在对应 Pydantic 模型定义字段约束（优先 `StrictModel` / `ConfigDict(extra="forbid")`）。
2. **领域声明：** 在所属域的 `control_specs.py` 新增 `ControlFieldSpec`（明确 `risk_tier`、`allowed_scopes`、`model_binding="ClassName.field_name"` 与 `settings_href`）；若该字段确属内部运行态/系统元数据而不可控，必须在 `*_INTERNAL_ONLY_FIELDS` 写明非空理由。
3. **强制 T2 守卫：** 任何涉及自动发布/自动发送（`*_auto_publish` / `auto_send`）、凭据、账号登录、绑定或清库的字段，必须声明为 `risk_tier="T2"`。
4. **生命周期接入：** 若字段允许 `session` 或 `schedule` 作用域，需接入对应域的 `overrides` 叠加读取、`stop`/窗口结束清理及排班校验逻辑。
5. **反射测试验证：** 运行 `uv run --locked pytest tests/architecture/test_control_plane_coverage.py` 与 `tests/architecture/test_layer_boundaries.py`，确认全字段覆盖率为 100% 且无越层导入。
