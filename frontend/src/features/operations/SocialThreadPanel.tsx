import { originLabel } from "./messageLabels";
import { useEffect, useRef, useState } from "react";
import { SocialMemePicker } from "./SocialMemePicker";
import { apiDelete, apiPost, apiPut, studioPath } from "@/shared/api/client";
import { errorMessage } from "@/shared/lib/errors";
import { accessFor, messageLabel, scopeLabel, socialTime, type SocialAccount, type SocialConversation, type SocialMessage, type SocialMutation, type SocialOverview, type SocialThread, type TimelineQuery } from "./socialModel";
import styles from "./SocialPage.module.css";

export interface SocialEdit {
  text: string;
  voice: boolean;
  meme: string;
  source: string;
  draft: string;
  quote: boolean;
  mention: string;
  request?: { key: string; id: string };
}

export const EMPTY_EDIT: SocialEdit = { text: "", voice: false, meme: "", source: "", draft: "", quote: false, mention: "" };

export function SocialThreadPanel({ thread, conversation, account, overview, busy, edit, changeEdit, mutate, refresh }: {
  thread: SocialThread | null;
  conversation: SocialConversation;
  account: SocialAccount;
  overview: SocialOverview;
  busy: boolean;
  edit: SocialEdit;
  changeEdit: (edit: SocialEdit) => void;
  mutate: SocialMutation;
  refresh: (query?: TimelineQuery) => Promise<void>;
}) {
  const current = thread?.conversation.id === conversation.id ? thread : null;
  const messages = current?.messages || [];
  const access = accessFor(overview, account.profile.id);
  const capable = (name: string) => account.capabilities.includes(name) && access.capabilities.includes(name);
  const writable = account.state === "connected" && account.enabled && capable(conversation.scope) && !conversation.muted && !conversation.left;
  const source = messages.find((message) => message.id === edit.source) ?? current?.originals?.find((message) => message.id === edit.source);
  const draft = messages.find((message) => message.id === edit.draft);
  const submitted = new Set(messages.filter((message) => message.direction === "out" && ["sending", "uncertain", "accepted", "verified"].includes(message.state)).map((message) => message.reply_to));
  const drafted = new Set(messages.filter((message) => message.direction === "out" && message.state === "draft").map((message) => message.reply_to));
  const replyable = (message: SocialMessage) => Boolean(message.text) && !message.has_submission && !submitted.has(message.id) && !["blocked", "handled", "command", "discarded", "processing"].includes(message.state);
  const unresolved = messages.some((message) => message.direction === "out" && message.reply_to === edit.source && ["sending", "uncertain"].includes(message.state));
  const sourceReady = source && replyable(source);
  const hasText = Boolean(edit.text.trim());
  const canVoice = writable && capable(`voice_${conversation.scope}`) && current?.media?.can_send_voice;
  const availableImage = current?.media?.candidates?.some((item) => item.meme_id === edit.meme);
  const compatible = edit.meme
    ? availableImage && (hasText ? current?.media?.bundled : current?.media?.standalone)
    : hasText && (!edit.voice || canVoice);
  const allowSend = current && writable && !unresolved && compatible && (!edit.draft || draft?.state === "draft") && (sourceReady || (!edit.source && capable(`proactive_${conversation.scope}`)));
  const proactive = writable && !edit.voice && !edit.meme && !edit.source && !edit.draft && capable(`proactive_${conversation.scope}`);
  const scroller = useRef<HTMLDivElement | null>(null);
  const [atBottom, setAtBottom] = useState(true);
  const lastMessage = messages.at(-1)?.id;
  const lastText = messages.at(-1)?.text;

  useEffect(() => {
    if (scroller.current && atBottom) scroller.current.scrollTop = scroller.current.scrollHeight;
  }, [lastMessage, lastText, atBottom]);

  const chooseReply = (message: SocialMessage) => {
    changeEdit({ ...(edit.draft ? EMPTY_EDIT : edit), source: message.id, draft: "", quote: false, mention: "" });
  };
  const chooseDraft = (message: SocialMessage) => {
    changeEdit({ ...EMPTY_EDIT, draft: message.id, source: message.reply_to, text: message.text, voice: message.voice, meme: message.meme_id || "" });
  };

  function requestFor(key: string) {
    const id = edit.request?.key === key ? edit.request.id : (
      typeof crypto.randomUUID === "function" ? crypto.randomUUID()
        : Array.from(crypto.getRandomValues(new Uint8Array(16)), (value) => value.toString(16).padStart(2, "0")).join("")
    );
    changeEdit({ ...edit, request: { key, id } });
    return id;
  }

  async function send() {
    if (!allowSend || busy) return;
    const payload = {
      text: edit.text,
      voice: edit.voice,
      meme_id: edit.meme || undefined,
      reply_to: edit.source || undefined,
      draft_id: edit.draft || undefined,
      quote: capable("quote") && edit.quote,
      mention: capable("mention_send") ? edit.mention || undefined : undefined,
    };
    const id = requestFor(JSON.stringify(payload));
    if (await mutate(() => apiPost("/api/v1/operations/social/conversations/{key}/send", {
      pathParams: { key: conversation.id }, body: { ...payload, request_id: id },
    }), "已记录发送结果，请查看消息回执")) {
      changeEdit(EMPTY_EDIT);
    }
  }

  async function outreach() {
    if (!proactive || busy || !edit.text.trim()) return;
    const reason = edit.text.trim();
    const id = requestFor(JSON.stringify({ outreach: reason }));
    if (await mutate(() => apiPost("/api/v1/operations/social/conversations/{key}/outreach", {
      pathParams: { key: conversation.id }, body: { reason, request_id: id },
    }), "已记录主动联系判断，请查看会话中的草稿或收尾结果")) changeEdit(EMPTY_EDIT);
  }

  return (
    <div className={styles.thread} aria-label="会话消息">
      <header className={styles.threadHeader}>
        <div className={styles.summary}>
          <div>
            <h2>{conversation.name || conversation.peer}</h2>
            <p className={styles.minor}>{scopeLabel(conversation.scope)} · {account.profile.name} · {conversation.peer}</p>
          </div>
          <div className={styles.line}>
            {conversation.owner && <span className={styles.badge}>号主</span>}
            {conversation.muted && <span className={styles.badge}>已静音</span>}
            {conversation.left && <span className={styles.badge}>已离开</span>}
          </div>
        </div>
        {current && (current.before || current.after || current.topic) && <nav className={styles.line} aria-label="会话时间线">
          {current.topic && <span className={styles.badge}>关联话题</span>}
          {current.before && <button type="button" className="win-link-btn" disabled={busy} onClick={() => void refresh({ before: current.before, topic: current.topic || undefined })}>更早消息</button>}
          {current.after && <button type="button" className="win-link-btn" disabled={busy} onClick={() => void refresh({ after: current.after, topic: current.topic || undefined })}>更新消息</button>}
          {(current.topic || current.after) && <button type="button" className="win-link-btn" disabled={busy} onClick={() => void refresh({})}>返回最新会话</button>}
        </nav>}
      </header>
      <div className={styles.messages} ref={scroller} onScroll={(event) => {
        const node = event.currentTarget;
        setAtBottom(node.scrollHeight - node.clientHeight - node.scrollTop < 36);
      }}>
        {!current && <p className={styles.empty} role="status">正在读取会话…</p>}
        {current && !messages.length && <p className={styles.empty}>暂无消息记录</p>}
        {messages.map((message) => (
          <article key={message.id} className={styles.message} data-outgoing={message.direction === "out"}>
            <div className={styles.line}>
              <strong>{message.name || (message.direction === "out" ? overview.character : message.sender)}</strong>
              <span className={styles.minor}>{originLabel(message.source_kind)}</span>
              <span className={styles.minor}>{socialTime(message.at)}</span>
              {message.mentioned && <span className={styles.badge}>提及</span>}
              {message.forwarded && <span className={styles.badge}>转发</span>}
              {message.voice && <span className={styles.badge}>
                {message.direction === "out" ? "语音口播稿" : message.text ? "语音转写" : "语音条"}
                {message.duration_ms > 0 && ` · ${Math.ceil(message.duration_ms / 1000)} 秒`}
              </span>}
            </div>
            {message.quote && <p className={styles.minor}>引用 · {message.quote}</p>}
            {message.meme_id && (message.meme_url
              ? <img className={styles.sentImage} src={studioPath(message.meme_url)} alt="消息表情" loading="lazy" />
              : <span className={styles.minor}>表情预览不可用</span>)}
            {message.text && <div className={styles.bubble}>{message.text}</div>}
            <div className={styles.line}>
              <span className={styles.badge}>{message.direction === "in" && message.state === "draft" ? "已生成草稿" : messageLabel(message.state)}</span>
              {message.direction === "in" && <>
                {message.topic_source && !current?.topic && <button className="win-link-btn" type="button" disabled={busy} onClick={() => void refresh({ topic: message.topic_source })}>查看话题</button>}
                <button className="win-link-btn" type="button" disabled={busy || !writable || !replyable(message)} onClick={() => chooseReply(message)}>回复</button>
                <button className="win-link-btn" type="button" disabled={busy || !writable || !replyable(message) || message.has_draft || drafted.has(message.id)} onClick={() => void mutate(() => apiPost("/api/v1/operations/social/conversations/{key}/draft", {
                  pathParams: { key: conversation.id }, body: { message_id: message.id },
                }), "已记录回复判断")}>生成草稿</button>
              </>}
              {message.direction === "out" && message.state === "draft" && <>
                <button type="button" className="win-link-btn" disabled={busy || !writable} onClick={() => chooseDraft(message)}>编辑草稿</button>
                <button type="button" className="win-link-btn" disabled={busy} onClick={() => void mutate(() => apiPost("/api/v1/operations/social/messages/{key}/discard", { pathParams: { key: message.id }, body: {} }), "草稿已退回")}>退回草稿</button>
              </>}
              {["accepted", "uncertain"].includes(message.state) && <button type="button" className="win-link-btn" disabled={busy || !capable("readback")} onClick={() => void mutate(() => apiPost("/api/v1/operations/social/messages/{key}/recheck", { pathParams: { key: message.id }, body: {} }), "已核对发送回执")}>核对回执</button>}
            </div>
            {message.reason && <p className={styles.minor}>{message.reason}</p>}
            {message.receipt && <p className={styles.minor}>回执 · {message.receipt}{message.voice && " · 无法确认对方是否播放"}</p>}
            {message.direction === "in" && conversation.scope === "direct" && !conversation.owner && !message.quote && !message.forwarded && (message.shareable || message.shared) && (
              <div className={styles.memoryGrant}>
                <p className={styles.minor}>{message.shared ? "已授权这条私聊记忆" : "可授权这条私聊记忆"}</p>
                <p className={styles.minor}>仅用于同一人物以下已关联账号的私聊回应：</p>
                <ul>{message.share_targets.map((target) => <li key={target}>{target}</li>)}</ul>
                <button type="button" className="win-btn" disabled={busy || (!message.shared && !message.shareable)} onClick={() => void mutate(() => apiPut("/api/v1/operations/social/messages/{key}/sharing", {
                  pathParams: { key: message.id }, body: { enabled: !message.shared, revision: message.sharing_revision },
                }), message.shared ? "此条记忆授权已撤回" : "此条记忆授权已保存")}>{message.shared ? "撤回此条记忆授权" : "授权此条记忆"}</button>
              </div>
            )}
          </article>
        ))}
      </div>
      <div className={styles.composer}>
        {(edit.source || edit.draft) && <div className={styles.summary}>
          <span className={styles.truncate}>{(edit.source && !source) || (edit.draft && !draft) ? "关联消息不在当前页，已暂停发送" : (draft ? "正在编辑草稿" : "回复 " + (source?.name || source?.sender)) + " · " + (source?.text || draft?.text)}</span>
          <button type="button" className="win-link-btn" disabled={busy} onClick={() => changeEdit(edit.draft ? EMPTY_EDIT : { ...edit, source: "", quote: false, mention: "" })}>取消关联</button>
        </div>}
        {unresolved && <p className={styles.warning}>有发送结果待核对。请先核对回执，再继续发送。</p>}
        {!writable && <p className={styles.minor}>当前会话没有生效的发送权限。</p>}
        {writable && !edit.voice && <SocialMemePicker media={current?.media} selected={edit.meme} locked={Boolean(edit.draft)} busy={busy}
          onSelect={(meme) => changeEdit({ ...edit, meme, mention: "", quote: false })} />}
        {edit.meme && availableImage && !compatible && <p className={styles.warning}>
          {hasText ? "这个位置只能单发表情，请移除表情或清空正文。" : "这个位置需要同时填写正文。"}
        </p>}
        {edit.voice && current && !canVoice && <p className={styles.warning} role="alert">
          此会话暂时无法发送语音。口播稿已保留，取消勾选「发送语音条」可改发文字。
        </p>}
        {edit.voice && <p className={styles.minor}>
          语音口播稿{current?.media?.voice_speed ? ` · ${current.media.voice_speed} 倍语速` : ""} · 仅发送合成语音条
        </p>}
        <textarea aria-label={edit.voice ? "语音口播稿" : "回复正文"} placeholder={edit.voice ? "输入要说的话…" : source ? "输入回复内容…" : proactive ? "输入拟发送正文，或填写希望她判断的联系缘由…" : "选择消息回复…"} value={edit.text} disabled={busy || !writable || !current}
          onChange={(event) => changeEdit({ ...edit, text: event.target.value })} />
        {proactive && <p className={styles.minor}>选择「让她判断是否主动联系」时，输入内容作为私下缘由交给她，生成草稿后才可审核发送。</p>}
        <div className={styles.summary}>
          <div className={styles.line}>
            {!edit.meme && (canVoice || edit.voice) && <label>
              <input type="checkbox" checked={edit.voice} disabled={busy}
                onChange={(event) => changeEdit({ ...edit, voice: event.target.checked, quote: false, mention: "" })} /> 发送语音条
            </label>}
            {source && !edit.meme && !edit.voice && capable("quote") && <label><input type="checkbox" checked={edit.quote} onChange={(event) => changeEdit({ ...edit, quote: event.target.checked })} disabled={busy} /> 引用原消息</label>}
            {source && !edit.meme && !edit.voice && conversation.scope === "group" && capable("mention_send") && <label><input type="checkbox" checked={edit.mention === source.sender} disabled={busy} onChange={(event) => changeEdit({ ...edit, mention: event.target.checked ? source.sender : "" })} /> 提及发言者</label>}
            <button className="win-link-btn" type="button" disabled={busy} onClick={() => void refresh()}>刷新消息</button>
          </div>
          <div className={styles.actions}>
            {proactive && <button type="button" className="win-btn" disabled={busy || !current || !edit.text.trim() || unresolved} onClick={() => void outreach()}>让她判断是否主动联系</button>}
            <button type="button" className="win-btn primary" disabled={busy || !current || !allowSend} onClick={() => void send()}>{busy ? "正在处理…" : edit.voice ? "发送语音" : "发送消息"}</button>
          </div>
        </div>
      </div>
    </div>
  );
}

