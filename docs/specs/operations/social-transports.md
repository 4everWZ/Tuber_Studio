# 社交渠道的连接、授权与验收

五个社交渠道均通过 `ChannelPlugin` 接入。下表说明已实现并有离线回放的会话能力。真实账号、真实好友、入群邀请、平台收件与终端显示均待独立实测。登录后仍须在「渠道权限」逐项授权，未核实的项目保持关闭。

| 渠道与身份 | 私聊与群聊 | 主动发送、提及、引用与确认 | 回执 |
| --- | --- | --- | --- |
| `qq` QQ 开放平台机器人 | 单聊、群 @、获准的全量群事件 | 支持主动单聊和群聊，受接收方设置与限额约束。可识别群 @，有原消息索引时可引用。关闭主动 @。外部审批使用一次性回复确认码 | 成功响应须含消息 ID 和发送时间。缺项、超时或提示去重留待核对 |
| `qq_onebot` QQ OneBot v11 本机桥 | 仅访问 `127.0.0.1`，与 `qq` 开放平台账号、会话与授权完全隔离 | 支持单聊、群聊、提及、引用、主动消息、图片（PNG/JPEG/GIF）与语音。事件上报须验 `X-Self-ID` 与 HMAC-SHA1 `X-Signature`。外部审批使用回复确认码，无交互按钮与实时通话 | 发送返回 `message_id` 记已受理，回读真实提及或引用时须同时核实发送人、会话、正文和对应原生消息段 |
| `telegram` Telegram 官方 Bot API | 单聊、群与超级群（支持轮询 `getUpdates` 与 `X-Telegram-Bot-Api-Secret-Token` 验签回调） | 支持主动单聊/群聊、提及、引用、图片/GIF、语音及 `inline_buttons` 交互确认按钮；无实时电话能力。转发消息自动标 `forwarded`，Bot/频道消息归服务来源 | `ok=true` 且返回 `message_id` 记确认送达。真实提及使用原群消息发送人的 UID 生成 Telegram 内联提及，响应须核实实际 `text_mention` UID、正文和会话。缺失、超时或 5xx 保留待核对 |
| `weixin` Aqua 专用普通微信号 | 经本机 Wechaty 连接，仅限已确认好友与已加入的群；显式拒绝企业微信、WeCom、服务号及企业能力声明 | 按底层适配器实测声明主动私聊、主动群聊、群 @、非 @ 消息及 @ 原发送人。普通回复不带原生引用与交互按钮 | 有本人及目标匹配的消息 ID 才记已受理。另接可靠的原回执查询后才能核实 |
| `weixin_ilink` 微信绑定机器人 | 仅扫码者与机器人的私聊 | 仅凭原会话令牌回复。普通联系人、群聊、主动发送、引用、@、语音发件及交互按钮均关闭 | 单独的 `ret=0` 不能证明送达，保留待核对 |

## 来信来源与回复边界

