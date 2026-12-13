# 工作站部署交接

> 本文件仅记录工作站当前接手状态、镜像基线与运维边界；架构契约与历史里程碑由 `docs/specs/` 与 Git 历史维护。

## 当前运行基线（`2026-12-14` · M1–M4 身份/消息中心/直播世界状态/抗模板与工作站同步主线 · `e23e5986`）

| 组件 / 目录 | 当前接手状态 |
| --- | --- |
| **主仓 `<code-root>/Tuber_Studio`** | 工作站检出通过本地 `git bundle` 同步至 `main`（M1–M4 文档/CI 基线 `21030b87` + 实机缺陷修复 `e23e5986`）。Docker 经 `deploy/omni/Dockerfile` 重构建 `tuber-studio-core:e23e5986`（内嵌 Vite 编译的 `src/tuber_studio/web_dist/`），与同批重构建的 `dafeiyu-studio-reading-worker-1` 及重建后的 `studio-edge`（Nginx IP HTTPS `/dafeiyu/` 入口）均处于 `Up / healthy`。[Deploy Compose](../deploy/omni/README.md) · [部署指南](guides/deployment.md) · [M1–M4 同步验收实录](../evaluations/results/20261214-m1-m4-workstation-sync.md) |
| **推理与双工 `<code-root>/omni-avatar-api`** | 独立服务仓承载 Omni 网关（`http://omni-gateway:8000`）、文本 LLM（`llm-default`）、Omni 全双工（`/v1/realtime`）、参考朗读 TTS（`/v1/audio/speech`）、ASR 与生图容器。Core 通过环境变量及 `<state-root>/secrets/` 应用凭据接入，`providers/check` 实测前后台均为 `available: true`（`context_tokens = 131072`）。[Omni API 接入契约](specs/foundation/omni-deployment.md) |
| **业务卷与隔离备份 `<state-root>`** | 持久化 SQLite（`/data/business/studio.sqlite3`）挂载于独立业务卷，`PRAGMA integrity_check = ok`。本次升级前已留存只读热备 `<state-root>/backups/pre-m1-m4-21030b87-20261213T185630Z.sqlite3`（`PRAGMA integrity_check = ok`）及对应 `deployment.env` 备份；旧镜像 `tuber-studio-core:975ae47e` 仍保留于工作站镜像库作快速回退。 |

## 运营与安全当前态

- **自主运营与自动化开关：** `operations` 处于停止态（`state = "off"`、`operations_policy.enabled = False`），全部 `*_auto_publish`（含 M2 新增 `video_coin_auto_publish`，T2）与私信 `auto_send` 保持 `False`，`active_overrides = {}`；`account_writes` 维持安全零新增基线（`2452`）。
- **安全配额口径：** `OperationsControl` 与 `BrowsingPolicy` 已通过控制面单一事实源对齐，当前工作站安全限额为 `max_per_hour = 5`、`max_per_day = 25`、`min_comment_interval_seconds = 180`、`max_replies_per_video = 3`（用户填写 `0` 表示该项不限）。
- **控制面与工作台验收态：**
  - 四域控制面（`live`/`operations`/`persona`/`system` 共 `212` 条 `ControlFieldSpec`）、确认卡确认/取消流（`control-confirm`/`control-cancel`）、`/ws/overlay` 管理员直连鉴权、`#live-scene`/`/overlay` 立绘居中对齐及独立网页展示时区偏好稳定运行。
  - M1–M4 交付项及工作站实机修复（`e23e5986`）：6 层身份识别与社交图谱缓存、B 站账号实时统计（`/api/v1/account/stats` 修复了关闭态下沿用已关闭 `browsing.adapter` 的客户端问题）、统一消息中心（`/api/v1/operations/messages-center` 修复了关闭态下读取不存在 `account_svc` 导致返回空列表问题，并严格隔离私信正文仅返回 `dm_count`）、关注草稿人工审批（`/api/v1/operations/follow-drafts`）、M3 直播世界状态投影与单轮决策（`live/options.py` 内联 `$defs` 修复真实 vLLM/Omni `structural_tag` HTTP 400）、M4 前缀缓存稳定化/反模板/每日作息（`/api/v1/persona/daily-routine`）/媒体防幻觉/心跳巡检与防打扰退订，均已通过工作站实时接口、隔离容器实连 Omni 网关及真实 Chromium 浏览器端到端验收。

## 后续接手运维提示

1. **沙盒阅读器镜像：** 本次随 `e23e5986` 一并重构建了 `dafeiyu-studio-reading-worker-1`（`healthy`）；若后续调整 `deploy/omni/reading-worker/` 或 `src/tuber_studio/agent/creative/browser_chromium.py`，继续同步重构建该镜像。
2. **B 站外发出口与代理：** 若启用真实 B 站发评并涉及海外出口风控，发评专用可选代理配置 `BILIBILI_COMMENT_PROXY` 仅作用于 B 站发评链路，推理、看片抽帧与 WebUI 维持直连。[代理对照结果](../evaluations/results/avalon-fingerprint-egress-ab-20261129.md) · [数据迁移与恢复](specs/foundation/distributed-runtime.md#迁移备份与恢复)
3. **上线前必做：** 每次重构建或切换前先用 `sqlite3.Connection.backup` 留存新提交编号快照并保留原有历史备份；未闭环实测按 [当前计划](plans/current.md) 在受控窗口内逐项推进。
