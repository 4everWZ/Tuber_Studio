# 动态创作与发布隔离回放

- 日期 2026-12-20，Asia/Taipei。
- 基线 `a0c5d6f1`，复核普通自主动态、排班收尾、延期重评、旧生成检查点和号主明确委派。
- 样本为脱敏合成素材，使用独立测试数据库、模型响应夹具和平台提交替身。

## 结果

| 样本 | 实际核对结果 |
| --- | --- |
| 两条已送达动态重复开场，另有不确定、待审、跨角色记录 | 只统计稳定角色的独立有效回执，样本数及重复次数进入创作上下文，旧正文没有进入模型。 |
| 同一评论作为灵感，有署名或无署名两种正文 | 原生与结构化模型路径均读取原文，出处署名独立保存。原稿保持一致，无平台通知，来源和观点继续绑定。 |
| 显式 `@` 引用未绑定到素材 | 保留原稿和待审原因，自动发送队列为空。 |
| 关班有空点赞、真实点赞评论及已分享的旧主题 | 关班选择真实评论的独立想法。旧分享和无内容点赞没有进入新取材。已选评论的回执和链接经过真实本地提交事务，由平台替身返回动态编号。 |
| 关班动态送达后再尝试公开评论复述观点 | 封装中的事件和观点进入公共表达账本。同观点的新评论预约被拦截，普通读到同一评论时也命中素材去重。 |
| 延期、恢复、引用撤回、已知与未知回执、手动审批及真实邀请 | 现有回归通过，独立随想、角色动作和需要时的署名或邀请保持有效。 |

## 命令与范围

```powershell
$dynamicTests = Get-ChildItem tests/operations -Filter 'test_dynamic_*.py' | ForEach-Object FullName
uv run --locked pytest -q @dynamicTests tests/operations/test_dynamics.py tests/operations/test_operation_schedules.py tests/agent/test_agent_dynamic_publication.py tests/agent/test_chat_dynamic_publication.py
uv run --locked pytest -q tests/operations/test_dynamic_editorial_context.py tests/operations/test_dynamic_rhythm.py tests/operations/test_dynamic_reconsideration.py tests/operations/test_dynamic_mention_intent.py tests/operations/test_operation_schedules.py
```

第一轮广泛回归 276 条通过。加入开场重复统计后的集中回归 88 条通过，随后关班动态回执对评论预约的反向核验单项通过。平台写入为零，工作站和真实账号未被修改。未调用生产模型，实际文案改善幅度、每百条实际 token 使用、平台真实送达及终端显示仍未测量。