渠道插件元数据统一声明 `inbound_mentions`、`structured_mentions` 与 `threaded_replies`，分别代表原生点名接收、原生提及发送与原消息关联回复。社交插件从账号连接使用的同一份能力描述生成声明。声明只表示代码提供该能力，具体账号仍按已核实的连接能力、号主授权及位置决定是否开放。B 站评论的收件与楼内回复共用真实 UID、楼根和回复目标；动态正文声明原生提及发送能力。Telegram 接收的用户名提及须有平台实体并匹配当前机器人登记的用户名，实体区间按 UTF-16 解析；用户 ID 提及直接核实该账号。参见 [Telegram Bot API 格式说明](https://core.telegram.org/bots/api#formatting-options)。

渠道插件按事件类型、发送方身份和会话关系提供 [来源枚举](../../../src/tuber_studio/core/inbound.py)。用户私信和群聊可进入社交判断，随后仍需校验账号、角色、会话授权与互动条件。用户会话表示平台事件符合该会话契约，不能证明对方一定是真人。来源分类不授予号主权限。

QQ 回调区分机器人和普通作者，微信个人桥按联系人类型区分个人与公众号，未知联系人保留待核实，iLink 仅适配绑定者的用户消息。通知、服务消息、本人发出与来源不明的社会事件不会作为回复依据、私人记忆或语音转写输入。入群、离群、撤销等生命周期事件仍更新相应状态。渠道工作台显示最近事件来源。B 站来信与其他互动通知的统计见[私信规范](private-messages.md)。

## 单发表情

图片从[共享图库](memes.md)选择。账号授权与 `VisualChannelProfile` 共同限定可用格式。旧会话需重新连接才能取得新能力，连接后按需要授权 `image_direct`（私聊静图）、`gif_direct`（私聊 GIF）、`image_group`（群聊静图）或 `gif_group`（群聊 GIF）。主动联系、群聊和私聊权限仍单独检查。

| 渠道 | 单图 | 发送与限制 |
| --- | --- | --- |
| QQ | PNG、JPEG，每张最多 5 MiB | 按原目标走[单聊上传](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_users_user_openid_files.post.html)或[群聊上传](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_files.post.html)。`srv_send_msg=false` 仅取文件凭证，使用该凭证提交一次 `msg_type=7`。图文卡片是另一个消息类型 |
| 普通微信 | PNG、JPEG、GIF | 仅当本机适配器对相应账号和位置声明支持，使用 FileBox 向原联系人或群发送 |
| 微信 iLink | PNG、JPEG、GIF | 仅限回应绑定者。[腾讯客户端的图片分流](https://github.com/Tencent/openclaw-weixin/blob/main/src/messaging/send-media.ts)覆盖 [GIF](https://github.com/Tencent/openclaw-weixin/blob/main/src/media/mime.ts)。按协议取上传参数、加密上传到 `novac2c.cdn.weixin.qq.com/c2c/upload`，再用原会话令牌提交图片。其他上传地址暂不开放 |

这三个适配器均未开放单次图文、原生表情或点赞。iLink 的[图片说明文字](https://github.com/Tencent/openclaw-weixin/blob/main/src/messaging/send.ts)需要单独发一条消息。自动决策和工作台均只提供可用的动作，不将图文拆成多次提交。图片不能同时引用或提及。单图不填占位正文，被拒或未取得回执时不补发文字。只有核实成功的图片才记入图库使用记录，动图是否播放仍需在接收端检查。

## 语音消息

工坊支持异步语音条。当前三个适配器都没有接听或拨打实时电话的信令与双向音轨，工坊内的语音通话单独运行。接入新的语音渠道沿用 [SocialChannel](../../../src/tuber_studio/core/social.py) 和 [语音消息服务](../../../src/tuber_studio/agent/social/voice.py)。

| 身份 | 收件 | 发件 |
| --- | --- | --- |
| QQ 机器人 | 验签后读取原生语音的参考转写，缺失时只下载经校验的语音来源。普通附件不触发转写 | 单聊和群聊都用 [QQ 富媒体](https://bot.q.qq.com/wiki/develop/api-v2/server-inter/message/rich-media.html) 的 SILK 语音。上传 `file_type=3`，`srv_send_msg=false`，再提交一次 `msg_type=7` |
| 普通微信号 | 需本机桥和宿主支持读取原生 Audio | 需宿主支持发送原生 SILK 语音及返回对应类型，按下方桥接说明验证 |
| iLink | 仅绑定者单聊的 [VoiceItem](https://github.com/Tencent/openclaw-weixin/blob/main/src/api/types.ts)。优先平台转写，缺失时按 [CDN 接收协议](https://github.com/Tencent/openclaw-weixin/blob/main/src/cdn/pic-decrypt.ts) 取原音 | 未开放原生语音发送，仍可用已授权的文字或图片回复 |

升级时按锁文件重建环境镜像，确保 `silk-python` 与 FFmpeg 可用。普通微信需同步升级本机桥。旧账号不自动增权，重新连接后在「渠道权限」分别开启私聊、群聊对应的接收和发送语音权限。新权限沿用 `system.social.capabilities` 的号主授权。群消息仍受提及、成员状态和静音限制。

- 收件先校验会话、原消息和授权。可用的平台转写优先，缺失时经受限解码后送已配置的 Omni 转写。音频按单条最大 5 MiB、解码后 60 秒控制。手动模式会转写获准接收的语音，主动起草或自动回复仍须满足作息与运营授权。急停暂停处理。语音转写不能核验身份，也不执行号主命令。
- 发送时 `POST /conversations/{key}/send` 带 `request_id`、`voice: true` 和非空 `text` 口播稿。回复、草稿沿用 `reply_to`、`draft_id`。不可同时带图、引用或提及。会话详情的 `media.can_send_voice` 和 `media.voice_speed` 给出可用性和配音速度。发送采用当前角色参考音色，逐句核对合成结果，再以 1.25 倍速编码。超长拒绝整条发送。
- 对语音来信，社交决策仍可选择沉默、表情或正常回复。仅对已获语音发送权限的纯文字答复预选语音，手工审核可以明确切换。配音失败保留待审稿，提交失败不补发文字，结果不明只核对原回执。
- 消息的 `voice` 标明语音，`text` 分别展示收到的转写与发出的口播稿，`duration_ms=0` 表示未测时长。工坊不提供语音条音频下载，不将原始字节写入消息表或公共试听目录。临时媒体来源加密保存，处理完成后去除。平台回执无法证明对方播放过。

## QQ 开放平台

填 AppID 和 AppSecret，用[平台凭证与本人接口](https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/access-token.html)核实机器人。将工作台给出的 `/api/v1/operations/social/callbacks/qq` 单独映射到公网 HTTPS，保留请求头与原始字节。无需开放管理接口。先完成[地址验证](https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/event-emit/webhook.html)，再接收[经过签名验证的回调](https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/interface-framework/sign.html)。本机与平台时钟相差超过 5 分钟会拒绝回调。

订阅[单聊](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/c2c_message_create.html)、群 @ 或[全量群消息](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/group_message_create.html)。消息索引用于归并与引用，原始消息 ID 用于被动回复。对同一来源只提交一次，不将过期回复改为主动消息。平台的[消息规则](https://bot.q.qq.com/wiki/develop/api-v2/server-inter/message/overview.html)、[单聊响应](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_users_user_openid_messages.post.html)与[群聊响应](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_messages.post.html)分别约束能否触达和发送结果。断开连接后本机不再受理该账号回调，平台侧凭据仍由开发者管理。

### 工作站回调入口

启用 [社交覆盖文件](../../../deploy/omni/workstation-social.compose.yml) 后，工作站只向宿主机回环地址发布 `http://127.0.0.1:17852/api/v1/operations/social/callbacks/qq`。端口可用部署变量 `TUBER_QQ_CALLBACK_PORT` 调整。将获准使用的公网 HTTPS 站点同一路径代理到这个地址，保留请求体和 QQ 签名头。此地址不加工作台网页前缀。不要公开管理端口。独立入口不接受查询串、其他路径、非 POST 方法或超过 1 MiB 的请求，不向核心转发 Cookie、工作台凭据，也不重试提交。

在「渠道活动 → 社交会话 → 连接与权限 → QQ 机器人」填写 AppID 和 AppSecret。连接成功后，在开放平台登记上述公网 HTTPS 地址、配置允许的事件订阅，最后在工坊按需开启会话权限。离线账号会拒绝回调。仅有本地入口时，平台还不能投递事件。

## 普通微信号

### 工作站托管扫码

1. 在「渠道活动 → 社交会话 → 连接与权限 → 微信独立账号」点「连接账号」。只有这一步会申请二维码。若还在获取，稍后点「检查验证状态」。
2. 用专用普通微信号扫码并在手机上确认。在工坊点「检查验证状态」，核对微信身份。确认无误后再点一次完成连接，账号不对请取消。配对最长 3 分钟，过期后重新连接。二维码和票据只用于本次配对。
3. 按「渠道权限」确认已验证的收发范围。扫码不会开通自动外发或授予号主命令权限。宿主退出、重启或换号后需重新连接。断开时工坊先撤销本机授权，再停止对应的宿主会话。手机上的登录设备仍由号主管理。

宿主镜像从 [独立目录](../../../connectors/wechaty/) 的锁文件构建。仅通过专用 Unix 套接字向核心提供控制面和已认证的桥接协议，登录驱动和回执卷与工坊业务库分开。未挂载套接字的部署仍用下方手动方式。宿主不应挂载工坊管理令牌、核心数据卷或 Docker 套接字。

默认使用 [WeChat4U](https://wechaty.js.org/docs/puppet-providers/wechat4u)，能否登录需由微信对具体账号确认。默认提供私聊、群聊非提及接收、主动消息、静图和接收语音的可授权项。没有原生提及 ID 时不能认作被点名。驱动发件未返回可靠消息 ID 时工坊会保留待核对，不能据此再发。不要把文件发送当作原生语音。需要其他能力时可在宿主的私有 Compose 覆盖中将经核验的普通微信 Puppet Service 令牌文件只读挂载到宿主，设置 `PUPPET_SERVICE_TOKEN_FILE` 为容器内路径，并通过 `HOST_CAPABILITIES` 列出实测能力（逗号分隔）。切换前断开旧账号，确认服务商和数据范围，不能仅凭服务名启用语音。托管模式未接入第三方回查服务。

### 自管桥接

需要同机、已由号主登录 Aqua 专用普通微信号的 Wechaty 进程。工作站镜像内置模块路径为 `/opt/tuber/connectors/wechaty/bridge.mjs`。宿主与核心需要共享回环网络，例如用单独服务共享核心网络命名空间。自管模式由号主提供登录驱动。部署时应在手机和对应适配器分别核对该身份，排除企业微信、客服号和其他账号。只加载经过核实的普通微信适配器。通用 Wechaty 接口无法独立证明账号类型。

以下代码放在已登录的宿主项目中，按实际位置导入 [bridge.mjs](../../../connectors/wechaty/bridge.mjs)。离线测试使用 Node 24 及内置 SQLite。每个账号单独指定本机私有数据库文件，密钥使用安全随机生成的 32 字节 base64url 字符串，保留在本机密钥管理中。

```js
import { attachWechaty } from "./connectors/wechaty/bridge.mjs"

const bridge = await attachWechaty(bot, {
  accountId: process.env.AQUA_WEIXIN_ID,
  token: process.env.AQUA_WEIXIN_BRIDGE_TOKEN,
  database: process.env.AQUA_WEIXIN_JOURNAL,
  port: 17851,
  capabilities: [],
})
```

在工作台使用相同的专用账号 ID、端口、密钥连接。只访问 `127.0.0.1`，不得将桥接对外转发。宿主结束时调用 `await bridge.close()`。同账号同密钥重启可续读本机已保存事件，无法补回宿主离线时平台未推送的消息。工作台断开会清除桥接会话及收件队列，保留加密的防重记录。更换账号或微信退出会使会话失效。

- 先用已获准的真实对象验证[普通好友](https://wechaty.js.org/docs/api/contact)双向私聊，再按结果声明 `direct`、`proactive_direct`。不主动申请或自动通过好友。
- 单独验证普通群邀请、人工入群与退群，确认[群成员](https://wechaty.js.org/docs/api/room)与[消息](https://wechaty.js.org/docs/api/message)身份后，才声明 `group`，并分别核实 `mentions`、`unmentioned`、`mention_send`、`proactive_group`。仅使用原生提及 ID。桥接不邀请、不自动接受邀请。修改声明后重新连接并授权。
- 仅当宿主能按平台原记录核实账号、对象、正文、提及及回执时，才配置 `readback` 并传入 `async verifyReceipt({accountId, scope, peer, text, mention, receipt})`。查询核实后返回 `true`。无返回 ID、连接中断或记录不全时，禁止通过重发验证。
- 若宿主已验证微信适配器可使用 [FileBox](https://github.com/huan/file-box) 发送图片，从宿主的 `file-box` 导入 `FileBox`，连同已验证的图片权限传入 `attachWechaty`。桥接只接收图像字节，不读取路径或远程 URL。回查图片另需 `async verifyImageReceipt({accountId, scope, peer, image, receipt})`，用原平台记录核对图片指纹 `image.sha256`、目标和回执后返回 `true`。文本回查不能核实图片，没有图片回查能力时保持原状态。

### 普通微信语音条

语音条按接收与发送、好友与群分别核验。仅在对应的 `direct` 或 `group` 基础上声明下列能力，群消息仍需按实际提及情况开启 `mentions` 或 `unmentioned`。桥接未提供实时语音通话。

- 接收用 `receive_voice_direct` 或 `receive_voice_group`。宿主须支持 [Wechaty 原生 Audio、按 ID 查缓存及读取 FileBox](https://wechaty.js.org/docs/api/message)。收件队列只记录语音来源。获准读取后，桥接通过本机 `/v1/voice` 核对登录会话、原消息、发送人、好友或群成员状态，再取音频。缓存过期或重启后无法找回原消息时，语音可能无法转写。
- 发送用 `voice_direct` 或 `voice_group`，同时传入宿主的 `FileBox`。先确认适配器能按 [PadLocal 语音协议](https://github.com/wechaty/puppet-padlocal/wiki/API-%E4%BD%BF%E7%94%A8%E6%96%87%E6%A1%A3-%28TypeScript-JavaScript%29) 将 `.sil`、`audio/silk` 和毫秒时长 `metadata.voiceLength` 作为原生语音发送。桥接限制单条 60 秒、5 MiB，只发语音。仅能发文件的适配器应关闭发送能力。
- 受理须核对本人、目标、原生 Audio 类型和消息 ID。附件、无 ID 或结果不明时保持待核对，不补发。启用 `readback` 后还需单独提供 `async verifyVoiceReceipt({accountId, scope, peer, voice, receipt})`，从平台原记录核实身份、目标、回执、语音类型和内容指纹 `voice.sha256` 后才返回 `true`。接收端播放另行验收。

## 微信 iLink

按[腾讯公布的绑定与消息协议](https://github.com/Tencent/openclaw-weixin/blob/main/docs/protocol.md)走本人扫码绑定，点击「检查验证状态」，仅在手机提示时输入配对数字。长轮询保存游标，断开时通知服务端停止。扫码者、机器人、普通账号各自绑定，不能凭扫码获得号主权限。协议类型中的 `group_id` 不构成普通微信群能力证明。

离线验收用 `uv run --locked pytest tests/infra/test_social_transports.py tests/infra/test_qq_voice.py tests/infra/test_personal_voice.py tests/infra/test_ilink_voice.py tests/agent/test_social_channels.py tests/agent/test_social_voice.py tests/app/test_social_identity.py tests/browser/social_acceptance.py` 和 `node --test connectors/wechaty/bridge.test.mjs`。平台确认发送与接收端实际显示、播放需分开记录。

## 工作台与接口

在「渠道活动 → 社交会话」打开会话，或用 `#social/accounts` 管理账号。除平台签名回调外，下表均要求工坊管理员身份。路径相对于 `/api/v1/operations/social`，请求与响应字段以 OpenAPI 为准。

| 操作 | 接口 |
| --- | --- |
| 读取渠道能力、身份、策略版本、生效策略、临时覆盖与会话列表 | `GET /api/v1/operations/social`（前缀本身） |
| 读取已核验号主、原会话与分离授权视图（供跨日联系与工坊来电查询） | `GET /api/v1/operations/social/owner-authorization` |
| 更新授权（含首选联系渠道、工坊来电、互动模式、私聊委派、外部确认、主动媒体、渠道来电） | `PUT /policy`，带上当前 `revision` 和完整 `policy`，遗漏已连接渠道会收回其权限。版本冲突返回 409，刷新后核对 |
| 管理有时效的临时授权覆盖 | `POST /overrides`、`DELETE /overrides/{override_id}`、`DELETE /overrides`（到期、撤权、重启清理与换号失效） |
| 查询或向已授权外部渠道派发待批控制确认（T1 / 受限 T2） | `GET /approvals`、`POST /approvals/{request_id}/dispatch`、`POST /t2-approvals/{approval_id}/dispatch` |
| 连接、断开、收件、打开指定会话 | `POST /channels/{channel}/login`、`/logout`、`/sync`、`/open`，后面三项沿用相同渠道前缀 |
| 核验与撤回号主 | `POST /conversations/{key}/challenge`、`DELETE /channels/{channel}/owner` |
| 会话详情与联系人关联 | `GET /conversations/{key}`，对该路径下的 `/link` 使用 POST 关联、DELETE 解除 |
| 静音、起草、主动联系判断、提交 | 会话路径下分别 POST 到 `/mute`、`/draft`、`/outreach`、`/send` |
| 共享本人原话、弃稿、核对原回执 | `PUT /messages/{key}/sharing`、`POST /messages/{key}/discard`、`POST /messages/{key}/recheck` |

会话详情的 `media` 字段包含单图与图文开关、允许的 MIME 类型及候选列表。发送时提交 `request_id` 和 `meme_id`，被动回复带上 `reply_to`，接受待审稿时同时提交 `draft_id`，保留原图编号。发送接口不接受文件路径、图片地址或字节。消息记录中的 `meme_url` 用于查看仍可用的原图。

接入由渠道插件报告能力。授权取账号已核实能力与号主勾选项的交集。普通来信可手动处理、自动起草或自动回复。自动处理同时受运营总开关、紧急停止和互动时段约束。主动联系判断可选择沉默或生成待审稿。未知回执不自动重发，进程中断时正在发送的消息也转入待核对。

号主从工坊生成的一次性口令只在指定账号的目标私聊中有效，五分钟内用本人原话核验。另开「号主私聊委派」后才能路由到已启用的号主技能（含 QQ 委派 B 站评论并 `@我`，按绑定 B 站 UID 核实对象，待核对状态不报成功，与长期自动发布权限分离）；在设置页另行显式开启「外部高危确认」后，该渠道才能接收并确认统一控制面的待批 T1 预览（Telegram `apv/cnl` 按钮或 QQ/微信 `CONFIRM/CANCEL` 确认码）以及专用受限 T2 通道的已注册运营自动发布/私信自动发送开关二次确认（Telegram `t2a/t2c` 按钮或 QQ/微信 `T2CONFIRM/T2CANCEL` 确认码）。从外部私聊提出受限 T2 申请须同时具备「普通委派」与「外部高危确认」两项独立权限，且仅创建短时效预览并绑定原会话、操作值、预览版本、账号角色版本与权限 epoch，拒绝普通 T1 混用、默认未授权渠道、群聊、语音、转发、引用、过期、换绑、预览后改值与重复请求。明确委派按单次授权处理，结果返回原私聊。低风险设置经过控制面预览和提交（含 `system.social.preferred_contact_channel` 持久或临时覆盖）。登录、凭据、换绑、清库及修改渠道自身授权均禁止经外部确认，仍在工作台专页办理。

首选渠道由社交策略统一保存。群消息、转发、引用、过期消息与审批码不算号主对约定的答复。`SocialService` 提供 `owner_authorization()`、`resolve_owner_session()`、`check_owner_action()`、`subscribe_verified_dm()` 与 `deliver_proactive()` / `recheck_delivery()` 供跨日联系（`agent/heartbeat/contact_adapter.py`）与工坊来电（`PrivateCallManager`）在 L4 `app/contact_wiring.py` 复用 `owner_endpoints`、统一 `studio_incoming_calls` / `PrivateCallPolicy.incoming_enabled` 开关，并在策略修改、临时覆盖、撤权、停共享与换绑时即时对账；外部渠道发起语音/视频通话仅限已核验原生来电能力，无原生能力时显式拒绝且禁止发送工坊加入链接兜底。联系人关联和记忆授权详见[记忆规范](../foundation/memory.md)。

社交判断按当前授权的会话加载时间线。每个来源保留发言人、时间、引用与回复对应关系，角色端按来源返回话题关联和未答状态。同群话题可以交错，跨日引用仍回到获准的原消息。明确引用的内容与当前来信一起保留，其他历史和获准的联系人摘录按[完整请求预算](../foundation/context-and-compaction.md)处理。本人已送达但依赖私有授权或故事的消息仅保留位置，不回填正文。决策与提交前复验来源版本，撤权、删改或切换账号后须重新判断。模型窗口不写回社交原文或收件目标。

工作台的 `GET /api/v1/operations/social/conversations/{key}` 每页默认返回 50 条，可用 `limit` 指定 1–100 条。传回 `before` 或 `after` 消息 ID 读取上一页或下一页。点击「查看话题」用 `topic` 指定同会话、当前授权的原消息 ID，沿可验证的引用、回复和已有话题关联查看上下文。授权变化或游标不属于该话题时请求失效。分页只影响展示，既不裁剪模型输入，也不改变收件人。跨页草稿带回对应原消息，其他不在当前页的编辑目标暂停发送。消息、转写、授权和回执变更通过会话修订号触发工作台刷新详情。起草异常可由人工接手，已拦截的来源仍不可回复。

工坊使用运行目录内的 `social-session-key` 加密本地会话凭据、二维码内容、轮询游标和回复上下文。单独妥善保管此密钥。工坊数据库仍含会话正文和回执，备份也需要限制访问。密钥丢失后应重新登录，不应复制他人密钥或把运行库提交到仓库。
