# 文档校验与交付复核

检查器位于 [tools/ci/doc_guard](../../tools/ci/doc_guard/)，归属和匹配规则集中在 [policy.toml](../../tools/ci/doc_guard/policy.toml)。使用仓库锁定的开发环境，在根目录执行。无需模型、线上数据库或平台授权。

## 找到受影响的技能

改动前记下 `git rev-parse HEAD`。已知文件时可直接传入相对路径，匹配多条规则时合并结果。

```sh
uv run --locked python -m tools.ci.doc_guard route src/tuber_studio/operations/control_specs.py
```

[项目钩子](../../.codex/hooks.json)需在支持 Hooks 的 Codex 中经使用者信任后运行。可从桌面设置中的 Hooks 或 CLI 的 `/hooks` 检查。参见 [Codex Hooks](https://developers.openai.com/codex/hooks/) 和 [技能发现](https://developers.openai.com/codex/skills/)。

- 提交请求时记录本轮起点，按明确路径提示技能。同一轮追加要求时保留最初起点。应用补丁后按实际差异补充新匹配项。其他编辑器或命令产生的改动在结束时一起核对。技能提示不自动运行发布、巡检或平台操作。
- 在策略中用 `paths` 指定路径，`skills` 指向仓库技能，`optional_skills` 指向宿主可能提供的技能，如 `managing-project-docs`。用 `owners` 指向需要复核的文档。新增规则的路径也要落入 `review.include`。
- 主线程结束时若有本轮相关改动且缺少匹配的复核记录，最多追加一次复核提醒。只读会话不为已有脏文件触发复核。钩子不保存对话、令牌或正文，状态仅在本地 Git 元数据目录的 `doc-review` 下。无需提交复核记录。
- 未开启钩子的环境通过[仓库技能](../../.agents/skills/tuber-docs-review/SKILL.md)和下方命令走同一流程。CI 在推送和 PR 时独立执行 `check`。

## 主 Agent 怎样收尾

1. 汇合所有交付，按起始提交核对 `git diff <起始提交>`、`git status -sb` 和未跟踪文件，区分本批和他人工作。终审用实际起点覆盖多次提交。不要在收尾时用刚提交后的 HEAD 代替起点。
2. 执行 `uv run --locked python -m tools.ci.doc_guard review --base <起始提交>`。命令运行完整文档检查，列出匹配技能、建议核对的文档和证据。逐项判断规则是否变化，核实未改动的关联文档是否仍准确。没有行为变化的重构可保留原文。
3. 按[当前计划](../plans/current.md)区分待实现能力、已覆盖的回放和仍需的实测。把完成的工作归入规范与证据，删除关闭的待办。[交接](../handoff.md)原位替换当前基线和配套回退点，保留未结风险。历史部署可查 Git 与验收目录。
4. 对照实际测试和仍未验证的范围，再执行报告给出的 `confirm` 命令。编号绑定起始版本、当前提交及相关未提交内容。后续提交、改稿、暂存或迟到的交付需要重跑。无法核清时留下具体缺口，不能把脚本通过当作人工复核或上线证明。

## 守卫边界

`uv run --locked python -m tools.ci.doc_guard check` 只读检查当前工作树。维护中的 Markdown 检查本地链接、标题锚点、索引覆盖、路由和 HTTP 方法。设计历史只查链接。外部服务示例写明完整服务地址或环境变量。明确撤销的接口使用 `404` 加路径。平台回调按实际注册检查。插件表对照 `PluginDomain`。Git 忽略的临时产物不能用来补齐链接。

分阶段计划表每行保留范围、状态及下一步。待开发项与已有实现证据分开，开发中允许部分覆盖，待实测和持续复验需关联代码、测试或实测记录，受阻项写明解除条件。已交付且没有未决项的记录移出计划。首张跨领域待办概览不要求逐行标级。交接保留一套约定章节，调整章节时同步配置并检查引用。

脚本能核实链接和声明的结构，无法判断测试质量、自然语言中隐含的矛盾或现场状态。由主 Agent 在最后一次差异上检查这些内容。
