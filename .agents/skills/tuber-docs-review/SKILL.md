---
name: tuber-docs-review
description: 在 Tuber Studio 核对变更涉及的文档、计划和交接。在接口或行为变化、多方成果合并、交付或发布前复核最终工作树。只读咨询无需确认。
---

# 交付一致性复核

在根目录记录起始提交。用 `uv run --locked python -m tools.ci.doc_guard route <路径...>` 定位相关技能与文档。按需使用可用的 `managing-project-docs` 处理文档归属，仓库规则见[检查说明](../../../docs/guides/documentation.md)。

主 Agent 等各方交付后，用 `uv run --locked python -m tools.ci.doc_guard review --base <起始提交>` 汇总已提交及未提交变更。对照实际差异检查报告中的规范、测试和证据，明确还有哪些入口或真实环境未验。修改过的计划逐项对照实现，交接只留本次基线和仍有效的风险。检查范围包含他人改动时分开说明，保留其原状。

修正后在最终版本重跑。人工判断完成后才执行报告给出的 `confirm`，有未解决的矛盾就说明原因。复核不授予部署、实发、提交或推送权限。
