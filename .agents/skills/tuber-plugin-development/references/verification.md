# 插件接入的验收流程

在仓库根目录使用 `uv run --locked pytest` 执行与变更匹配的测试，保持仓库锁定依赖。先复现目标缺口，再在实际调用入口验证。无需每次执行所有下列命令；选本次所属领域、共同合同及实际受到影响的入口。

## 共同测试

```powershell
uv run --locked pytest tests/core/test_plugins.py tests/core/test_domain_plugin_contracts.py tests/architecture/test_plugin_boundaries.py tests/app/test_plugin_routes.py -q
```

依据[分层架构](../../../../docs/specs/foundation/architecture.md)第五节，按变更涉及的边界补充以下守卫。守卫与实际测试共同定义验收要求。

- [ ] [分层与域隔离](../../../../tests/architecture/test_layer_boundaries.py)、[插件边界](../../../../tests/architecture/test_plugin_boundaries.py) 检查依赖方向、协议装配与模块边界。
- [ ] [社交边界](../../../../tests/architecture/test_social_boundaries.py)、[公共表达行为](../../../../tests/operations/test_public_expression.py) 核验社交领域依赖隔离及公用行为合同。
- [ ] [控制面覆盖](../../../../tests/architecture/test_control_plane_coverage.py) 检查共享字段、风险等级与模型绑定；接口变化继续运行 OpenAPI 契约检查。
- [ ] [通用注册与故障隔离](../../../../tests/core/test_plugins.py)、[插件管理入口](../../../../tests/app/test_plugin_routes.py) 核验启停、配置持久化、异常降级与恢复。

重点检查装配后的 meta/domain/capabilities、enable/config 的持久化、禁用时确实不执行、失败 plugin 的健康降级和另一正常插件的真实输出。旧版本配置重放应仍能在同 ID 插件上读取。已有兼容入口通过实际注册协议运行，防止只测试 mock 类的方法却忘记装配。

新增领域能力的测试可从已有测试的 fixture 和 fake adapter 扩展。例如在 `tests/core/test_plugins.py` 中注册正常及故障插件，执行同一独立入口，断言坏插件返回可解释的失败与 `degraded`，好插件有预期输出；改变启用状态并构造来自同一数据库的 registry，核验启用覆盖和行为。重复操作必须按领域原有语义核对，而非只确认 HTTP 状态码。

## 按领域选取已有入口

| 能力 | 优先覆盖 |
| --- | --- |
| 新渠道、权限、社交媒体与关系 | `tests/app/test_social_identity.py`、`tests/agent/test_social_channels.py`、`tests/infra/test_social_transports.py`，再按评论/私信/动态选 `tests/operations/` 下对应测试。自动决策、手工 API 和 UI 共用发件箱和授权。回放换号、禁用、没有点赞/发图权限、单图、图文、拒绝、接受而未确认、超时重启、核对后不再重发。 |
| 观察、后台活动或委派技能 | `tests/agent/test_observation_plugins.py`、`tests/core/test_domain_plugin_contracts.py` 与实际 Agent/Activity 测试。核验事实来源、身份隔离、ledger 去重、重启断点、授权撤回。模型输出偏差与结构性错误分别记录。 |
| 图库、来源与生图 | `tests/persona/test_meme_harvester_plugins.py`、`tests/persona/test_meme_catalog_extensions.py`、`tests/persona/test_gallery_search_fts.py`、`tests/app/test_meme_api.py`、`tests/app/test_meme_curation.py`、`tests/browser/gallery_curation_acceptance.py`、`tests/persona/test_visual_director.py`。验证真实字节解码、来源及授权、重复导入、拒绝审查、人工字段保护、相似组冷却、失效资产校验与生成结果取消。 |
| 视频模板、媒体、音轨、主题或反馈 | `tests/agent/test_video_plugins.py` 和关联的 `tests/agent/test_remotion_*.py`；实际 composition 与可用原片段进行离线渲染，验证音视频时码、来源及字幕，设备性能用单独测量。 |
| 直播插件 | `tests/live/test_live_plugin_system.py`、`tests/agent/test_chat_live_plugin_integration.py`；真实 UI/API 驱动配置，核验互斥、启停、事件、行为中止、重入和回执。 |

### 跨入口反向验收

按[仓库工作约定](../../../../AGENTS.md)“改业务时保留的边界”“工作台与验收”选择实际受影响的入口与状态，使用同一隔离测试数据验证。

- [ ] 由一个入口创建或变更，从关联入口读回并核对领域持久状态，再由关联入口变更并回查原入口。
- [ ] 撤回授权或禁用插件后，从各受影响入口尝试同一能力，核验执行权限、历史引用及其他独立能力的状态。
- [ ] 模拟失败、重启、恢复或未知回执，核对原操作的持久状态和回执，按领域契约验证重复执行结果。
- [ ] 校验不同作用域的输入及输出隔离，分别检查模拟记录、API 投影、自动调用和可见 UI。

## UI 与 API

修改 API 契约后运行 `pnpm --dir frontend run codegen` 同步 OpenAPI 类型。运行 `uv run --locked python tools/ci/export_openapi.py --check` 与 `pnpm --dir frontend run check:openapi` 验证导出；修改前端时执行 `pnpm --dir frontend typecheck`、相关 Vitest，例如：

```powershell
pnpm --dir frontend exec vitest run src/features/persona/MemeGallery.test.tsx src/shared/ui/MemePickerModal.test.tsx
pnpm --dir frontend run build
```

仓库已有的 JavaScript 连接器/Node 功能按目录用 `node --test` 执行相应测试。真实浏览器优先复用 `tests/browser/`、`tests/e2e/` 本地隔离 harness 和机器已有的浏览器。涉及图库时可运行 `tests/e2e/test_meme_gallery_browser.py`，它要求 `TUBER_TEST_CHROMIUM=1` 和实际 `CHROMIUM_EXECUTABLE`（本机可通过工具查询，请勿把用户机器绝对路径提交）。人工/自动 UI 入口应检验列表与详情的反馈、进行中状态、错误展示、选中项回显、刷新和页面切换；有跨入口写入时直接查询相应 API 或持久记录检查一致性。

## 事件与公开素材

- 任务失败由持有原任务的领域发出事件。覆盖事务中断、收信后重启、重复投递、已占位提醒和撤回授权。确认普通健康轮次不会触发查错推理。参考[事件守卫](../../../../tests/architecture/test_social_boundaries.py)和[信件回放](../../../../tests/agent/test_fault_mail.py)。
- 同一来源跨入口复用时按用途重验。覆盖禁用、换角、撤回、旧版本缓存、复制工程和异常降级。私有字段不得先进入公开投影再靠画面隐藏。参考[家园导出回放](../../../../tests/browser/home_export.py)和[素材与节奏](../../../../tests/operations/test_dynamic_rhythm.py)。

## 证据与交付

说明测试数量、执行方式和实际结论，区分离线 fake、真实浏览器、真实平台回执、模型语义和设备实测。对未验证的实际账号权限、接收端播放、上游素材许可或工作站模型能力明确记录当前状态及依据；这些独立能力不能由本地 smoke test 推断。维护所属领域规范和指南，未完成事项更新 `docs/plans/current.md`，实测证据按仓库约定保存到 `evaluations/results/`，只涉及本次任务的临时探针放 `tmp/`，结束清理本次临时文件。
