# 工作站部署交接

> 本文件仅记录工作站当前接手状态、镜像基线与运维边界；架构契约与历史里程碑由 `docs/specs/` 与 Git 历史维护。

## 当前运行基线（`2026-12-06` · `a1b61a9e`）

| 组件 / 目录 | 当前接手状态 |
| --- | --- |
| **主仓 `<code-root>/Tuber_Studio`** | Git 与远程 `origin/main` 同在 [`a1b61a9e`](https://github.com/4everWZ/Tuber_Studio/commit/a1b61a9e36712a92d83b7bab696dcb926e9d3913)。Docker 经 `deploy/omni/Dockerfile` 构建 `tuber-studio-core:a1b61a9e`（内嵌 Vite 编译的 `src/tuber_studio/web_dist/`），与 `studio-edge`（Nginx IP HTTPS `/dafeiyu/` 入口）及 `reading-worker` 一并处于 `Up / healthy`。[Deploy Compose](../deploy/omni/README.md) · [部署指南](guides/deployment.md) |
| **推理与双工 `<code-root>/omni-avatar-api`** | 独立服务仓承载 Omni 网关、文本 LLM（`llm-default`）、Omni 全双工（`/v1/realtime`）、参考朗读 TTS（`/v1/audio/speech`）、ASR 与生图容器。Core 通过环境变量及 `<state-root>/secrets/` 应用凭据接入。[Omni API 接入契约](specs/foundation/omni-deployment.md) |
| **业务卷与隔离备份 `<state-root>`** | 持久化 SQLite（`/data/business/studio.sqlite3`）挂载于独立业务卷，`PRAGMA integrity_check = ok`。重要升级前快照均留存于 `<state-root>/backups/`（含 `before-27b-overhaul.sqlite3`、`before-40d92f21.sqlite3`、`before-e093db67.sqlite3`、`before-25ba3989.sqlite3`、`before-a1b61a9e.sqlite3` 与对应 `deployment.env` 备份）；环境配置与证书存放于 `<state-root>/`。 |

## 运营与安全当前态

- **自主运营与自动化开关：** `operations` 处于停止态（`state = "off"`、`operations_policy.enabled = False`），全部 `*_auto_publish` 与私信 `auto_send` 保持关闭，历史活跃定时覆盖为空（`active_overrides = {}`），仅保留一条既有的每日巡检排班定义；`account_writes` 维持安全零新增基线。
- **安全配额口径：** `OperationsControl` 与 `BrowsingPolicy` 已通过控制面单一事实源对齐，当前工作站安全限额为 `max_per_hour = 5`、`max_per_day = 25`、`min_comment_interval_seconds = 180`、`max_replies_per_video = 3`（用户填写 `0` 表示该项不限）。
- **控制面与工作台验收态：** 四域控制面（`live`/`operations`/`persona`/`system`）、确认卡取消流（`control-cancel`）、`/ws/overlay` 管理员直连鉴权、`#live-scene`/`/overlay` 立绘居中对齐、独立网页展示时区偏好及 `/api/v1/operations/messages` 轻量响应已于工作站真实浏览器端到端核验通过。

## 后续接手运维提示

1. **沙盒阅读器镜像备注：** 当前工作站运行中的 `dafeiyu-studio-reading-worker-1`（`healthy`）沿用 `2026-11-19` 构建镜像；若后续调整 `deploy/omni/reading-worker/` 或 `src/tuber_studio/agent/creative/browser_chromium.py`，同步以最新主线重构建该镜像。
2. **B 站外发出口与代理：** 若启用真实 B 站发评并涉及海外出口风控，发评专用可选代理配置 `BILIBILI_COMMENT_PROXY` 仅作用于 B 站发评链路，推理、看片抽帧与 WebUI 维持直连。[代理对照结果](../evaluations/results/avalon-fingerprint-egress-ab-20261129.md) · [数据迁移与恢复](specs/foundation/distributed-runtime.md#迁移备份与恢复)
3. **上线前必做：** 每次重构建或切换前先用 `sqlite3.Connection.backup` 留存新提交编号快照并保留原有历史备份；未闭环实测按 [当前计划](plans/current.md) 在受控窗口内逐项推进。
