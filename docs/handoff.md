# 工作站部署交接

> 本文件仅记录工作站当前接手状态、镜像基线与运维边界；架构契约与历史里程碑由 `docs/specs/` 与 Git 历史维护。

## 当前运行基线（`2026-12-16` · 桌面感知入口、WorkbenchCompanion、`Aqua 0.3.0` 共享运行包与双语 README 同步 · `8aed2a3f` / `d4b1ebc9`）

| 组件 / 目录 | 当前接手状态 |
| --- | --- |
| **主仓 `<code-root>/Tuber_Studio`** | 本地 `main` 已同步合入桌面感知接口、`WorkbenchCompanion`、内嵌 Aqua Pets 共享运行包 `0.3.0`（源提交固定 `6fbdbcae74cec34a4bd71ea2447b2c27f4314222`）及双语 README 演进提交（`16ad5af6`..`d4b1ebc9`，并已清理历史提交者署名及 5 个已合入 `swarm-*` 分支）并同步至工作站检出。工作站运行镜像为 `tuber-studio-core:00b7c193`（与提交 `8aed2a3f` 代码树逐字节一致，已追加同指镜像标签 `tuber-studio-core:8aed2a3f` 且不重建容器，继续保留 `tuber-studio-core:3c368275` 回退标签），`tuber-core` / `studio-edge` / `reading-worker` 三容器均处于 `Up (healthy)`。[Deploy Compose](../deploy/omni/README.md) · [部署指南](guides/deployment.md) · [LoRA 适配器与解耦指南](guides/lora-adapters.md) · [真实活人感离线评测](../evaluations/operations/grounded_sightings_eval.py) |
| **推理与双工 `<code-root>/omni-avatar-api`** | 独立服务仓 `feat/workstation-low-vram` 与 `main` 同步至 `b3a9509`（在 `dbf4c9b` 之上更新双语 README 与架构说明），工作站检出已同步至 `b3a9509`；`omni-gateway`、`llm-engine`、`omni-engine`、`omni-tts`、`omni-asr`、`omni-images` 六容器保持不中断运行并全数处于 `Up (healthy)`。[Omni API 接入契约](specs/foundation/omni-deployment.md) |
| **业务卷与隔离备份 `<state-root>`** | 持久化 SQLite（`/data/business/studio.sqlite3`）挂载于独立业务卷，`PRAGMA quick_check = ok`。最近一次容器切换前已停机确认无 `-wal`/`-shm` 后留存静止库冷备 `<state-root>/backups/pre-aqua030-00b7c193-20261216T145157Z.sqlite3`（`560,418,816` bytes、`chmod 600`、`PRAGMA integrity_check = ok`、`account_writes = 2457`）及 `deployment.env-before-00b7c193-20261216T145157Z`（较早快照 `pre-plugins-3c368275-20261215T074013Z.sqlite3` 等保留回退基线）。 |

## 运营与安全当前态

- **自主运营与自动化开关：** `operations` 处于停止态（`state = "off"`、`policy.enabled = False`），全部 `*_auto_publish`（含 `video_coin_auto_publish`，T2）与私信 `auto_send` 保持 `False`，`active_overrides = {}`；写入事务基线保持 `account_writes = 2457`（平台写入零新增）。
- **安全配额口径：** `OperationsControl` 与 `BrowsingPolicy` 已通过控制面单一事实源对齐，当前工作站安全限额为 `max_per_hour = 5`、`max_per_day = 25`、`min_comment_interval_seconds = 180`、`max_replies_per_video = 3`（用户填写 `0` 表示该项不限）。
- **控制面与工作台验收态：**
  - 四域控制面（`live`/`operations`/`persona`/`system`）、Everything-Plugin 9 个注册域（`errors = []`）、6 套 `VisualChannelProfile`、双轨日报、FTS5 表情包检索、`VisualDirector` 分层路由、桌面感知接口与 `Aqua 0.3.0` 共享运行包已在线运行。
  - 已完成实机切换后只读验收：容器内环回 `GET /healthz` 返回 `200`，`GET /dafeiyu/static/aqua/version.json` 与工作站 HTTPS `https://<workstation-ip>:<port>/dafeiyu/static/aqua/version.json` 均返回 `version = "0.3.0"`、`sourceRevision = "6fbdbcae74cec34a4bd71ea2447b2c27f4314222"`，`GET /dafeiyu/` 返回 `200`，`GET /api/v1/operations/automation` 返回 `state = "off"`（`policy.enabled = False`），`GET /api/v1/system/plugins` 返回 `200`（`domains = 9`、`errors = None`），`GET /api/v1/persona/embodiment/whale`（`active_form = "q"`、`active_outfit_id = "default_q_maid"`）与 `GET /api/v1/agent/observations` 均返回 `200`；只读 SQLite 复核 `PRAGMA quick_check = ok`、`account_writes = 2457`。

## 后续接手运维提示

1. **沙盒阅读器镜像：** 若后续调整 `deploy/omni/reading-worker/` 或 `src/tuber_studio/agent/creative/browser_chromium.py`，继续随 `workstation` 目标镜像同步重构建 `reading-worker`。
2. **B 站外发出口与代理：** 若启用真实 B 站发评并涉及海外出口风控，发评专用可选代理配置 `BILIBILI_COMMENT_PROXY` 仅作用于 B 站发评链路，推理、看片抽帧与 WebUI 维持直连。[代理对照结果](../evaluations/results/avalon-fingerprint-egress-ab-20261129.md) · [数据迁移与恢复](specs/foundation/distributed-runtime.md#迁移备份与恢复)
3. **上线前必做：** 每次重构建或切换前先用 `sqlite3.Connection.backup` 留存新提交编号快照并保留原有历史备份；未闭环实测按 [当前计划](plans/current.md) 在受控窗口内逐项推进。
