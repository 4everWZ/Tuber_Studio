# 时间观念增强、工作站真实运营与三轮端到端测试修复实录 · 2026-12-14

本文档记录从基线 `e257c3bd` 出发，完成 **角色时间观念增强（`1f0943f0`）**、**工作站受控真实运营** 及 **3 轮 `/run-workflow` 全域 UI-to-Backend 实机端到端测试与修复闭环（最终提交 `af115a8f`）** 的全过程与实测结果。

---

## 一、时间观念增强（`1f0943f0`）

为解决运营生成在前缀缓存友好约束下缺少“距离上次活跃过去了多久”及素材时效感的问题，在不改变角色无关性、不向静态系统提示写入分钟级时钟的前提下完成了以下改动：

1. **纯时间计算原语（`src/tuber_studio/persona/context/anti_template.py`）：**
   - `format_relative_elapsed(ts, *, now=None, tz_name="Asia/Taipei", include_hm=True)`：将 Unix 时间戳转为客观中文相对时长（如 `刚刚`、`15分钟前`、`2小时18分钟前`、`15天前（2026-11-29）`）。
   - `build_activity_recency_hint(store, *, account_id, character_id, tz_name)`：仅统计已确认发布的动态（`dynamic_posts WHERE status='published'` 且具真实 `dynamic_id`）、已发布评论（`browsing_intents` / `drafts`）及完整看片记录（`browsing_video_progress`），在尾部的易变提示块生成 `[近期活跃时间线]`，彻底隔离未发布草稿。
   - 扩展 `build_volatile_tail(..., activity_recency=...)` 将活跃时间线排在 `[当前时间]` 之后、规则锚点之前。
2. **全运营通道接线：**
   - 动态原生生成（`operations/channels/dynamics/turns.py`）与旧版回退路径（`evaluator.py`）：为每条 `recent_posts` 与公开素材（`watched_video` / `published_reply` / `public_comment` / `public_incident`）标注相对距今时长，并注入 `activity_recency`。
   - 视频头部与其余分支（`persona/context/tree.py`、`browsing_turns.py`、`comments/turns.py`、`direct_messages/turns.py`）：当存在视频 `pubdate` / `published_at` 时渲染 `投稿时间`，并在各分支尾部透传 `activity_recency`。
3. **单测验证：** `tests/operations/test_temporal_awareness.py` 等相关 Python/架构回归测试 **200 passed**，`ruff check` 与隐私扫描均无新增问题。

---

## 二、工作站受控真实运营记录（`account_writes`: `2452 -> 2457`）

在保留全部 `*_auto_publish = false` 的人工审校模式下，于工作站（核心镜像 `tuber-studio-core:1f0943f0`，角色 `Aqua` / `whale` v3）完成了一轮受控真实运营并随后立即关闭调度：

1. **消息中心同步：** 同步站内互动通知（条目 `143 -> 148`，含近期新增关注通知）。
2. **推荐视频实看与起草：** 启动 Discovery 审校轮次（`sources=["recommend"]`），实际完整阅读并提取字幕/视觉素材涵盖 10 个新鲜推荐视频（含 `BV1SsCozeEPh`、`BV1gT1QzbEHA`、`BV141sB6pEDs`、`BV1s4yPzjE5d`、`BV146y5z7E1L`、`BV1svCLz2Eri`、`BV1xby6zDELm`、`BV16hxj6jE19`、`BV1yayMzbEZk`、`BV1Dj1vz7Ep1`），共生成 12 条精选候选题（主评 + 点赞）。
3. **真实点赞与评论回执：**
   - **视频点赞 ×2：** `BV141sB6pEDs`（`code=0`）、`BV16hxj6jE19`（`code=0`）。
   - **视频主评 ×2（严格遵守 `min_comment_interval_seconds = 180` 间隔，正文中自然体现当前“深夜”时间感）：**
     - `BV141sB6pEDs`（`rpid = 323115528785`，`code = 0`）：`深夜刷到这集有点顶不住，「耳朵听不见，天线听得见」之后结尾那句「去拯救世界」换成「早点回来吃饭」对调，直接给我整破防了。`
     - `BV16hxj6jE19`（`rpid = 323115690705`，`code = 0`）：`深夜听到这首还挺应景的，字幕把rainy love打成「瑞你路」，雨太大连字幕都听不清了哈哈，点赞支持一下。`
4. **真实动态发布：**
   - 审核并驳回两份因“未发送草稿混入公开记忆/缺少话题匹配”而出现误引用的草稿（`id=33`, `id=35`），发布真实且全要素落地的 `id=34`：
   - **动态回执：** `status = "published"`、`dynamic_id = "1281419779284926466"`（`https://t.bilibili.com/1281419779284926466`），开篇呼应 `凌晨四点` 并关联 `BV16hxj6jE19` 与 `BV141sB6pEDs`。
5. **停机与写入冻结：** 运营结束后立即切回 `state = "off"`、`*_auto_publish = false`，写入流水计数固定为 `account_writes = 2457`（后续 3 轮全量端到端测试期间保持零新增）。

---

## 三、`/run-workflow` 全域 UI-to-Backend 实机测试与修复闭环（3 轮）

