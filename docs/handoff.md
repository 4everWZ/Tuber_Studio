# 工作站部署交接

> 本文件仅记录工作站当前接手状态、镜像基线与运维边界；架构契约与历史里程碑由 `docs/specs/` 与 Git 历史维护。

## 当前运行基线（`2026-12-15` · M2 常驻视觉锚定默认开启与多模态 SSE 真流式主线 · `6ed0377d`）

| 组件 / 目录 | 当前接手状态 |
| --- | --- |
| **主仓 `<code-root>/Tuber_Studio`** | 工作站检出通过本地临时 `git bundle` 同步至 `main`（`f9befb6a`..`6ed0377d`）。Docker 经 `deploy/omni/Dockerfile` 构建 `tuber-studio-core:6ed0377d`（内嵌最新 `web_dist/`）并完成 `tuber-core` / `studio-edge` / `reading-worker` 全栈重创建，三容器均处于 `Up (healthy)`。[Deploy Compose](../deploy/omni/README.md) · [部署指南](guides/deployment.md) · [OC 元认知 A/B 实测](../evaluations/results/20261215-oc-metacognition-ab.md) · [双脑全双工与记忆改造验收实录](../evaluations/results/20261214-dual-brain-duplex-and-memory.md) |
| **推理与双工 `<code-root>/omni-avatar-api`** | 独立服务仓承载 Omni 网关（`http://omni-gateway:8000`）、文本 LLM（`llm-default`）、Omni 全双工（`/v1/realtime`）、参考朗读 TTS（`/v1/audio/speech`）、ASR 与生图容器。工作站实测 `POST /llm/v1/responses` 已原生透传 `stream: true`（`response.output_text.delta` SSE）并兼容 `input_image`，服务端仓无需改动且 `feat/workstation-low-vram`（`3eb9f3a`）与 `main`（`ed7be28`）均与 `origin` 保持 `0/0` 同步；Core 通过环境变量及 `<state-root>/secrets/` 应用凭据接入，`providers/check` 实测前后台均为 `available: true`（`context_tokens = 131072`）。[Omni API 接入契约](specs/foundation/omni-deployment.md) |
| **业务卷与隔离备份 `<state-root>`** | 持久化 SQLite（`/data/business/studio.sqlite3`）挂载于独立业务卷，`PRAGMA integrity_check = ok`。本次重构建切换前已停机留存静止库热备 `<state-root>/backups/pre-m2-stream-6ed0377d-20261215T011706Z.sqlite3`（`558,821,376` bytes、`chmod 600`、`account_writes = 2457`）及 `deployment.env-before-6ed0377d-20261215T011706Z`（较早快照 `pre-embodiment-5ed4581b-20261215T004405Z.sqlite3` 等保留回退基线）。 |

## 运营与安全当前态

- **自主运营与自动化开关：** `operations` 处于停止态（`state = "off"`、`policy.enabled = False`），全部 `*_auto_publish`（含 `video_coin_auto_publish`，T2）与私信 `auto_send` 保持 `False`，`active_overrides = {}`；写入事务基线保持 `account_writes = 2457`（平台写入零新增）。
- **安全配额口径：** `OperationsControl` 与 `BrowsingPolicy` 已通过控制面单一事实源对齐，当前工作站安全限额为 `max_per_hour = 5`、`max_per_day = 25`、`min_comment_interval_seconds = 180`、`max_replies_per_video = 3`（用户填写 `0` 表示该项不限）。
- **控制面与工作台验收态：**
  - 四域控制面（`live`/`operations`/`persona`/`system` 共 `220` 条 `ControlFieldSpec`，含 `persona.embodiment.active_form`、`persona.embodiment.active_outfit_id`、`persona.visual_self_anchor_enabled` 3 项 T0 规格）、确认卡确认/取消流、`/ws/overlay` 管理员直连鉴权与独立网页展示时区偏好稳定运行；`DEFAULT_VISUAL_SELF_ANCHOR_ENABLED` 与多模态 `/llm/v1/responses` 逐字 SSE 流式（`read_responses_text_stream`）已正式上线。
  - 已完成 `6ed0377d` 实机部署后只读验收：`/api/v1/operations/automation` 返回 `state = "off"`（`policy.enabled = False`）、`/api/v1/persona/embodiment/whale` 返回 `200`（`active_form = "q"`、`active_outfit_id = "default_q_maid"`、`visual_self_anchor_enabled = True`）、`POST /api/v1/system/providers/check` 前后台均 `available: true`（`131072`）、工作站 HTTPS `#characters` → `#oc-tab-wardrobe` 无头 Chromium 登录确认 `#wardrobe-visual-self-anchor` 默认勾选（零控制台/页面/HTTP 错误），且 `account_writes` 保持 `2457`；同步在隔离 `--rm` 容器直连 `llm-default` 完成 224px M2 视觉锚定真流式 SSE 实测（`20` 条增量 delta、首字 `154.3 ms`、末字 `378.5 ms`、总计 `392.6 ms`、`usage = {prompt_tokens: 156, completion_tokens: 34}`）。

## 后续接手运维提示

1. **沙盒阅读器镜像：** 本次随 `e23e5986` 一并重构建了 `dafeiyu-studio-reading-worker-1`（`healthy`）；若后续调整 `deploy/omni/reading-worker/` 或 `src/tuber_studio/agent/creative/browser_chromium.py`，继续同步重构建该镜像。
2. **B 站外发出口与代理：** 若启用真实 B 站发评并涉及海外出口风控，发评专用可选代理配置 `BILIBILI_COMMENT_PROXY` 仅作用于 B 站发评链路，推理、看片抽帧与 WebUI 维持直连。[代理对照结果](../evaluations/results/avalon-fingerprint-egress-ab-20261129.md) · [数据迁移与恢复](specs/foundation/distributed-runtime.md#迁移备份与恢复)
3. **上线前必做：** 每次重构建或切换前先用 `sqlite3.Connection.backup` 留存新提交编号快照并保留原有历史备份；未闭环实测按 [当前计划](plans/current.md) 在受控窗口内逐项推进。
