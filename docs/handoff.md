# 工作站部署交接

> 本文件仅记录工作站当前接手状态、镜像基线与运维边界；架构契约与历史里程碑由 `docs/specs/` 与 Git 历史维护。

## 当前运行基线（`2026-12-15` · 全仓 Everything-Plugin 底座、真实见闻、图库/LoRA 视觉路由与 Code Video 插件化 · `3c368275`）

| 组件 / 目录 | 当前接手状态 |
| --- | --- |
| **主仓 `<code-root>/Tuber_Studio`** | 本地 `main` 已合入四期演进提交（`c1f6916e`、`6cca0727`、`83533262`、`3c368275`）并推送至 `origin/main`，工作站检出经本地临时 `git bundle` 快进同步至 `3c368275`。Docker 经 `deploy/omni/Dockerfile`（`--target workstation`）构建 `tuber-studio-core:3c368275`（内嵌最新 `web_dist/`）并完成 `tuber-core` / `studio-edge` / `reading-worker` 全栈重创建，三容器均处于 `Up (healthy)`。[Deploy Compose](../deploy/omni/README.md) · [部署指南](guides/deployment.md) · [LoRA 适配器与解耦指南](guides/lora-adapters.md) · [真实活人感离线评测](../evaluations/operations/grounded_sightings_eval.py) |
| **推理与双工 `<code-root>/omni-avatar-api`** | 独立服务仓 `feat/workstation-low-vram` 与 `main` 均快进合入 `91523be` 并推送至 `origin`（保持与远端 `0/0` 同步，保留 `omni-api-images:before-91523be` 与 `omni-api-gateway:before-91523be` 回退镜像标签）。新增角色/底模无关的 `ImageBackend`、`AdapterRegistry`、`Flux2KleinBackend`（多画幅与任务级按需 LoRA 挂载/卸载）、`GET /v1/images/capabilities` 与扩展 `POST /v1/images/jobs`；`omni-images` 与 `omni-gateway` 已 `--no-deps` 重构建并处于 `Up (healthy)`，`llm-engine` / `omni-engine` / `omni-tts` / `omni-asr` 保持不中断运行；Core 通过 `/run/secrets/omni_gateway_core` 实测 `/v1/images/capabilities`（`backend = "flux2_klein"`、5 档画幅、`max_adapters = 2`、`adapters = []`）及 `providers/check` 前后台均 `available: true`（`context_tokens = 131072`）。[Omni API 接入契约](specs/foundation/omni-deployment.md) |
| **业务卷与隔离备份 `<state-root>`** | 持久化 SQLite（`/data/business/studio.sqlite3`）挂载于独立业务卷，`PRAGMA quick_check = ok`。本次重构建切换前已停机确认无 `-wal`/`-shm` 后留存静止库冷备 `<state-root>/backups/pre-plugins-3c368275-20261215T074013Z.sqlite3`（`558,821,376` bytes、`chmod 600`、`PRAGMA integrity_check = ok`、`account_writes = 2457`）及 `deployment.env-before-3c368275-20261215T074013Z`（较早快照 `pre-m2-stream-6ed0377d-20261215T011706Z.sqlite3` 等保留回退基线）。 |

## 运营与安全当前态

- **自主运营与自动化开关：** `operations` 处于停止态（`state = "off"`、`policy.enabled = False`），全部 `*_auto_publish`（含 `video_coin_auto_publish`，T2）与私信 `auto_send` 保持 `False`，`active_overrides = {}`；写入事务基线保持 `account_writes = 2457`（平台写入零新增）。
- **安全配额口径：** `OperationsControl` 与 `BrowsingPolicy` 已通过控制面单一事实源对齐，当前工作站安全限额为 `max_per_hour = 5`、`max_per_day = 25`、`min_comment_interval_seconds = 180`、`max_replies_per_video = 3`（用户填写 `0` 表示该项不限）。
- **控制面与工作台验收态：**
  - 四域控制面（`live`/`operations`/`persona`/`system`，含 `system.plugins`、`system.plugin_toggle`、`persona.observations.*` 与 `persona.embodiment.*` 等受控字段，全量覆盖守卫通过）、Everything-Plugin 9 个注册域共 `40` 个已装配插件（`fictional_life` 默认关闭、`errors = []`）、6 套 `VisualChannelProfile`、双轨日报、FTS5 表情包检索与 `VisualDirector` 分层路由已正式上线；后续可直接向 `OMNI_IMAGE_ADAPTERS_DIR` 挂载 `chibi`/`mature` LoRA 适配器。
  - 已完成 `3c368275` + `91523be` 实机部署后只读验收：`/api/v1/operations/automation` 返回 `state = "off"`（`policy.enabled = False`）、`/api/v1/system/plugins` 返回 `200`（9 域 40 插件、`errors = []`、`fictional_life.default_enabled = False`）、`/api/v1/system/channels/profiles` 返回 `200`（6 渠道画像）、`/api/v1/agent/observations` 与 `/api/v1/agent/digest/today` 返回 `200`、`/api/v1/persona/embodiment/whale` 返回 `200`（`active_form = "q"`、`active_outfit_id = "default_q_maid"`、`visual_self_anchor_enabled = True`）、`/api/v1/persona/embodiment/image-adapters` 返回 `200`（`backend_id = "flux2_klein"`、`gateway_available = True`、`adapters = []` 与参考图平滑回退提示）、`POST /api/v1/system/providers/check` 前后台均 `available: true`（`131072`）；工作站 HTTPS `#characters` → `#oc-tab-wardrobe` 无头 Chromium 登录确认 `#wardrobe-visual-self-anchor` 默认勾选、`#wardrobe-new-adapter` 下拉与未挂载 LoRA 回退提示可见（零控制台/页面/HTTP 报错），且只读 SQLite 复核 `quick_check = ok`、`account_writes` 保持 `2457`。

## 后续接手运维提示

1. **沙盒阅读器镜像：** 本次随 `e23e5986` 一并重构建了 `dafeiyu-studio-reading-worker-1`（`healthy`）；若后续调整 `deploy/omni/reading-worker/` 或 `src/tuber_studio/agent/creative/browser_chromium.py`，继续同步重构建该镜像。
2. **B 站外发出口与代理：** 若启用真实 B 站发评并涉及海外出口风控，发评专用可选代理配置 `BILIBILI_COMMENT_PROXY` 仅作用于 B 站发评链路，推理、看片抽帧与 WebUI 维持直连。[代理对照结果](../evaluations/results/avalon-fingerprint-egress-ab-20261129.md) · [数据迁移与恢复](specs/foundation/distributed-runtime.md#迁移备份与恢复)
3. **上线前必做：** 每次重构建或切换前先用 `sqlite3.Connection.backup` 留存新提交编号快照并保留原有历史备份；未闭环实测按 [当前计划](plans/current.md) 在受控窗口内逐项推进。
