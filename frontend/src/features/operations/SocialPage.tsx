import { originLabel } from "./messageLabels";
import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { ApiError, apiGet, apiPost, isAbortError } from "@/shared/api/client";
import { errorMessage } from "@/shared/lib/errors";
import { useUnsavedGuard } from "@/shared/hooks/useUnsavedGuard";
import { useAppSession } from "@/shared/hooks/useAppSession";
import type { ParsedRoute } from "@/shell/navigation";
import { InteractionHistory } from "./InteractionHistory";
import { SocialAccountSettings } from "./SocialAccountSettings";
import { EMPTY_EDIT, SocialConversationInspector, SocialThreadPanel, type SocialEdit } from "./SocialThreadPanel";
import { accountLabel, accessFor, scopeLabel, type SocialMutation, type SocialOverview, type SocialThread, type TimelineQuery } from "./socialModel";
import styles from "./SocialPage.module.css";

export function SocialPage({ route }: { route: ParsedRoute }) {
  const { status } = useAppSession();
  const history = route.routeKind === "history";
  const settings = route.routeKind === "accounts";
  const [overview, setOverview] = useState<SocialOverview | null>(null);
  const [channel, setChannel] = useState("");
  const [selectedId, select] = useState("");
  const [thread, setThread] = useState<SocialThread | null>(null);
  const [query, setQuery] = useState("");
  const [scope, setScope] = useState("all");
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [edits, setEdits] = useState<Record<string, SocialEdit>>({});
  const [openForm, setOpenForm] = useState(false);
  const [openPeer, setOpenPeer] = useState("");
  const [openScope, setOpenScope] = useState<"direct" | "group">("direct");
  const overviewSeq = useRef(0);
  const threadSeq = useRef(0);
  const timeline = useRef<{ query: TimelineQuery; revision?: string }>({ query: {} });
  const acting = useRef(false);
  const selectedRef = useRef("");
  const channelRef = useRef("");
  const contextRef = useRef("");
  const activeCharacter = useRef("");

  const accounts = overview?.channels || [];
  const account = accounts.find((item) => item.profile.id === channel) || accounts[0];
  const activeId = account?.profile.id || "";
  const access = accessFor(overview, activeId);
  const conversations = useMemo(() => (overview?.conversations || [])
    .filter((item) => item.channel === activeId && (scope === "all" || item.scope === scope) && [item.name, item.peer, item.last_text].join(" ").toLowerCase().includes(query.trim().toLowerCase()))
    .sort((left, right) => right.updated_at - left.updated_at), [overview, activeId, scope, query]);
  const selected = conversations.find((item) => item.id === selectedId) || conversations[0];
  selectedRef.current = selected?.id || "";
  channelRef.current = activeId;
  const currentContext = [activeId, account?.account_id, status?.character?.id || overview?.character].join("/");
  contextRef.current = currentContext;
  const editKey = currentContext + "/" + (selected?.id || "");
  const edit = edits[editKey] || EMPTY_EDIT;
  const canOpen = account?.state === "connected" && account.enabled && [openScope, `proactive_${openScope}`].every((capability) => access.capabilities.includes(capability) && account.capabilities.includes(capability));

  useUnsavedGuard("social-composer", Object.values(edits).some((value) => Boolean(value.text.trim() || value.meme)));

  const invalidateRequests = useCallback(() => {
    overviewSeq.current++;
    threadSeq.current++;
  }, []);

  const acceptOverview = useCallback((next: SocialOverview) => {
    if (activeCharacter.current && activeCharacter.current !== next.character) {
      setThread(null);
      select("");
    }
    activeCharacter.current = next.character;
    setOverview(next);
  }, []);

  const refreshThread = useCallback(async (page?: TimelineQuery) => {
    const id = selectedRef.current;
    if (!id) return;
    const query = page ?? timeline.current.query;
    const seq = ++threadSeq.current;
    const context = contextRef.current;
    try {
      const next = await apiGet("/api/v1/operations/social/conversations/{key}", { pathParams: { key: id }, query });
      if (seq === threadSeq.current && selectedRef.current === id && contextRef.current === context) {
        timeline.current = { query, revision: next.conversation.timeline_revision };
        if (page) setError("");
        setThread(next);
      }
    } catch (err) {
      if (seq !== threadSeq.current || selectedRef.current !== id || contextRef.current !== context || isAbortError(err)) return;
      if (err instanceof ApiError && err.status === 409) {
        // A revoked source or a stale topic cursor cannot keep a previous projection active.
        timeline.current = { query: {} };
        setThread(null);
      }
      setError(errorMessage(err));
    }
  }, []);

  const refresh = useCallback(async (background = false) => {
    if (acting.current) return;
    const seq = ++overviewSeq.current;
    if (!background) { setLoading(true); setError(""); }
    try {
      const next = await apiGet("/api/v1/operations/social");
      if (seq !== overviewSeq.current || acting.current) return;
      acceptOverview(next);
      if (!background) { setError(""); setNotice(""); }
      const revision = next.conversations.find((item) => item.id === selectedRef.current)?.timeline_revision;
      if (!history && !settings && (!background || !revision || revision !== timeline.current.revision)) await refreshThread();
    } catch (err) {
      if (seq === overviewSeq.current && !isAbortError(err)) setError(errorMessage(err));
    } finally {
      if (seq === overviewSeq.current) setLoading(false);
    }
  }, [acceptOverview, refreshThread, history, settings]);

  useEffect(() => {
    void refresh();
    const timer = setInterval(() => { if (!document.hidden) void refresh(true); }, 6000);
    const onControlSync = () => { void refresh(true); };
    window.addEventListener("tuber:control-sync", onControlSync);
    return () => {
      clearInterval(timer);
      window.removeEventListener("tuber:control-sync", onControlSync);
      invalidateRequests();
    };
  }, [refresh, invalidateRequests]);

  useEffect(() => {
    setThread(null);
    timeline.current = { query: {} };
    if (selected?.id && !history && !settings) void refreshThread();
  }, [selected?.id, currentContext, refreshThread, history, settings]);

  const mutate: SocialMutation = async (action, success = "操作已记录") => {
    if (acting.current) return false;
    acting.current = true;
    invalidateRequests();
    setBusy(true);
    setLoading(false);
    setError("");
    setNotice("");
    try {
      const next = await action();
      acceptOverview(next);
      setNotice(success);
      await refreshThread();
      return true;
    } catch (err) {
      setError(errorMessage(err));
      try { acceptOverview(await apiGet("/api/v1/operations/social")); } catch { /* Keep the original operation error. */ }
      await refreshThread();
      return false;
    } finally {
      acting.current = false;
      setBusy(false);
    }
  };

  async function openConversation(event: FormEvent) {
    event.preventDefault();
    const peer = openPeer.trim();
    if (!peer || !canOpen) return;
    const id = activeId;
    if (await mutate(async () => {
      const next = await apiPost("/api/v1/operations/social/channels/{channel}/open", { pathParams: { channel: id }, body: { peer, scope: openScope } });
      const conversation = next.conversations.find((item) => item.channel === id && item.peer === peer && item.scope === openScope);
      if (conversation && channelRef.current === id) {
        setQuery("");
        setScope("all");
        select(conversation.id);
      }
      return next;
    }, "会话已打开")) {
      setOpenPeer("");
      setOpenForm(false);
    }
  }

  return (
    <section className={`${styles.workspace} win-page-view`} aria-label="社交会话">
      <header className={styles.toolbar}>
        <div>
          <h1>社交会话</h1>
          {overview && <p className={styles.minor}>当前角色 · {overview.character}</p>}
        </div>
        <nav aria-label="社交会话工作区" className={styles.tabs}>
          <a href="#social" aria-current={!settings && !history ? "page" : undefined}>消息</a>
          <a href="#social/history" aria-current={history ? "page" : undefined}>互动判断</a>
          <a href="#social/accounts" aria-current={settings ? "page" : undefined}>连接与权限</a>
          <button type="button" className="win-btn" disabled={loading || busy} onClick={() => void refresh()}>刷新</button>
        </nav>
      </header>
      {error && <p className={styles.error} role="alert">{error}</p>}
      {notice && <p className={styles.minor} role="status">{notice}</p>}
      {loading && !overview && <p role="status">正在读取渠道…</p>}
      {overview && !accounts.length && <p className={styles.empty}>尚未安装可用的社交渠道插件。</p>}
      {history && overview && <InteractionHistory key={currentContext} overview={overview} />}
      {!history && account && overview && <>
        <div className={styles.accountBar} aria-label="社交渠道">
          {accounts.map((item) => <button key={item.profile.id} type="button" className={styles.accountButton} aria-pressed={item.profile.id === activeId} disabled={busy} onClick={() => {
            setChannel(item.profile.id);
            select("");
            setQuery("");
            setScope("all");
            setOpenForm(false);
            setOpenPeer("");
            setNotice("");
          }}>
            <span className={styles.dot} data-state={item.enabled ? item.state : undefined} aria-hidden="true" />
            <strong>{item.profile.name}</strong>
            <span className={styles.minor}>{!item.enabled ? "插件停用" : item.name || accountLabel(item.state)}</span>
          </button>)}
        </div>
        {settings ? <SocialAccountSettings key={activeId} account={account} overview={overview} busy={busy} mutate={mutate} /> : <>
          {access.mode !== "manual" && status?.automation && (!status.automation.enabled || status.automation.emergency) && <p className={styles.warning}>自主运营已停止，当前渠道的自动互动暂不执行。</p>}
          {account.state !== "connected" && <div className={styles.line}>
            <p className={styles.minor}>{accountLabel(account.state)}{account.reason ? ` · ${account.reason}` : ""}</p>
            <a href="#social/accounts" className="win-link-btn">管理连接</a>
          </div>}
          <div className={styles.grid}>
            <aside className={styles.conversationList} aria-label="会话列表">
              <header className={styles.listHeader}>
                <div className={styles.summary}>
                  <strong>会话</strong>
                  <button className="win-link-btn" type="button" disabled={busy || account.state !== "connected"} onClick={() => void mutate(() => apiPost("/api/v1/operations/social/channels/{channel}/sync", { pathParams: { channel: activeId }, body: {} }), "已同步会话")}>同步</button>
                </div>
                <input type="search" aria-label="搜索会话" placeholder="搜索会话或消息" value={query} onChange={(event) => setQuery(event.target.value)} />
                <div className={styles.line}>
                  <select aria-label="会话类型" value={scope} onChange={(event) => setScope(event.target.value)}>
                    <option value="all">全部会话</option><option value="direct">私聊</option><option value="group">群聊</option>
                  </select>
                  <button className="win-btn" type="button" disabled={busy || !account.enabled || account.state !== "connected" || !["direct", "group"].some((kind) => access.capabilities.includes(`proactive_${kind}`))} onClick={() => setOpenForm(!openForm)}>{openForm ? "取消新会话" : "新的会话"}</button>
                </div>
                {openForm && <form className={styles.form} onSubmit={(event) => void openConversation(event)}>
                  <label>会话类型<select value={openScope} onChange={(event) => setOpenScope(event.target.value as "direct" | "group")}><option value="direct">私聊</option><option value="group">群聊</option></select></label>
                  <label>平台会话标识<input required value={openPeer} onChange={(event) => setOpenPeer(event.target.value)} /></label>
                  <button type="submit" className="win-btn primary" disabled={busy || !canOpen || !openPeer.trim()}>打开会话</button>
                </form>}
              </header>
              <div className={styles.scrollList}>
                {!conversations.length && <p className={styles.empty}>{query ? "未找到匹配会话" : "暂无会话"}</p>}
                {conversations.map((item) => <button type="button" key={item.id} aria-pressed={selected?.id === item.id} disabled={busy} className={styles.conversation} onClick={() => { select(item.id); setNotice(""); }}>
                  <span className={styles.avatar} aria-hidden="true">{item.scope === "group" ? "群" : (item.name || item.peer || "私").slice(0, 1)}</span>
                  <div className={styles.truncate}>
                    <div className={styles.summary}><strong className={styles.truncate}>{item.name || item.peer}</strong><span className={styles.minor}>{item.muted ? "静音" : item.owner ? "号主" : scopeLabel(item.scope)}</span></div>
                    <div className={`${styles.minor} ${styles.truncate}`}>{item.last_text || (item.last_source_kind ? originLabel(item.last_source_kind) : "暂无消息")}</div>
                  </div>
                </button>)}
              </div>
            </aside>
            {selected ? <>
              <SocialThreadPanel key={"thread/" + editKey} thread={thread} conversation={selected} account={account} overview={overview} busy={busy} edit={edit} changeEdit={(next) => setEdits((previous) => ({ ...previous, [editKey]: next }))} mutate={mutate} refresh={refreshThread} />
              <SocialConversationInspector key={"inspector/" + editKey} thread={thread} conversation={selected} account={account} overview={overview} busy={busy} mutate={mutate} refresh={async () => { await mutate(() => apiPost("/api/v1/operations/social/channels/{channel}/sync", { pathParams: { channel: activeId }, body: {} }), "已同步验证状态"); }} />
            </> : <div className={styles.empty}>从左侧选择一个会话，查看消息与互动记录。</div>}
          </div>
        </>}
      </>}
    </section>
  );
}
