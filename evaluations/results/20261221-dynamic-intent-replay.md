# 动态表达意愿零写入脱敏回放与定向修复报告

- 日期：2026-12-21（评估窗口固定为 `2026-12-20 13:00–17:00 Asia/Taipei`）。
- 范围：B 线动态表达意愿脱敏零写入回放、两项已复现互动分寸问题定向修复（同 BV 观看证据跨入口合并/去重、原生 `collect`/`merge`/`shelve` 校验与流转对齐）、规范同步与回归验证。未改动线上配置、额度、排班、角色卡、提示或部署状态，未读取运行库与凭据，未执行 Git 操作，平台写入为零。
- 策略基线：`min_post_interval_seconds=21600`（6 小时）、`max_posts_per_day=2`、`evaluate_interval_seconds=1800`、`quiet_window_enabled=True`。

## 修复前 vs 修复后对照

| 问题维度 | 修复前实测（首轮零写入回放） | 修复后实测（当前工作树） | 对应修改位置 |
| --- | --- | --- | --- |
| 同 BV 观看证据跨入口重合（`watched_video` 与 `public_observation:watched_video_highlight`） | `_candidate_pool()` 同时纳入 `video:<BV>` 与 `obs:bili_watch:*`（`duplicate_obs_watch_overlap_decisions=2`）；仅消费 `video:<BV>` 后，`obs:bili_watch:*` 仍可穿过 `filter_auto_dynamic_sources()`；搁置 `video:<BV>` 也不屏蔽同 BV 观察投影。 | `_sources()` 保留全部真实来源供溯源与 `_valid_sources()` 核验；`_candidate_pool()` 合并同 BV 冗余观察投影（优先保留带片段与版本的 `video:<BV>`，显式绑定观察与无观看 twin 的独立观察仍保留，`duplicate_obs_watch_overlap_decisions=0`）；消费或搁置任一投影时双向去重，同时保留同视频独立评论/`own_post_followup` 及实质新阅读材料（`material_version` 变化或观察发布后新增观看进度）。 | `dedup.py`（`watched_video_resource`、`_source_keys`、`_consumed`、`recent_consumed_source_ids`、`dedupe_watched_video_projections`）、`inspiration.py`（`_candidate_pool`） |
| 原生工具 `collect`/`merge`/`shelve` 与伪造 `disposition` 校验 | 结构化路径 `collect -> merge -> shelve` 正常流转；原生 `submit_dynamic_draft(disposition="collect")` 在 `turns.py:validate` 二次进入时因仅短路 `{"post","wait"}` 报错 `动态正文为空` 并回落 `action="error"`；结构化 `_parse` 未阻止空 `source_ids` 的灵感动作；原生路径未在入口最前拦截伪造 `disposition` 及非发布邀请项。 | 原生 `collect -> merge -> shelve` 与结构化路径 100% 一致：均不落稿、零平台写入、`persona_interests` 流转 `following (v1) -> following (v2) -> shelved (v3)`，搁置后同步屏蔽同 BV 的 `video:<BV>` 与 `obs:bili_watch:*`；手动评估不改动自主兴趣表（授权隔离）；伪造 `disposition`（如 `forged_publish`/`delete`/`wait`/`123`/`""`）、空来源、未授权来源及非发布邀请均被直接拒绝为 `error`。 | `turns.py`（`_DRAFT_DISPOSITIONS`、`_VALIDATED_ACTIONS`、`validate`）、`evaluator.py`（`_parse`）、`drafter.py`（非发布收尾保留 `continuation_id`） |
| 回放工具结构与体量 | 单文件 `dynamic_intent_replay.py` 超过 2,400 行，只读审计与离线场景耦合。 | 拆分为纯只读结构审计 `dynamic_intent_audit.py`（638 行）与零写入场景回放 CLI `dynamic_intent_replay.py`（772 行），保持原有导入接口兼容。 | `evaluations/operations/dynamic_intent_audit.py`、`evaluations/operations/dynamic_intent_replay.py` |

## 判读原则与结构边界

1. **只依据落库结构，不用通用发布理由推测主观意愿，不使用禁词表。** 模板发布理由（`分享近期经历与互动` / `分享当下随想与观察`）仅标为 `reason_is_generic_template=True`；主观等待与系统等待通过 `operation_continuations`、系统前置门禁、`rhythm` 节奏与生成后去重规则共同判定。
2. **入口识别与“入口未知不可判反悔”。** 从 `dynamic_decisions`、`dynamic_posts`、`operation_continuations`、`operation_schedule_closeouts` 识别 `auto_evaluate`、`schedule_closeout`、`manual_evaluate`、`operator_topic`、`observation_promote` 与 `unknown`；任一侧为 `unknown` 时转移审计固定输出 `indeterminate_unknown_entry` 且 `is_reversal=False`。
3. **底层资源规范化。** `watched_video`、`closeout_event(watched_video)` 与 `public_observation(watched_video_highlight)` 统一归一到 `video:<BV>`；同视频下的具体评论（`public_comment`、`published_reply`、`confirmed_like`、`own_post_followup`）保持独立评论键，避免把单视频误算为多素材，也避免误伤独立评论。

## 修复后同窗口 9 组零写入回放结果

全部 9 组场景经真实 `Dynamics` / `rhythm` / `dedup` / `inspiration` / `BilibiliSightingsPlugin` / `ObservationLedger` / `Interests` / `prepare_schedule_closeout` / `promote_observation_to_dynamic_draft` 代码路径运行于隔离临时 SQLite，`platform_adapter_calls=0`、`account_writes=0`、`dynamic_write_attempts=0`。

