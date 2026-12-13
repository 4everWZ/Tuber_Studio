# M1–M4 工作站同步、实机与浏览器端到端验收报告 · 2026-12-14

本文档记录 `main` 分支从 `975ae47e` 演进至 M1–M4 交付基线 `21030b87` 并合入工作站实机发现修复 `e23e5986` 后，在工作站执行 **升级前热备、离线 bundle 同步、容器重构建与全链路实机/浏览器验收** 的实测结果。全程保持 `operations` 为 `off`、所有 `*_auto_publish` 与 `auto_send` 为 `False`，**真实平台写入增加量为 `0`**（`account_writes` 前后一致为 `2452`）。

---

## 一、升级前 SQLite 热备与代码同步

1. **升级前数据库一致性检查：**
   - 停止态只读核查 `<business-volume>` 下 `/data/business/studio.sqlite3`（`554,917,888` 字节）：`PRAGMA integrity_check = ok`、`account_writes = 2452`、`operations_policy.enabled = false`、`active_overrides = {}`。
2. **强制升级前 SQLite 热备：**
   - 在只读挂载业务卷的容器内通过 `sqlite3.Connection.backup` 生成 `<state-root>/backups/pre-m1-m4-21030b87-20261213T185630Z.sqlite3`（`554,917,888` 字节，权限 `0600`）与 `deployment.env-before-21030b87-20261213T185630Z`，并对备份文件执行 `PRAGMA integrity_check = ok`。
3. **本地 `git bundle` 同步（无 `git push`）：**
   - 分两步通过临时 `git bundle` 将 `<code-root>/Tuber_Studio` 从 `975ae47e` 快进同步至 `21030b87` 及最终修复提交 `e23e5986`（随后清理本机 `tmp/` 与工作站 `/tmp/` 临时 bundle 文件）。

---

## 二、Docker Compose 重构建与容器健康检查

使用工作站现网 Compose 栈（`app-compose.yml`、`workstation.compose.yml`、`<state-root>/workstation-local.compose.yml`、`app-business-data.compose.yml`、`reading-worker.compose.yml`，project=`dafeiyu-studio`，env=`<state-root>/deployment.env`）重构建并启动服务：

| 容器 | 镜像 | 状态 | 备注 |
| --- | --- | --- | --- |
| `dafeiyu-studio-tuber-core-1` | `tuber-studio-core:e23e5986` | `Up / healthy` | 内嵌最新前端 `web_dist/` |
| `dafeiyu-studio-reading-worker-1` | `dafeiyu-studio-reading-worker` | `Up / healthy` | 同批重构建 |
| `dafeiyu-studio-studio-edge-1` | `nginx:stable-alpine` | `Up / healthy` | `--no-deps --force-recreate` 重建以对接新 Core |

- `GET http://127.0.0.1:9020/healthz` → `200 {"status":"ok"}`
- `PRAGMA integrity_check` → `[('ok',)]`
- `account_writes` → `2452`（全程零新增）
- `GET /api/v1/operations/automation` → `state = "off"`、`policy.enabled = False`，`top_level_auto_publish` / `reply_auto_publish` / `comment_like_auto_publish` / `video_like_auto_publish` / `dynamic_like_auto_publish` / `video_fav_auto_publish` / `video_coin_auto_publish` 均为 `False`。

---

## 三、初轮实机验收暴露的问题与 `e23e5986` 修复闭环

在 `21030b87` 首次上机验收期间，真实工作站（`operations = off` 且 B 站账号已登录）与真实 Omni vLLM 网关联合实测发现 3 个静态/Mock 单测未触发的结构性缺陷，已由 `e23e5986` 根治并在工作站重构建复测通过：

1. **M3 直播 `structural_tag` 400 错误（`src/tuber_studio/live/options.py`）：** 当 `use_plugin_intent=True` 时，`LiveReply.model_json_schema()` 生成的 `$defs.LivePluginIntent` 被嵌套在 `oneOf[0]` 内而 `$ref` 指向根级 `#/$defs/LivePluginIntent`，真实 Omni/vLLM 网关返回 `400 Invalid structured_outputs structural_tag specification`。修复后通过 `_inline_json_schema_defs` 递归展开 `$defs/$ref`，实连 Omni 恢复 `200 OK`。
2. **M2 账号统计沿用已关闭适配器（`src/tuber_studio/infra/platforms/bilibili/account_stats.py` 等）：** `operations` 关闭时，开机凭据续期会关闭旧 `browsing.adapter`，导致 `GET /api/v1/account/stats` 报错 `Cannot send a request, as the client has been closed.`。修复后跳过已关闭或过期的 `browsing.adapter` 并优先使用活跃 `account.adapter`，`?refresh=true` 成功完成只读实时拉取与缓存。
3. **M2 消息中心关闭态账号解析缺失（`src/tuber_studio/operations/inbox/activity_feed.py`）：** `_context_for_tier` 误读不存在的 `browsing.account_svc`，导致 `operations = off` 时返回空列表和 `dm_count = 0`。修复后统一由 `_resolve_account_id` 解析 `bilibili_account`/`runtime.account`/缓存资料，成功展示已入库事件与私信会话计数。

