# Studio 桌面状态观察

Studio 第一方窗口在号主逐次明确确认后，沿用现有管理认证和同源写入规则调用 `POST /api/v1/agent/observations/desktop`。确认由窗口完成，每次确认生成一个 UUID，重试沿用原 UUID。

```json
{"event_id":"81c5756e-6bd8-493d-9c7a-db077068448e","state":"active"}
```

请求体只接受 `event_id` 和 `state`，状态限于 `active` 与 `idle`。Studio 读取当前选中角色和当前凭证已核验的业务账号。响应 `{"ok":true,"inserted":true}` 表示写入成功，同一身份和状态重试时 `inserted` 为 `false`。

| 状态码 | 含义 |
| --- | --- |
| 401 | 需要 Studio 管理认证 |
| 403 | 跨源写入被拒绝，或现有观察策略或插件已停用 |
| 409 | 缺少当前已核验身份，或 UUID 已绑定另一身份或状态 |
| 422 | 请求体字段或值无效 |
| 503 | 观察插件或存储不可用 |

内建观察插件经故障隔离执行写入。记录使用 Studio 时钟，`kind` 与 `source_plugin_id` 固定为 `desktop_perception`，`scope=owner`、`fictional=false`、`surface_policy=silent_store`。

号主可在现有 `GET /api/v1/agent/observations` 查询中显式指定 `kind=desktop_perception` 或 `source_plugin_id=desktop_perception`，查看当前已核验账号和角色的记录。常规列表及 `scope=public` 查询排除桌面观察。主动脉冲、日报、长期记忆、公开回查、动态、视频脚本和发布材料也排除桌面观察。显式引用会按观察账本的实际来源校验。