通过 `run_workflow` 编排并发 5 域只读浏览器+接口审计（Chromium + Playwright 无头实测）与串行 5 链路有状态交互测试，在每次发现缺陷后于本地修复、执行全套 CI 并以安全停库热备 + `git bundle` 同步重建工作站：

### 轮次演进总览

| 轮次 | Stage A（5 域并发实测） | Stage B（5 条有状态流程） | Stage C 修复与提交 | 工作站复测与写入基线 |
| --- | --- | --- | --- | --- |
| **Round 1** | 4 域暴露问题（Chat/Control、Operations、Persona、Settings/Overview）；Live/Overlay 首轮即全通过 | 发现 `#settings` 缩略图偶发并发竞争 HTTP 400（`BUG-R1-01`），其余交互均可逆恢复 | 合入运营阶段暴露的 4 项问题 + 实机发现的 8 项 UI/后端缺陷，提交 `a90828bc` & `bde4dd15` | 静止热备 `pre-e2e-r1-1f0943f0-20261213T205042Z.sqlite3`，重建后全部通过当前 CI（296 pytest + 前端 42 文件 213 tests） |
| **Round 2** | 4 域全过；Persona 域发现 `#personalization` 每日作息卡片在 `night` 时段缺失（`PRM-001`） | 5 条有状态流程全部通过且洁净还原 | 修复前后端作息时段键不一致（`late_night` vs `night`），提交 `af115a8f` | 静止热备 `pre-e2e-r2-bde4dd15-20261213T211638Z.sqlite3`，89 项专项/架构 pytest + 前端 213 tests 全过并重建工作站 |
| **Round 3** | **5 域全部通过**（`bugs = []`，零真实路由 JS/HTTP 错误） | **5 条有状态流程全部通过**（`restored_cleanly = true`） | 无需修复，收口结束 | `operations = off`、`account_writes = 2457`（零越界写入）、`PRAGMA integrity_check = ok` |

### 主要修复清单（`a90828bc` / `bde4dd15` / `af115a8f`）

1. **`P2-VIS-001` 匿名可见性零条误判（`browsing.py`, `sends.py`）：** 当已登录视图存在多条公开评论（`auth_records >= 2`）而匿名接口返回 `anon_records == 0` 时，判定为未完成匿名核验而非 `self_only`，避免误触发评论冷却保护。
2. **`P2-OPS-002` 工具按场景裁剪与元话术防护（`browsing_turns.py`, `tools.py`）：** 仅在满足前置条件时向模型提供 `queue_dm_handoff` / `like_video` / `propose_follow`；并在协议泄漏检查中识别 `主评就发这句：` / `Comment:` / 工具自语等元前缀包装。
3. **`P2-DYN-003` 话题动态素材空回退（`evaluator.py`）：** 给定话题在 SQL 字面召回为空时，保留近期已读公开素材而非直接清空。
4. **`P2-MEM-004` 起草阶段记忆语义约束（`tools.py`, `l2_bridge.py`）：** 明确 `save_memory` 禁止在未获平台确认前把待审草稿记作“已发评论/已发布动态”。
5. **`CCH-001` / `CCH-002` Chat 会话与心跳摘要路由补齐（`agent.py`, `agent/chat/`, `system.py`, `agent/heartbeat/`）：** 补齐 `GET /api/v1/agent/chat/sessions` 与 `GET /api/v1/system/heartbeat/digest` 端点及对应服务测试。
6. **`OPS-R1-001` / `OPS-R1-002` 运营记录展示与消息中心过滤别名（`AutomationRecordsPage.tsx`, `activity_feed.py`, `openapi`）：** 修复 `#automation-records` 无法查看历史轮次观看/阅读记录的问题，并补充消息中心 `follower` / `follow_feed` 查询别名。
7. **`persona-01` / `persona-02` / `PRM-001` 角色次号字段与每日作息卡片（`CharactersPage.tsx`, `PersonalizationPage.tsx`, `persona.py`, `types.ts`）：** 在 `#characters` 补全 `bilibili_owner.alt_uids` 编辑区，在 `#personalization` 上线每日作息展示与重生成卡片并将时段键与后端（`morning`/`afternoon`/`evening`/`night`）统一，对齐 OpenAPI TypeScript schema。
8. **`BUG-SAO-01` / `BUG-R1-01` 模型上下文基线与角色参考图并发读写（`config.py`, `settings.py`, `ProvidersPanel.tsx`, `persona/characters/references.py`, `store.py`）：** 默认 `context_tokens` 对齐 `131072` 并修复首次进入 `#settings` 卡片展示与参考图路由偶发竞争 400 的问题。

---

## 四、最终确认状态

- 容器栈：`dafeiyu-studio-tuber-core-1`（`tuber-studio-core:af115a8f`）、`dafeiyu-studio-reading-worker-1`、`dafeiyu-studio-studio-edge-1` 及 Omni 服务组全部 `Up / healthy`。
- 数据库与文件句柄：`/proc/7/fd/*` 仅持有正常的 `studio.sqlite3`、`-wal`、`-shm`（无 `(deleted)` 悬空句柄），`PRAGMA integrity_check = ok`，`account_writes = 2457`。
- 安全与隐私检查：`tools/check_release_privacy.py` 针对新增及修改文件 **零敏感泄露发现**。
