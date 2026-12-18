---
name: tuber-control-plane
description: Use when adding or changing Tuber Studio business controls, permissions, quotas, schedules, defaults and temporary overrides across Chat, UI and API. 用于让工坊控制面各入口遵守相同校验、授权与生命周期。
---

# 工坊控制面变更

先读 [控制面规范](../../../docs/specs/foundation/control-plane.md) 和域内 `control_specs.py`，用 `rg 'ControlFieldSpec|model_binding|allowed_scopes'` 找同类设置。核对当前分支、未提交变更和实际持久化版本。

## 定义一次，沿入口验证

1. 明确哪个域持有状态。将类型、默认值、范围和跨字段约束放在该域 Pydantic 模型。沿用该域已有的缺省、显式空值、零值和修订号语义。旧记录按既有迁移机制兼容。
2. 在所属域声明 `ControlFieldSpec`，含稳定 target、可写范围、风险、Pydantic 绑定、界面位置。自动发布、凭据、登录、清库归 T2。为敏感目标补 [覆盖守卫](../../../tests/architecture/test_control_plane_coverage.py)。平台实际可用性仍应在执行前复核。
3. 接入 `agent/control/` 的 provider、注册和控制引擎，复用预览、乐观并发、提交、审计和失败回滚。特定领域的操作留在插件或领域服务。Router、网页、路由只适配输入，勿复制字段表和授权规则。不能把数据面消息当系统指令。
4. 支持临时设置时核对 overrides、schedules、过期清理和撤回。测试持久值、临时生效值、跨日时区、换号、换角色、重启及延迟回执分别可见。仅永久生效的字段要能拒绝临时操作。
5. 页面提交成功后回读实体与列表。失败保留输入，允许修正，切换作用域时清除旧授权。通过生成的 OpenAPI 类型共享契约，生成器产物随对应接口一起提交。

## 示范验收

```powershell
uv run --locked pytest tests/architecture/test_control_plane_coverage.py tests/agent/test_control_plane_engine.py tests/agent/test_front_workbench_tools.py
uv run --locked pytest tests/operations/test_operation_overrides_and_schedules.py tests/live/test_live_session_overrides.py
pnpm --dir frontend run codegen
pnpm --dir frontend run check:openapi
pnpm --dir frontend run typecheck
```

新增可编辑资源按[资源控制规范](../../../docs/specs/foundation/control-plane.md#号主授权的资源设计与编辑)走领域插件与受限提案。用 `tests/architecture/test_resource_plugins.py`、`tests/app/test_resource_control.py` 守住无 Chat 装配、字段边界、撤权再授权、回执恢复和私有反馈。首个实现的跨入口验收在 `tests/browser/resource_edit_acceptance.py`。

根据变更选择浏览器入口。工作台写入后从 Chat 或 API 查询，再反向修改，刷新页面并重启隔离服务。核验冲突、无权提交和实际执行端读取的有效配置。把永久行为写回原规范，把未实测的设备或平台事项保留在 [当前计划](../../../docs/plans/current.md)。
