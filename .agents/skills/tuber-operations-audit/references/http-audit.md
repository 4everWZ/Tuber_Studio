# 工作站 HTTP 巡检

## 执行

从实际配置确认应用的入口（可以是已配置的反向代理前缀）和管理令牌。将入口、获准使用的管理令牌分别通过当前进程的 `TUBER_AUDIT_BASE_URL`、`TUBER_AUDIT_ADMIN_TOKEN` 提供，避免在命令、工具结果和版本记录展开值。工作站本地回环的现有无令牌访问同样可用。入口必须在授权范围内，远程访问沿既有 HTTPS 或可信隧道。无需生成或重置凭据。

```powershell
uv run --locked python .agents/skills/tuber-operations-audit/scripts/audit.py --since 2026-01-01T09:00:00+08:00 --until 2026-01-01T10:00:00+08:00
```

`--since` 和 `--until` 为半开区间 `[since, until)`，必须含时区偏移，按实际采样窗替换。可用 `--revision` 附带从部署证据核实的 Git 版本。脚本不会把此参数当作现场自动验证结果。`--timeout` 默认为 10 秒，可按现场延迟选择并说明，不自动重试。`--private-metrics` 仅在获准检查私信时添加，读取私信列表、社交概览和故障信列表，不访问会话详情。`--day` 只在确认现运行账号的历史 scope 已初始化时添加，按应用的业务日统计完整一天，独立于 `--since/--until`。

脚本串行 GET，拒绝重定向、代理和任意路径，响应仅在内存，输出字段按许可清单投影。发现 401、404、5xx、超时或接口结构不兼容会记录失败类型，不输出响应正文或异常细节，也不会用零补齐失败接口。结束时复取运营 scope，若账号、角色或角色版本中途改变，则需重新划窗。

## 数据路径

当前路由以 `src/tuber_studio/app/routes/` 为准。代码变化时先核对路由和领域投影，尤其 GET 是否隐含状态修改。

| 路径 | 观察值与范围 |
| --- | --- |
| `GET /healthz` | 核心基本活性，单点耗时不代表整个网关健康。 |
| `GET /api/v1/system/status` | 资源、上下文实报和运营开关。包含内部部署信息，禁止直接输出。 |
| `GET /api/v1/operations/automation` | 运营状态、账号/角色范围、等待核对、错误是否存在、业务日观看计数。 |
| `GET /api/v1/operations/interactions` | 当前账号和角色近期最多 40 个社交决定，按决定时间筛窗。决定不等于送达。 |
| `GET /api/v1/operations/rounds` | 最近 30 个轮次，全局返回后按当前账号、角色和版本过滤。预算是账面值，创建于窗口内的完成轮与其它轮分别统计。 |
| `GET /api/v1/operations/intents` | 最近 100 个非归档意图，按相同 scope。按创建时间与更新时间分别报告，只有已有有效回执的公开评论样本才计入已记录的送达，更新时间仍非提交时间。 |
| `GET /api/v1/operations/comments/workbench?view=verify&limit=1` 和 `view=blocked` | 需要回执核对或被阻拦的工作台当前队列总量（包括可见范围的旧记录），不当作窗口新失败计数。 |
| `GET /api/v1/operations/dynamics/posts?status=published&limit=100`，以及 `status=failed`、`status=publish_uncertain` | 各状态最近 100 个记录，按 scope 和 `published_at` / `updated_at` 分开计数。仅抓取这些终态或待核对状态，因为待审动态的列表读取可能触发图片任务。 |
| `GET /api/v1/operations/messages`（私信） | 当前收件账号和角色的累计来源计数、最近会话与草稿，失败区分 send/generation。 |
| `GET /api/v1/operations/social`（私信） | 当前号主身份下的 QQ、微信独立账号、微信 iLink 插件状态、授权和可见会话的末条消息来源。 |
| `GET /api/v1/agent/fault-letters?limit=50`（私信） | 当前任务身份下账号和角色最近 50 封故障信的状态、阅读决定及提醒回执。 |
| `GET /api/v1/operations/discovery/history?day=…&page_size=1`、`GET /api/v1/operations/activity?day=…&kind=comments&page_size=1`（可选） | 历史已恢复 scope 后的业务日聚合。旧版未绑定历史账号时此入口可能核验平台并保存绑定，确认已具备 scope 才执行，不能以巡检代替恢复。分页总数是当前查询聚合，并非提交或任务计数。 |
| `GET /api/v1/system/backup-rotation` | 托管快照数、体积、验证、保护、阻塞和最近运行状态。未挂载不等于没有备份。 |
| `GET /api/v1/system/history-storage` | 数据库、WAL、可复用页与冷存储统计、插件错误和维护状态，故障时零值无证明力。 |