---

## 四、`e23e5986` 复测结果（容器内单测 + 只读实时接口 + 隔离真网关 + 真浏览器）

### 1. 工作站容器内后端回归测试
- 在临时 `--rm` 容器（挂载仓库 `tests/` 与 `tools/` 只读）运行架构守卫与 M1–M4 回归测试（含 `test_layer_boundaries.py`、`test_control_plane_coverage.py`、`test_bilibili_feeds_and_stats.py`、`test_owner_recognition_and_social_graph.py`、`test_messages_center_and_routing.py`、`test_media_anti_hallucination_and_opt_out.py`、`test_live_world_state_and_decisions.py`、`test_live_room_runtime.py`、`test_gift_semantics_and_status_tool.py`、`test_anti_template_and_routine.py`、`test_heartbeat.py`）：**`135 passed`（0 failed）**。

### 2. 工作站 Core 只读与实时接口检查（`127.0.0.1:9020`）
- `GET /api/v1/control/catalog`：`200`，共 `212` 条 `ControlFieldSpec`，确认 `operations.browsing.video_coin_auto_publish` 为 `T2`（`allowed_scopes = ['persistent']`），`persona.daily_routine_enabled` 为 `T0`。
- `GET /api/v1/account/stats?refresh=true`：`200`，`available = True`、`stale = False`、`source = "live"`、`follower = 5`、`following = 3`、`archive_views = 53`、`total_likes = 12`、`recent_uploads = 2`、`partial = False`；二次查询 `GET /api/v1/account/stats` 命中缓存 `source = "cache"`、`stale = False`。
- `GET /api/v1/operations/messages-center`：`200`，在 `operations = off` 下正确解析当前登录账号，返回 `total = 143`（当前页 `30` 条，`kind` 含 `mention`/`reply`）、`dm_count = 9`、`private_href = "#messages"`（无私信正文泄露）。
- `GET /api/v1/operations/follow-drafts`：`200`，返回 `items = []`（无自动关注写入）。
- `GET /api/v1/persona/daily-routine`：`200`，`enabled = True`、`period = "深夜"`、`beat_key = "night"`。
- `POST /api/v1/system/providers/check`：`200`，`foreground` 与 `background` 均 `available = True`、`context_tokens = 131072`。

### 3. 隔离临时目录 + 真实 Omni 网关（`http://omni-gateway:8000`）
在完全隔离的 `--rm` 容器与独立 `/tmp/isolated_verify`（不挂载生产 `/data/business`）中验证：
- **Chats `instant_read("account_status")`：** 返回完整播报文案与 `card.type = "account_status"`（`available = True`）。
- **LiveSession 全链路（`allow_live_decisions=True`、`use_plugin_intent=True`、`allow_skip=True`）：**
  - `room_status_snapshot("account")` 正常输出账号状态快照；
  - Mock 号主弹幕、Mock 礼物事件、Mock 普通弹幕均由真实 Omni LLM + 参考朗读 TTS 生成并向 MockOverlay 下发 `play` 指令，未触发任何 `structural_tag` 400 错误；
  - `project_world_state` 正常投影 `recent_spoken` 与 `plugins`；
  - 针对刷屏测试弹幕调用 `generate_text_reply(..., allow_skip=True, allow_plugin_intent=True)`，真实 Omni 模型直接返回 `LiveSkipDecision(skip=True)`；
  - 验证 `_execute_live_plugin_intent` 与 `context_windows`：数据库 `SELECT COUNT(*) FROM context_windows WHERE mode LIKE 'live:%'` 为 **`0`**（零历史膨胀/压缩写入）。

### 4. Playwright 无头 Chromium 浏览器实测（HTTPS `/dafeiyu/` 与 `/overlay`）
- 登录工作台并进入 `渠道活动 -> 消息中心`：
  - `消息中心` 页签 `aria-selected = "true"`，`消息中心列表` 区域可见且渲染真实入站数据（共 `143` 条、私信 `9` 条，`mc_text_len = 1881`）；
  - 账号统计卡片正常展示实时粉丝数/关注数/获赞/总播放量/未读摘要（无缓存降级告警）；
  - `/api/v1/account/stats`、`/api/v1/operations/messages-center`、`/api/v1/operations/follow-drafts`、`/api/v1/operations/automation` 全部返回 `200`；
  - 登录后主工作台页面 `console.error = []`、`pageerror = []`（零报错）。
- 打开 `/dafeiyu/overlay?token=<overlay-token>`：
  - 成功建立 `/ws/overlay` WebSocket 连接；
  - 页面 `console.error = []`、`pageerror = []`（零报错）。