export function SocialConversationInspector({ thread, conversation, account, overview, busy, mutate, refresh }: {
  thread: SocialThread | null;
  conversation: SocialConversation;
  account: SocialAccount;
  overview: SocialOverview;
  busy: boolean;
  mutate: SocialMutation;
  refresh: () => Promise<void>;
}) {
  const pathParams = { key: conversation.id };
  const [challenge, setChallenge] = useState<{ code: string; expires_at: number } | null>(null);
  const [challenging, setChallenging] = useState(false);
  const [challengeError, setChallengeError] = useState("");
  const [link, setLink] = useState("");
  const others = overview.conversations.filter((item) => item.channel !== conversation.channel && item.scope === "direct" && !item.owner && !item.left);
  const canVerify = account.state === "connected" && !account.owner_uid && !conversation.muted && !conversation.left && !conversation.person_id && accessFor(overview, account.profile.id).capabilities.includes("direct");
  async function createChallenge() {
    setChallenging(true);
    setChallengeError("");
    try {
      const next = await apiPost("/api/v1/operations/social/conversations/{key}/challenge", { pathParams, body: {} });
      setChallenge(next);
    } catch (error) {
      setChallengeError(errorMessage(error));
    } finally {
      setChallenging(false);
    }
  }
  return (
    <aside className={styles.inspector} aria-label="会话上下文">
      <section>
        <h3>会话管理</h3>
        <dl className={styles.fields}>
          <div><dt>发送账号</dt><dd>{account.name || account.account_id || account.profile.name}</dd></div>
          <div><dt>会话状态</dt><dd>{conversation.muted ? "已静音" : conversation.left ? "已离开" : messageLabel(conversation.state)}</dd></div>
          <div><dt>最近活动</dt><dd>{socialTime(conversation.updated_at)}</dd></div>
        </dl>
        <button type="button" className="win-btn" disabled={busy} onClick={() => void mutate(() => apiPost("/api/v1/operations/social/conversations/{key}/mute", { pathParams, body: { muted: !conversation.muted } }), conversation.muted ? "已取消静音" : "会话已静音")}>{conversation.muted ? "取消静音" : "静音会话"}</button>
      </section>
      {conversation.scope === "direct" && <>
        <section>
          <h3>号主身份与权限</h3>
          {conversation.owner ? <>
            <span className={styles.badge} data-state="connected">已验证号主</span>
            <button type="button" className="win-btn danger" disabled={busy} onClick={() => void mutate(() => apiDelete("/api/v1/operations/social/channels/{channel}/owner", { pathParams: { channel: account.profile.id } }), "号主授权已撤回")}>撤回号主绑定</button>
          </> : <>
            <p className={styles.minor}>由此会话中的账号发送验证码，核实身份。</p>
            <button type="button" className="win-btn" disabled={busy || challenging || !canVerify} onClick={() => void createChallenge()}>{challenging ? "正在生成…" : "生成号主验证码"}</button>
            {challenge && <div className={styles.warning}>
              <strong>{challenge.code}</strong>
              <p>请在 {socialTime(challenge.expires_at)} 前从此私聊发送验证码。</p>
              <button type="button" className="win-btn" onClick={() => void refresh()}>检查验证状态</button>
            </div>}
            {challengeError && <p role="alert" className={styles.error}>{challengeError}</p>}
          </>}
          <a href="#social/accounts">管理渠道权限</a>
        </section>
        <section>
          <h3>人物关系与记忆</h3>
          <p className={styles.minor}>{thread?.relationship || "暂无关系摘要"}</p>
          {!conversation.owner && conversation.person_id && <p className={styles.minor}>在来信下逐条授权，可让她在同一人物的已关联私聊中使用该条记忆。</p>}
          {conversation.person_id && <p className={styles.minor}>人物标识 · {conversation.person_id}</p>}
          {!conversation.owner && <>
            {others.length > 0 && <label>关联同一人的私聊账号
              <select aria-label="关联人物会话" value={link} onChange={(event) => setLink(event.target.value)} disabled={busy}>
                <option value="">选择已确认身份的会话</option>
                {others.map((item) => <option key={item.id} value={item.id}>{item.name || item.peer} · {item.peer}</option>)}
              </select>
            </label>}
            {others.length > 0 && <button type="button" className="win-btn" disabled={busy || !link} onClick={() => void mutate(() => apiPost("/api/v1/operations/social/conversations/{key}/link", { pathParams, body: { other_id: link } }), "人物关系已关联")}>确认关联人物</button>}
            {conversation.person_id && <button type="button" className="win-btn" disabled={busy} onClick={() => void mutate(() => apiDelete("/api/v1/operations/social/conversations/{key}/link", { pathParams }), "已解除人物关联")}>解除人物关联</button>}
          </>}
          <a href="#world-state">世界状态与记忆授权</a>
        </section>
      </>}
    </aside>
  );
}