脚本的结果是一次实时观察，运行期间后台任务可能推进，不能当作同一数据库事务的完整快照。截断的近期列表不支持精确历史全量分母。若需全窗口的提交时间、逐请求用量和回访链路，应使用已授权、已停机生成的冷备隔离分析，或已有的准确 HTTP 查询。勿把多个不同时间口径的计数相除。检查 `source_pipeline`、预览轮和自主轮来源，人工动作与自动动作分开。

## 私信巡检口径

- `account_character_inbox_all_time` 来自服务端 `inbound_counts`，按平台和来源统计累计记录、会话和早于首次自动收件起点的记录，跨角色版本。同一会话可能出现多个来源。`user` 表示用户会话，无法证明真人身份。旧部署缺少聚合时返回 `null`。
- `latest_inbox_sample` 取最近最多 100 个有来信时间的会话，按每个会话的末条来信时间筛窗。草稿另从最近 100 份中按运营账号、角色与版本筛选，以更新时间计数，按主来信来源归类，排除评论移交。合并来信、一条草稿和一次平台提交分别核查。以上样本均不能推算窗口内全部来信或漏回率。
- 社交概览按平台插件区分启用、连接、授权模式、单聊与群聊权限和号主绑定。只统计当前可见会话，按末条消息时间筛窗，末条可能是我方发言。接入状态与权限不能证明平台已送达。插件名、账号、昵称、二维码、私信原文及非白名单来源标签不进入报告。
- 故障信按编号倒序取样，按 `updated_at` 筛选故障状态，按 `received_at` 和 `read_at` 分别统计系统接收和处理。提醒按 `notified_at` 及实际决定区分 Chat 记录、渠道受理、已核实回执。未核实的决定单列，阅读故障信不表示号主收到提醒。一个故障的多次变化只显示当前状态。
- 社交概览与故障信由各自接口按当前身份过滤，接口不返回可与运营账号逐项比对的完整身份。旧版可选接口返回 404 时标注 `available=false` 并保留空摘要，不能推断零故障。权限不足、重定向与其它错误仍报告失败。脚本不发起登录、同步、确认或补发。

## 修改后验证

`uv run --locked pytest .agents/skills/tuber-operations-audit/scripts/test_audit.py tests/app/test_operations_audit.py` 覆盖脱敏、重定向拦截、变更范围告警和隔离工坊路由契约。未配置运营账号时保留健康和存储结果，退出码为 1，不能推断零失败。

## 静止备份核对

先从工作台按账号、角色和来信确认目标，记录草稿创建时间。只有已获准检查私信、已有对应时点的可信托管备份，才用 [snapshot_delivery.py](../scripts/snapshot_delivery.py) 交叉核对历史。每次仅将一份已确认的压缩文件只读挂载为 `/backup/export.sqlite3.gz`，使用无网络、无业务卷和凭据的临时容器，预留解压空间。脚本可从标准输入交给应用镜像中的 Python。以下在有脚本副本的隔离环境中运行。

```sh
python -B snapshot_delivery.py --private-metrics --since 2026-01-01T08:00:00+08:00 --until 2026-01-01T08:01:00+08:00 /backup/export.sqlite3.gz
```

按草稿创建时刻左闭右开匹配。全库未命中或命中多条均不返回详情。核对原稿状态、有无正文、回执字段、发送尝试、重评、同范围队列及故障记录数。缺少历史表返回 null，不能当成零。快照只能证明该时点存在的记录，故障记录数不代表已投信或已读。不得据此判定当前可重发。需核对真实回执及后续处置时返回工作台。仅接受托管备份，拒绝直接使用运行库文件。
