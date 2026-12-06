# 架构决策记录：全仓分层重构与双管线演进

- **状态：** active
- **日期：** 2026-11-22
- **适用范围：** 后端 `src/tuber_studio/`、前端 `frontend/`、测试 `tests/`、评测 `evaluations/`、部署 `deploy/` 与检查工具 `tools/`

## 背景

在早期原型阶段，后端大量模块平铺于 `src/tuber_studio/` 根目录、核心逻辑集中在千行级单文件、`comments.py` 反向持有 B 站凭据、原生 JS 与分散 `/api/*` 缺少契约校验、测试文件相互导入桩类，导致自主运营双管线（主动探索与消息响应）及现代工作台演进受阻。

## 决策与取舍（D1–D11）

1. **D1 全仓库同构治理：** 同步重构 `src/tuber_studio/`、`frontend/`、`tests/`、`evaluations/` 与 `deploy/`、`tools/` 入口，避免局部重构造成新旧两套风格长期并存。
2. **D2 分层与双管线合并推进：** 先固定基线与架构边界，在 M1–M5 内合并完成全仓分层与双管线内核演进；正式业务库备份切换与工作站容器上线独立后置执行，保障线上业务数据安全。
3. **D3 五层混合严格 DAG：** 基础设施与基础域按 `L0 core → L1 infra → L2 persona` 垂直分层，高层业务在 `L3 {operations, live, agent}` 水平隔离，统一在 `L4 app` 装配；跨 L3 仅经 `L0` 协议、`L4` 注入或显式 `facade` 通信，避免引入重型 DI 容器同时阻断反向跨层依赖。
4. **D4 Clean Break（无旧文件垫片）：** 仅保留 `tuber_studio.app:create_app` 启动兼容入口；全仓模块、测试与 `/api/v1/*` 契约直接迁移，不保留重导出垫片或旧 `/api/*` 双写路由，代价是迁移期一次性全量改写引用，收益是彻底消除双重真相源。
5. **D5 巨文件拆细与千行约束：** 彻底拆分超千行热点模块并由 AST 守卫限制 `L3/L4` 单文件 `< 1000` 行，强制保持单一职责与可测性。
6. **D6 运营共享内核 + Discovery / Inbox 双管线解耦：** 在 `operations/kernel/` 下沉调度、凭据安全边界、`operation_claims` 原子认领、Inbox 优先租约、`direct_quota_reserve` 与证据池；将主动探索（`discovery/`）与消息响应（`inbox/`）隔离，使号主可 24h 单开 Inbox 并在风控退避期优先保全消息回应。
7. **D7 独立现代前端工程 `frontend/`：** 以 `pnpm + Vite + React 19 + TypeScript + CSS Modules + TanStack Query + Vitest/RTL` 取代原生 JS 静态页，支持 `<base href>` 子路径挂载，统一编译至 `src/tuber_studio/web_dist/` 供 FastAPI 与 Docker `web-build` 使用。
8. **D8 `/api/v1/*` + `{code, message, details}` + OpenAPI 类型链：** 所有 API 收敛为五大业务域加 `control` 控制面命名空间，导出 OpenAPI JSON 驱动前端 `schema.d.ts` 生成，并以 CI 检查防漂移。
9. **D9 测试同构与 `evaluations/results/` 路径稳定：** `tests/` 按分层重组并抽离公共桩至 `tests/support/` 禁止交叉导入；`evaluations/` 脚本按域整理，保留 `evaluations/results/` 与 `evaluations/cases/` 原路径以维持历史实测与文档链接可用。
10. **D10 零外部依赖 AST + ESLint 硬门禁：** 全部边界规则写入无第三方依赖的 Python AST 守卫（`tests/architecture/`）与 ESLint 规则，防止后续改动回流。
11. **D11 补充运维与模型分工裁定：**
    - **前台／后台／双工模型分工：** 文本前台（`chat_llm`，`enable_thinking=False`）与后台路由／运营（`Responses`、`operation_llm`）共用 `/llm/v1/*` 别名，Omni（`/v1/realtime`）专责全双工私有语音通话并通过共享 `runtime.tasks` 联动，避免同步长语音原始上下文。
    - **工作站构建与脱敏约定：** 工作站统一在 `<code-root>/Tuber_Studio` 构建运行，SQLite 挂载 `/data/business`，环境与备份隔离于 `<state-root>/{secrets,backups}`；所有入库文档与脚本由 `tools/check_release_privacy.py` 门禁。

## 后果

- 新增功能与边界调整遵循[仓库分层架构契约](../specs/foundation/architecture.md)与[统一控制面规范](../specs/foundation/control-plane.md)，受 CI 自动校验约束。
- 历史迁移步骤与逐阶段里程碑细节保留在 Git 历史及[总验收记录](../../evaluations/results/20261122-layered-refactor-dual-pipeline-acceptance.md)，不在主线文档重复维护。
