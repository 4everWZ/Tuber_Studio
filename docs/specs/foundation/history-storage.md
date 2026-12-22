# Agent 历史存储

状态页可用 SQLite DBSTAT 按对象名和类型归类已分配页，索引单列。该分解已含在数据库占用内，不能与文件大小重复相加。无法测量时不展示分解。自动冷归档和全文重建先在数据库所在卷预留估计峰值，同卷创作空间的已有预留也参与计算。归档空间不足时跳过该批压缩，已授权的清理仍可进行。预留在退出或异常后释放。它是维护准入估算，无法限制卷上其他进程的写入。

## 热数据、冷数据和清理

「设置 → 存储与维护 → Agent 历史存储」分别显示数据库文件、WAL 和可复用页。归档块和索引留在同一 SQLite 库内，保留原有权限边界与事务，整库备份一并覆盖。卡片的原始字节与压缩字节只统计被打包的正文，不含热索引、表头或 SQLite 页开销。归档释放的整页可以立即复用，磁盘文件缩小需要停机整理。

| 插件 | 可归档范围 | 保留和恢复 |
| --- | --- | --- |
| `agent_tasks` | 已完成或已取消、没有待批控制或待核对步骤、计划与步骤合计 64 KiB 至 16 MiB | 列表读取标题和状态，必要时复核交付与授权。按原作用域和修订恢复正文，改口时与版本检查同事务。失败、执行中和未决任务不动。 |
| `archived_events` | 状态已归档的评论访问事件。来源和创建时间都过期，排除审核会话、续跑记录等 | 保留事件键、身份、关联和 SQL 查询字段。历史详情恢复原始载荷并校验摘要。不划算的候选跳过，变更后可重新筛选。 |
| `comment_visits` | 已结束的正式轮次中，同账号、角色、资源、楼层、评论和访问类型有更新观察的旧记录 | 按轮次打包。保留原评、最近观察与提交核对，按日期查阅和 Chat 回看合并冷热记录。号主确认清理后无法查询被清理的重复阅读时间与所属轮次。 |
| `retired_drafts` | Operations 已确认合并或替代的未提交自主稿。历史归属不明、号主修改、批准、交付与待核对、仍在发送队列的稿件保留。 | 退出发件队列后无损压缩正文及可核实的冗余载荷。保留账号、角色、来源、淘汰时间、替代稿与正文指纹。默认满七天才可清理，号主可通过预览确认启用自动分批清理并调整为 1–365 天。恢复正文不恢复发送资格。 |

应用每五分钟尝试一轮小批量无损归档，跳过直播忙碌、生成中或已有维护任务的时段。普通历史默认保留七天热数据，已淘汰的自主草稿可立即归档。手动恢复后该域暂停自动归档七天。自动过期删除初始关闭，只允许号主显式确认配置的淘汰草稿域执行。创作素材与录播空间另行管理。手动归档显示筛选候选数，实际数量以处理回执为准。新数据和不适合压缩的数据可能使数据库继续增长。

## 接口和权限

- 管理员 `GET /api/v1/system/history-storage` 返回各插件状态与空间。禁用或故障时应关注错误标记，不将零值解读成无数据。
- `POST /api/v1/system/history-storage/preview` 接收 `domain` 和 `action`，普通动作是 `archive`、`restore` 或 `prune`。支持自动清理的域另接受 `enable_prune`（可带 `retention_days`）和 `disable_prune`。预览五分钟有效，仅绑定当前管理会话，重启失效。启用及调整期限同样走 `system.database_cleanup` 的 T2 确认。
- `POST /api/v1/system/history-storage/apply` 使用预览的 `token` 与布尔值 `confirm=true`。令牌只用一次。清理走控制面 T2，须明确确认。重复明细清理在单次事务核对预览范围和更新的热记录，任何一项变化或校验失败都会回滚。归档和恢复按批提交，失败后刷新状态重新预览。不要在超时后直接重放。
- L0 `core/history_storage.py` 声明协议和有界压缩，所属域提供建表、统计、事务处理与透明读取，L4 `app/plugin_wiring.py` 集中注册，应用与停机工具使用同一服务。新增可清理域同时提供预览标记、影响说明和提交时复核。插件不能自行提交、打开第二个业务进程或改变账号授权。停用维护插件仍须可读已归档记录。
- `GET /api/v1/operations/draft-dispositions` 按当前账号与角色分页提供草稿处置记录；单稿 `/draft-dispositions/{channel}/{identity}` 返回当前处置状态与替代稿。私信的相似度与处理记录不参与公开检索。压缩稿的正文通过存储面板恢复，已清理稿保留最小去重指纹及来源、原因与替代稿指针。

## 回源与容量核验

已归档评论事件的精确读取使用 `operations/kernel/event_archive.py` 的 `event_row(store, account, character, event_id)`。按来源 ID 和授权范围匹配，与最近列表共用账号、角色过滤及解包校验。没有权限、已删除或身份不符的来源不得从其他账号或无范围列表补齐。上层仍须重验本次用途和来源授权。禁用维护插件不撤销原来合法的读取权限。

[30 天固定负载回放](../../../evaluations/results/20261220-history-capacity.md)对比四个已装配域的维护开关、压缩与回读。用 `uv run --locked pytest -q -s tests/app/test_history_capacity.py` 在隔离库复验。按页数扣除整页空闲计算净占用，单报主文件、WAL、索引与页内空隙。热窗后仍保留原文、最新观察和必要索引，容量可继续增长。隔离副本整理前后的体积差用于诊断碎片，运行库保持原停机维护规则。不能用正文压缩率直接推算磁盘回收或工作站可用天数。

## 停机维护和旧版本回退

运行中只经工作台 HTTP 查询。停机前核实目标、权限、正在执行的任务、直播、生成和待核对发送。按[部署指南](../../guides/deployment.md)停止写入，使用与核心相同的业务卷、写入主机身份和运行用户，先核对备份盘空间。备份目录须已存在且只对授权用户开放，备份名不能复用。下列示例相对仓库执行，按实际路径替换。

```sh
uv run --locked python -m tuber_studio.app.history_maintenance archive --runtime runtime --backup backups/pre-archive.sqlite3.gz --compact
uv run --locked python -m tuber_studio.app.history_maintenance compact --runtime runtime --backup backups/pre-compact.sqlite3.gz
uv run --locked python -m tuber_studio.app.history_maintenance restore --runtime runtime --backup backups/pre-rollback.sqlite3.gz
```

三个命令分别用于归档并回收空间、仅回收空间、将全部冷数据还原到热表。按目的选择一条执行。工具取得现有业务写锁后，使用 SQLite backup 制作快照、检查完整性、流式压缩并逐字节比对解压结果，再发布独占备份。整理时另需预留至少两倍库大小的空闲空间，结束时校验数据库与外部内容全文索引。没有离线删除入口。

**切回不认识冷表的程序之前，须先用支持冷表的当前版本完成 `restore`。** 先检查并启用所有需要还原的插件。还原未完成时保留当前程序与备份，解决错误后重试。整库灾备时解压到新的隔离目录，用 SQLite 检查完整性并核对备份后新增的授权、作品和回执。禁止直接覆盖运行库或把历史提交重新入队。

验证入口见 `tests/app/test_history_storage.py`、`tests/agent/test_task_archive.py`、`tests/operations/test_event_archive.py`、`tests/operations/test_draft_governance.py` 和 `tests/browser/history_storage_acceptance.py`。