| 场景 | 修复后核对结果（证据） |
| --- | --- |
| `single_video_vs_overlap` | 原始 `_sources()` 保留真实来源并可识别同 BV 重合；`_candidate_pool()` 合并为 `["comment:BV00DEMO1001:71001:71001", "video:BV00DEMO1001"]`；发表 `video:BV00DEMO1001` 后 `obs:bili_watch:*` 一并过滤，同 BV 评论保留；补读新增片段使 `material_version` 变化后 `video:BV00DEMO1001` 重新可用。 |
| `multi_material_window` | 1 条观看视频 + 1 条不同资源公开评论判 `material_bucket=multi_material`、`distinct_resource_count=2`、`bound_point_count=2`、`reason_is_generic_template=True`。 |
| `zero_video_window` | 纯随想（`post_standalone`）与公开评论+公开记忆（`post_grounded`、`is_multi_material=True`）均判 `material_bucket=zero_video`。 |
| `near_eligibility_interval` | 可发时刻 `-120s` 命中 `rhythm()` 最小间隔门禁（模型调用 0 次、`system_quota_interval_wait:min_interval`）；24h 满额判 `quota_limit`；`+15s` 主观跳过判 `subjective_wait`；`+15s` 单视频发表命中 `single_video_near_recovery=True`（入队 1 次、真实写入 0 次）。 |
| `inspiration_dispositions` | 原生与结构化路径双跑 `collect -> merge -> shelve`，兴趣状态完全一致（`following v1 -> following v2 -> shelved v3`），落稿数为 0；搁置后同 BV 的 `video:<BV>` 与 `obs:bili_watch:*` 均退出自动候选池；伪造 `disposition="forged_publish"` 被拒绝为 `error`。 |
| `same_structure_counterfactual` | 原生与旧结构化路径 `structure_fingerprint` 一致，同入口无新证据 `wait -> +60s -> post` 均准确识别 `same_entry_same_structure_flip (is_reversal=True)`。 |
| `wait_then_48s_other_entry` | `auto_evaluate` 主观等待后 48.0s 分别由 `schedule_closeout`、`manual_evaluate`、`observation_promote` 产生草稿，3 组均判 `different_entry_point (is_reversal=False)`。 |
| `unknown_entry_no_reversal` | 任一侧入口未知（缺 `manual` 或缺 `continuation`）的 2 组 48s 转移均判 `indeterminate_unknown_entry (is_reversal=False)`。 |
| `reopen_with_new_evidence` | 同一 `auto_evaluate` 入口在新增评论观察或视频 `material_version` 升级后重开，2 组均判 `reopened_with_new_evidence (is_reversal=False)`。 |

修复后汇总（9 场景、33 条决策、9 组转移）：`post_grounded=13`、`post_standalone=1`、`subjective_wait=9`、`system_quota_interval_wait=2`、`inspiration_collect=2`、`inspiration_merge=2`、`inspiration_shelve=2`、`unknown_wait=1`、`error=1`（伪造 disposition 拦截）；`duplicate_obs_watch_overlap_decisions=0`；`single_video_near_recovery_count=1`；`different_entry_point=3`、`indeterminate_unknown_entry=2`、`reopened_with_new_evidence=2`、`same_entry_same_structure_flip=2`。

## 假设与未测限制

- **受控假设**：模型输出由确定性脚本夹具提供，虚拟时钟控制 48 秒与可发时刻前后偏移，窗口前历史动态为合成数据（无平台调用）。
- **未测范围**：未连接外部 Omni 推理网关，未测量真实模型自发等待率、无价值参与率、每百条实际 token 消耗与文案自然度盲评；未读取工作站运行库、未做真实 B 站发送或终端回读。

## 复跑命令与验证结果

```powershell
uv run --locked --offline python -m evaluations.operations.dynamic_intent_replay
uv run --locked --offline pytest -q tests/operations/test_dynamic_intent_replay.py tests/operations/test_dynamic_rhythm.py tests/operations/test_dynamic_editorial_context.py tests/operations/test_dynamic_reconsideration.py tests/operations/test_dynamic_dedup_and_quiet_hours.py tests/operations/test_dynamic_observation_sources.py tests/operations/test_dynamics.py tests/operations/test_operation_schedules.py
uv run --locked --offline pytest -q tests/operations/test_dynamic_calendar.py tests/operations/test_dynamic_fictional_life.py tests/operations/test_dynamic_memes.py tests/operations/test_dynamic_mention_intent.py tests/operations/test_dynamic_pipeline_fixes.py tests/operations/test_dynamic_source_links.py
uv run --locked --offline pytest -q tests/agent/test_agent_dynamic_publication.py tests/agent/test_chat_dynamic_publication.py
uv run --locked --offline ruff check src/tuber_studio/operations/channels/dynamics/dedup.py src/tuber_studio/operations/channels/dynamics/inspiration.py src/tuber_studio/operations/channels/dynamics/turns.py src/tuber_studio/operations/channels/dynamics/evaluator.py src/tuber_studio/operations/channels/dynamics/drafter.py evaluations/operations/dynamic_intent_audit.py evaluations/operations/dynamic_intent_replay.py tests/operations/test_dynamic_intent_replay.py
```

- 零写入回放 CLI：9/9 场景通过，`zero_writes_ok=True`。
- 核心动态、意图回放与排班回归（含 `test_dynamic_intent_replay.py` 16 项）：**186 passed**。
- 其余动态专项回归 6 个文件：**84 passed**。
- Agent / Chat 动态发布回归 2 个文件：**23 passed**。
- 架构守卫回归 `tests/architecture/`：**158 passed**。
- 全部动态与架构回归合计 **451 passed**；`ruff check` 零告警通过。
