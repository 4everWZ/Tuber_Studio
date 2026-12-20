import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  OperationContinuationCard,
  useUnsavedGuard,
} from "@/shared";
import { apiGet, apiPost, apiPut, isAbortError } from "@/shared/api/client";
import { useAppSession } from "@/shared/hooks/useAppSession";
import { emitNotice, errorMessage, webCharacterName } from "@/shared/lib/errors";
import type { ParsedRoute } from "@/shell/navigation";
import { contactLabel, originLabel } from "./messageLabels";
import { FaultLetters } from "./FaultLetters";
import { MessageDraftEditor, messageDraftState } from "./MessageDraftEditor";
import { DraftDispositionNotice } from "./DraftDispositionNotice";
export { messageDraftState, TriggerProvenanceDetails, parseTriggerSource } from "./MessageDraftEditor";
import { MessagePolicyForm } from "./PolicyForms";
import { formatRelationshipSummary } from "./relationshipSummary";
import { createReplyHandoff } from "./replyHandoff";
import styles from "./operations.module.css";
import type {
  MessageConversationResponse,
  MessageDraft,
  MessagePolicyState,
  MessagesListResponse,
} from "./types";
import { UserMemoryModal, type UserMemoryTarget } from "./UserMemoryModal";

export function messagePolicyStatus(policy: MessagePolicyState | null | undefined): string {
  if (!policy) return "";
  const base = policy.base || policy;
  const saved = `已配置${base.auto_poll ? "自动读取" : "手动读取"} · ${base.auto_send ? "自动回复" : "审核后发送"}`;
  if (policy.emergency) return `紧急停止；${saved}`;
  if (policy.automation_override === false) return `自主运营已停止；${saved}`;
  return `${policy.auto_poll ? "自动读取" : "手动读取"} · ${policy.auto_send ? "自动回复" : "审核后发送"}`;
}

export function MessagesPage({ route }: { route: ParsedRoute }) {
  const { status: sysStatus } = useAppSession();
  const routeInboxId = route.routeKind === "inbox" && route.routeId ? route.routeId : null;
  const routeDraftId = route.routeKind === "drafts" && route.routeId ? Number(route.routeId) : null;

  const [value, setValue] = useState<MessagesListResponse | null>(null);
  const [selectedUser, setSelectedUser] = useState<string>("");
  const [selectedDraftId, setSelectedDraftId] = useState<number | null>(null);
  const [draftView, setDraftView] = useState<"pending" | "history">("pending");
  const [inboxId, setInboxId] = useState<string | null>(routeInboxId);
  const [conversation, setConversation] = useState<MessageConversationResponse | null>(null);
  const [conversationStateText, setConversationStateText] = useState("");
  const [errorText, setErrorText] = useState("");
  const [loadingList, setLoadingList] = useState(true);
  const [syncNote, setSyncNote] = useState("");
  const [busy, setBusy] = useState(false);

  // Scoped edits map keyed by `${accountId}/${draftId}`
  const [edits, setEdits] = useState<Map<string, string>>(() => new Map());
  const [unsavedByAccount, setUnsavedByAccount] = useState<
    Map<string, { selected: number; user: string; text: string }>
  >(() => new Map());
  const [policyDirty, setPolicyDirty] = useState(false);

  // Reply handoff checks
  const [replyChecks, setReplyChecks] = useState<Map<number, number | undefined>>(() => new Map());

  // Private continuations
  const [privateSelectedId, setPrivateSelectedId] = useState<string | null>(null);

  const [userMemoryTarget, setUserMemoryTarget] = useState<UserMemoryTarget | null>(null);

  const refreshSeqRef = useRef(0);
  const conversationSeqRef = useRef(0);
  const listAbortRef = useRef<AbortController | null>(null);
  const convAbortRef = useRef<AbortController | null>(null);
  const refreshedAtRef = useRef(0);
  const backgroundPendingRef = useRef(false);
  const prevScopeRef = useRef<{ account: string; character: string } | null>(null);
  const delegateRef = useRef(createReplyHandoff());
  const focusedInboxRef = useRef<string | null>(null);
  const focusedDraftRef = useRef<string | null>(null);
  const targetMessageRefs = useRef<Record<number, HTMLElement | null>>({});

  const selectedDraft = useMemo(
    () => value?.drafts.find((row) => row.id === selectedDraftId) ?? null,
    [value, selectedDraftId]
  );

  const editKey = useCallback(
    (id: number | null = selectedDraftId, accountId: string = value?.account_id || "") =>
      id != null ? `${accountId}/${id}` : "",
    [selectedDraftId, value?.account_id]
  );

  const currentEditKey = editKey();
  const isSelectedDirty = Boolean(currentEditKey && edits.has(currentEditKey));
  const editorText = isSelectedDirty
    ? edits.get(currentEditKey) || ""
    : selectedDraft?.text || "";

  useUnsavedGuard(
    "messages-workbench",
    () => edits.size > 0 || policyDirty || unsavedByAccount.size > 0
  );

  const loadConversation = useCallback(
    async (
      currentValue: MessagesListResponse | null,
      targetUser: string,
      targetInboxId: string | null
    ) => {
      convAbortRef.current?.abort();
      const seq = ++conversationSeqRef.current;
      if (!currentValue || (!targetUser && !targetInboxId)) {
        setConversation(null);
        setConversationStateText("");
        return;
      }

      const controller = new AbortController();
      convAbortRef.current = controller;
      const acct = currentValue.account_id;
      const charId = currentValue.character_id;
      const [platform, userId] = targetUser ? targetUser.split("|") : ["", ""];

      try {
        const res = targetInboxId
          ? await apiGet<
              "/api/v1/operations/messages/inbox/{identity}/conversation",
              MessageConversationResponse
            >("/api/v1/operations/messages/inbox/{identity}/conversation", {
              pathParams: { identity: Number(targetInboxId) },
              signal: controller.signal,
            })
          : await apiGet<
              "/api/v1/operations/messages/conversation",
              MessageConversationResponse
            >("/api/v1/operations/messages/conversation", {
              query: { platform, user_id: userId },
              signal: controller.signal,
            });

        if (seq !== conversationSeqRef.current || controller.signal.aborted) return;
        if (
          ("account_id" in res && res.account_id !== acct) ||
          ("character_id" in res && res.character_id !== charId)
        ) {
          throw new Error("账号或角色已变化，请刷新私信工作台。");
        }

        if (targetInboxId) {
          const targetMsg = res.messages.find((m) => String(m.id) === targetInboxId);
          if (!targetMsg) throw new Error("当前账号和角色下找不到这条来信");
          const resolvedUser = `${targetMsg.platform}|${targetMsg.platform_user_id}`;
          setSelectedUser(resolvedUser);
          setValue((prev) => {
            if (!prev) return prev;
            if (
              prev.users.some(
                (u) => `${u.platform}|${u.platform_user_id}` === resolvedUser
              )
            ) {
              return prev;
            }
            return {
              ...prev,
              users: [
                ...prev.users,
                {
                  platform: targetMsg.platform || "bilibili",
                  platform_user_id: targetMsg.platform_user_id || "",
                  display_name: targetMsg.display_name,
                },
              ],
            };
          });
        }

        setConversation(res);
        setConversationStateText(res.messages.length ? "" : "此会话暂无来信。");

        if (targetInboxId && focusedInboxRef.current !== targetInboxId) {
          focusedInboxRef.current = targetInboxId;
          setTimeout(() => {
            const el = targetMessageRefs.current[Number(targetInboxId)];
            if (el) {
              el.focus({ preventScroll: true });
              el.scrollIntoView?.({ block: "nearest" });
            }
          }, 0);
        }
      } catch (err) {
        if (seq !== conversationSeqRef.current || controller.signal.aborted || isAbortError(err)) {
          return;
        }
        if (targetInboxId) {
          setSelectedUser("");
          setSelectedDraftId(null);
          setConversation(null);
          setConversationStateText("来信无法定位，可选择当前账号和角色的其他会话。");
        } else {
          setConversationStateText("会话读取失败，可点击刷新重试。");
        }
        setErrorText(errorMessage(err));
      } finally {
        if (convAbortRef.current === controller) {
          convAbortRef.current = null;
        }
      }
    },
    []
  );

  const refreshMessages = useCallback(
    async ({ background = false }: { background?: boolean } = {}) => {
      if (
        background &&
        (listAbortRef.current !== null ||
          backgroundPendingRef.current ||
          busy ||
          Date.now() - refreshedAtRef.current < 10000)
      ) {
        return;
      }
      if (background) backgroundPendingRef.current = true;
      else setLoadingList(true);
      listAbortRef.current?.abort();
      const controller = new AbortController();
      listAbortRef.current = controller;
      refreshedAtRef.current = Date.now();
      const seq = ++refreshSeqRef.current;

      try {
        const nextVal = await apiGet<"/api/v1/operations/messages", MessagesListResponse>(
          "/api/v1/operations/messages",
          { signal: controller.signal }
        );
        let routeNotice = "";
        if (routeDraftId && !nextVal.drafts.some((row) => row.id === routeDraftId)) {
          try {
            const draft = await apiGet<"/api/v1/operations/messages/drafts/{identity}", MessageDraft>(
              "/api/v1/operations/messages/drafts/{identity}",
              { pathParams: { identity: routeDraftId }, signal: controller.signal }
            );
            if (draft.account_id === nextVal.account_id && draft.character_id === nextVal.character_id) {
              nextVal.drafts = [draft, ...nextVal.drafts];
            }
          } catch (error) {
            if (isAbortError(error)) return;
            routeNotice = `当前账号与角色下无法定位这条草稿。${errorMessage(error)}`;
          }
        }
        if (seq !== refreshSeqRef.current || controller.signal.aborted) return;

        let activeUser = selectedUser;
        let activeDraftId = selectedDraftId;
        let scopeNotice = "";

        const prevScope = prevScopeRef.current;
        if (
          prevScope &&
          (prevScope.account !== nextVal.account_id ||
            prevScope.character !== nextVal.character_id)
        ) {
          setPrivateSelectedId(null);

          const oldScopeKey = JSON.stringify([prevScope.account, prevScope.character]);
          const newScopeKey = JSON.stringify([nextVal.account_id, nextVal.character_id]);
          const prevDraftKey = activeDraftId != null ? `${prevScope.account}/${activeDraftId}` : "";
          if (prevDraftKey && edits.has(prevDraftKey) && activeDraftId != null) {
            setUnsavedByAccount((prev) =>
              new Map(prev).set(oldScopeKey, {
                selected: activeDraftId!,
                user: activeUser,
                text: edits.get(prevDraftKey) || "",
              })
            );
          }
          conversationSeqRef.current += 1;
          activeUser = "";
          activeDraftId = null;
          setConversation(null);

          const saved = unsavedByAccount.get(newScopeKey);
          if (
            !inboxId &&
            saved &&
            nextVal.drafts.some((row) => row.id === saved.selected)
          ) {
            activeDraftId = saved.selected;
            activeUser = saved.user;
            setEdits((prev) =>
              new Map(prev).set(`${nextVal.account_id}/${saved.selected}`, saved.text)
            );
            setUnsavedByAccount((prev) => {
              const next = new Map(prev);
              next.delete(newScopeKey);
              return next;
            });
          }
          setSelectedUser(activeUser);
          setSelectedDraftId(activeDraftId);
          scopeNotice = "账号或角色已变化，已隐藏旧会话。未保存编辑仍留在原账号和角色。";
        }

        prevScopeRef.current = {
          account: nextVal.account_id,
          character: nextVal.character_id,
        };

        const foundDraft = nextVal.drafts.find((row) => row.id === activeDraftId);
        const activeKey =
          activeDraftId != null ? `${nextVal.account_id}/${activeDraftId}` : "";
        const isActiveDirty = Boolean(activeKey && edits.has(activeKey));
        if (
          activeDraftId != null &&
          !isActiveDirty &&
          (!foundDraft ||
            (draftView !== "history" && messageDraftState(foundDraft).history))
        ) {
          setSelectedDraftId(null);

        }

        setLoadingList(false);
        setValue(nextVal);
        setErrorText(scopeNotice || routeNotice);
        await loadConversation(nextVal, activeUser, inboxId);
      } catch (err) {
        if (seq === refreshSeqRef.current && !controller.signal.aborted && !isAbortError(err)) {
          setLoadingList(false);
          setErrorText(errorMessage(err));
        }
      } finally {
        if (listAbortRef.current === controller) {
          listAbortRef.current = null;
          refreshedAtRef.current = Date.now();
        }
        if (background) backgroundPendingRef.current = false;
      }
    },
    [busy, selectedUser, selectedDraftId, edits, unsavedByAccount, inboxId, draftView, routeDraftId, loadConversation]
  );

  useEffect(() => {
    setInboxId(routeInboxId);
    if (routeInboxId) {
      focusedInboxRef.current = null;
      conversationSeqRef.current += 1;
      setConversation(null);
      setConversationStateText("正在定位来信…");
    }
    void refreshMessages();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [routeInboxId, routeDraftId]);

  const refreshMessagesRef = useRef(refreshMessages);
  refreshMessagesRef.current = refreshMessages;

  useEffect(() => {
    if (!routeDraftId || !value) return;
    const key = `${value.account_id}/${value.character_id}/${routeDraftId}`;
    if (focusedDraftRef.current === key) return;
    const draft = value.drafts.find((row) => row.id === routeDraftId);
    if (!draft) return;
    focusedDraftRef.current = key;
    const user = `${draft.platform}|${draft.platform_user_id}`;
    setInboxId(null);
    setSelectedUser(user);
    setSelectedDraftId(draft.id);
    setDraftView(messageDraftState(draft).history ? "history" : "pending");
    void loadConversation(value, user, null);
  }, [routeDraftId, value, loadConversation]);

  useEffect(() => {
    const timer = setInterval(() => {
      if (typeof document !== "undefined" && document.hidden) return;
      void refreshMessagesRef.current({ background: true });
    }, 5000);
    return () => {
      clearInterval(timer);
      listAbortRef.current?.abort();
      convAbortRef.current?.abort();
    };
  }, []);

  const scopedDrafts = useMemo(() => {
    if (!value) return [];
    return value.drafts.filter(
      (row) => !selectedUser || `${row.platform}|${row.platform_user_id}` === selectedUser
    );
  }, [value, selectedUser]);

  const pendingDraftCount = useMemo(
    () => scopedDrafts.filter((row) => !messageDraftState(row).history).length,
    [scopedDrafts]
  );
  const historyDraftCount = useMemo(
    () => scopedDrafts.filter((row) => messageDraftState(row).history).length,
    [scopedDrafts]
  );

  const drafts = useMemo(
    () => scopedDrafts.filter((row) => messageDraftState(row).history === (draftView === "history")),
    [scopedDrafts, draftView]
  );

  // Prune reply checks when scope or draft timestamps change
  const replyScopeKey = JSON.stringify([
    value?.account_id,
    value?.character_id,
    selectedUser,
    draftView,
  ]);
  const prevReplyScopeRef = useRef(replyScopeKey);
  useEffect(() => {
    if (prevReplyScopeRef.current !== replyScopeKey) {
      prevReplyScopeRef.current = replyScopeKey;
      setReplyChecks(new Map());
      return;
    }
    setReplyChecks((prev) => {
      let changed = false;
      const next = new Map(prev);
      for (const [id, stamp] of next) {
        if (!drafts.some((r) => r.id === id && r.updated_at === stamp)) {
          next.delete(id);
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, [replyScopeKey, drafts]);

  function applyDraftResult(result: { status?: string } | null | undefined, id: number) {
    if (!result?.status) return;
    const key = editKey(id);
    if (key) {
      setEdits((prev) => {
        const next = new Map(prev);
        next.delete(key);
        return next;
      });
    }
    if (selectedDraftId === id && messageDraftState(result as MessageDraft).history) {
      setSelectedDraftId(null);

    }
  }

  async function runAction(work: () => Promise<void>) {
    if (busy) return;
    setBusy(true);
    setErrorText("");
    try {
      await work();
    } catch (err) {
      setErrorText(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  const policy = value?.policy;
  const privateContinuations = value?.private_continuations || [];
  const activePrivateContinuation =
    privateContinuations.find((c) => c.id === privateSelectedId) ||
    privateContinuations[0] ||
    null;

  const relationship = conversation?.relationship;
  const relationshipSummary = formatRelationshipSummary(relationship);
  const inboxUserCount = value?.users.length ?? 0;
  const selectedContact = value?.users.find(u => `${u.platform}|${u.platform_user_id}` === selectedUser);
  const contactAvailable = selectedContact?.reply_eligible !== false;
  const totalPendingDrafts = value
    ? value.drafts.filter((row) => !messageDraftState(row).history).length
    : 0;
  const statusLine = value
    ? `${value.account_id ? `当前账号 ${value.account_id}` : "当前账号尚未核验"} · ${policy?.enabled ? "私信已启用" : "私信已关闭"} · ${messagePolicyStatus(policy)} · 已载入会话 ${inboxUserCount} · 待处理回复草稿 ${totalPendingDrafts}${!policy?.credentials_configured ? " · 尚未配置账号凭证" : ""}${policyDirty ? " · 基础策略有未保存修改" : ""}${syncNote ? ` · ${syncNote}` : ""}`
    : loadingList
      ? "正在读取私信工作台…"
      : "私信工作台读取失败，可点击刷新重试。";
  const alertText = (errorText || policy?.last_error || "").trim();
  const inboxHelperText =
    conversationStateText ||
    (!selectedUser && !inboxId && value
      ? inboxUserCount > 0
        ? `共 ${inboxUserCount} 个来信会话，选择会话查看来源、回复和回执。`
        : "暂无来信会话。"
      : "");

  return (
    <section data-section="messages" className="win-page-view">
      <div id="messages-panel">
        <div className="page-heading win-heading">
          <div>
            <h1>私信工作台</h1>
          </div>
          <div className="actions">
            <button
              type="button"
              data-sync=""
              disabled={!policy?.enabled || busy}
              onClick={() =>
                void runAction(async () => {
                  setSyncNote("正在读取最新私信…");
                  const result = await apiPost<
                    "/api/v1/operations/messages/sync",
                    { imported?: number; errors?: unknown[] },
                    never
                  >("/api/v1/operations/messages/sync");
                  const msg = `读取完成，新增 ${result.imported ?? 0} 条私信${result.errors?.length ? "，部分会话读取失败" : ""}`;
                  setSyncNote(msg);
                  emitNotice(msg);
                  await refreshMessages();
                })
              }
            >
              读取最新私信
            </button>
            <button
              type="button"
              data-refresh=""
              disabled={busy}
              onClick={() => void refreshMessages()}
            >
              刷新
            </button>
            <a href="#message-policy-settings">私信设置 →</a>
          </div>
        </div>

        <p className="hint">
          用户私信、系统通知和服务消息分别标记。只有确认来自用户会话的来信可选作回复来源。
        </p>

        {value && <FaultLetters key={JSON.stringify([value.account_id, value.character_id])} />}

        {(policy?.automation_override || policy?.emergency) && (
          <p data-override="" className="feature-note">
            <span data-override-text="">
              {policy.emergency
                ? "紧急停止已生效，所有自动收发被阻止。这里编辑个人基础设置；解除紧停前不会恢复自动业务。"
                : "自主运营正在运行，按已保存的私信权限处理。设置保存后生效；统一停止请回到活动页。"}
            </span>{" "}
            <a href="#automation">自主浏览与互动 →</a>
          </p>
        )}

        <MessagePolicyForm
          policy={policy ?? null}
          onDirtyChange={setPolicyDirty}
          onSavePolicy={async (nextPolicy) => {
            await apiPut("/api/v1/operations/messages/policy", { body: nextPolicy });
            setPolicyDirty(false);
            await refreshMessages();
          }}
        />

        <p data-status="" role="status">
          {statusLine}
        </p>
        {alertText && (
          <p data-error="" className="error-text" role="alert">
            {alertText}
          </p>
        )}

        <div className={styles.messageLayout}>
          {/* Left: Incoming Conversations */}
          <section className="panel">
            <h2>来信会话</h2>
            {!!value?.inbound_counts?.length && <div className="hint" aria-label="按渠道与来源统计">
              {value.inbound_counts.map(row => <div key={row.platform + ":" + row.source_kind}>
                {row.platform} · {originLabel(row.source_kind)} {row.messages} 条 · {row.conversations} 个会话
                {row.historical > 0 && ` · 含 ${row.historical} 条历史导入`}
              </div>)}
            </div>}
            <p className="hint"><a href="#social">QQ 与微信会话</a> · <a href="#automation/messages-center">平台互动与通知</a></p>
            <label>
              会话
              <select
                data-users=""
                disabled={busy}
                value={selectedUser}
                onChange={(e) => {
                  const nextUser = e.target.value;
                  if (inboxId && typeof window !== "undefined" && typeof window.history !== "undefined") {
                    window.history.replaceState(null, "", "#messages");
                  }
                  setInboxId(null);
                  setSelectedUser(nextUser);
                  setSelectedDraftId(null);
                  setErrorText("");
                  setConversation(null);
                  setConversationStateText(nextUser ? "正在读取会话…" : "");
                  void loadConversation(value, nextUser, null);
                }}
              >
                <option value="">选择会话</option>
                {(value?.users || []).map((user) => {
                  const key = `${user.platform}|${user.platform_user_id}`;
                  return (
                    <option key={key} value={key}>
                      {user.display_name || "来信人"} · {user.platform_user_id} · {user.platform} · {user.source_kind === null ? "主动联系" : originLabel(user.source_kind)}
                    </option>
                  );
                })}
              </select>
            </label>

            <p data-relation="" className="hint">
              {contactAvailable && relationship
                ? relationshipSummary
                  ? `与当前OC的关系：${relationshipSummary}（评论／私信共享）`
                  : "个性化未启用"
                : ""}
            </p>

            {contactAvailable && selectedUser && value?.account_id && (
              <button
                type="button"
                data-user-profile=""
                onClick={() => {
                  const userObj = value.users.find(
                    (u) => `${u.platform}|${u.platform_user_id}` === selectedUser
                  );
                  const characterId =
                    value.character_id || sysStatus?.character?.id || "";
                  if (!userObj || !characterId) return;
                  setUserMemoryTarget({
                    platform: "bilibili",
                    userId: userObj.platform_user_id,
                    accountId: value.account_id,
                    characterId,
                    characterName: webCharacterName(sysStatus?.character),
                    name: userObj.display_name,
                    onChange: () => refreshMessages(),
                  });
                }}
              >
                查看档案
              </button>
            )}

            <p data-conversation-state="" className="hint" role="status">
              {inboxHelperText}
            </p>

            <div data-inbox="">
              {(conversation?.messages || []).map((msg) => {
                const isTarget = String(msg.id) === inboxId;
                const ts = new Date(msg.sent_at * 1000).toLocaleString("zh-CN");
                const known = conversation?.drafts.find(
                  (d) => d.source_kind === "message" &&
                    (msg.draft_id != null ? d.id === msg.draft_id : d.source_id === msg.id || d.reply_source_ids?.includes(msg.id))
                );
                return (
                  <article
                    key={msg.id}
                    ref={(el) => {
                      targetMessageRefs.current[msg.id] = el;
                    }}
                    className={styles.messageIncoming}
                    data-message-id={String(msg.id)}
                    data-platform-user-id={String(
                      msg.platform_user_id || selectedUser.split("|")[1] || ""
                    )}
                    tabIndex={isTarget ? -1 : undefined}
                    aria-current={isTarget ? "true" : undefined}
                  >
                    <small>{isTarget ? `来源来信 · ${ts}` : ts} · {originLabel(msg.source_kind)}{msg.historical && " · 历史导入"} · {
                      msg.settlement === "operator" ? "号主已接手"
                      : msg.settlement ? "已确认答复"
                      : known?.status === "closed" ? "主动收尾"
                      : known ? messageDraftState(known).label
                      : msg.draft_id ? "已关联历史稿件"
                      : msg.reply_eligible === false ? "仅供查看"
                      : msg.historical ? "不自动追发" : "尚未关联回复"
                    }</small>
                    <p>{msg.content}</p>
                    <button
                      type="button"
                      disabled={busy || (!known && !msg.draft_id && (!!msg.settlement || msg.reply_eligible === false))}
                      onClick={() =>
                        void runAction(async () => {
                          if (!known && msg.draft_id) {
                            window.location.hash = "#messages/drafts/" + msg.draft_id;
                            return;
                          }
                          const res = known
                            ? { draft_id: known.id }
                            : await apiPost<
                                "/api/v1/operations/messages/inbox/{identity}/reply",
                                { draft_id: number },
                                never
                              >("/api/v1/operations/messages/inbox/{identity}/reply", {
                                pathParams: { identity: msg.id },
                              });
                          setDraftView(
                            known && messageDraftState(known).history ? "history" : "pending"
                          );
                          await refreshMessages();
                          setSelectedDraftId(res.draft_id);
                        })
                      }
                    >
                      {known || msg.draft_id ? "查看已有回复" : msg.settlement ? "已处理" : msg.reply_eligible === false ? "不可回复" : "生成私信回复"}
                    </button>
                  </article>
                );
              })}
            </div>
          </section>

          {/* Right: Drafts & Provenance */}
          <section className="panel">
            <h2>私信草稿与回执</h2>
            <fieldset data-draft-views="" className={styles.queueStatusOptions}>
              <legend>私信记录</legend>
              {(
                [
                  ["pending", `待处理（${pendingDraftCount}）`],
                  ["history", `历史（${historyDraftCount}）`],
                ] as const
              ).map(([val, label]) => (
                <label key={val}>
                  <input
                    type="radio"
                    name="message-draft-view"
                    value={val}
                    checked={draftView === val}
                    disabled={busy}
                    onChange={() => {
                      setDraftView(val);
                      setSelectedDraftId(null);
                      setErrorText("");
                    }}
                  />
                  <span>{label}</span>
                </label>
              ))}
            </fieldset>

            <div data-drafts="" className={styles.messageDrafts} style={{ marginTop: 10 }}>
              {drafts.length === 0 ? (
                <p className="hint">
                  {draftView === "history"
                    ? "暂无历史回复记录。"
                    : "暂无待处理回复草稿。新来信需在左侧会话查看并生成回复，或按当前自动读取与发送设置处理。"}
                </p>
              ) : (
                drafts.map((row) => {
                  const label = `#${row.id} ${contactLabel(row)} · ${row.display_name || row.platform_user_id} · ${messageDraftState(row).label}`;
                  const canDelegate =
                    row.reply_eligible !== false && Boolean(row.reply_source_ids?.length) &&
                    ["pending_review", "approved", "copied"].includes(row.status);
                  const buttonEl = (
                    <button
                      key={row.id}
                      type="button"
                      disabled={busy}
                      aria-pressed={row.id === selectedDraftId}
                      onClick={() => {
                        setSelectedDraftId(row.id);

                        setErrorText("");
                      }}
                    >
                      {label}
                    </button>
                  );
                  if (!canDelegate) return buttonEl;
                  return (
                    <div key={row.id} className={styles.queueCheckRow}>
                      <label>
                        <input
                          type="checkbox"
                          disabled={busy}
                          aria-label={`选择私信草稿 ${label}`}
                          checked={replyChecks.has(row.id)}
                          onChange={(e) => {
                            setReplyChecks((prev) => {
                              const next = new Map(prev);
                              if (e.target.checked) next.set(row.id, row.updated_at);
                              else next.delete(row.id);
                              return next;
                            });
                          }}
                        />
                      </label>
                      {buttonEl}
                    </div>
                  );
                })
              )}
            </div>

            {replyChecks.size > 0 && (
              <button
                type="button"
                disabled={busy || replyChecks.size > 100}
                style={{ marginBottom: 10 }}
                onClick={() =>
                  void runAction(async () => {
                    const items = [...replyChecks.keys()].map((id) => {
                      const row = value?.drafts.find((d) => d.id === id);
                      const rowKey = editKey(id);
                      if (
                        !row ||
                        (rowKey && edits.has(rowKey)) ||
                        replyChecks.get(id) !== row.updated_at
                      ) {
                        throw new Error("草稿已变化，请保存后重新选择。");
                      }
                      return {
                        channel: "messages" as const,
                        draft_id: id,
                        source_ids: row.reply_source_ids || [],
                      };
                    });
                    await delegateRef.current(items);
                    setReplyChecks(new Map());
                    emitNotice(`已交办 ${items.length} 份私信草稿，可在对话的活动中逐条审批。`);
                  })
                }
              >
                交办逐条送审（{replyChecks.size}）
              </button>
            )}

            {selectedDraft?.status === "cancelled" && selectedDraft.error?.includes("沿用") &&
              <DraftDispositionNotice channel="messages" id={selectedDraft.id} updatedAt={selectedDraft.updated_at} />}
            <MessageDraftEditor
              key={JSON.stringify([value?.account_id, value?.character_id, selectedDraftId])}
              value={value}
              selectedDraft={selectedDraft}
              draftView={draftView}
              busy={busy}
              currentEditKey={currentEditKey}
              isSelectedDirty={isSelectedDirty}
              editorText={editorText}
              setEdits={setEdits}
              runAction={runAction}
              applyDraftResult={applyDraftResult}
              refreshMessages={refreshMessages}
            />
          </section>
        </div>

        {/* Private Generation Continuations */}
        {privateContinuations.length > 0 && (
          <section className="panel" data-private-generations="" style={{ marginTop: 16 }}>
            <h2>私域生成进度</h2>
            <p className="hint">这里保留移交私聊及渠道尚待确认的生成原稿。</p>
            <div data-private-generation-list="" className={styles.messageDrafts}>
              {privateContinuations.map((row) => (
                <button
                  key={row.id}
                  type="button"
                  aria-pressed={row.id === activePrivateContinuation?.id}
                  onClick={() => setPrivateSelectedId(row.id)}
                >
                  {row.source_title || "私域生成记录"} #{String(row.id).slice(0, 8)} ·{" "}
                  {row.state}
                </button>
              ))}
            </div>
            <OperationContinuationCard
              value={activePrivateContinuation}
              channel="messages"
              localId={null}
              privateContext
              onRefresh={() => refreshMessages()}
            />
          </section>
        )}
      </div>

      <UserMemoryModal
        target={userMemoryTarget}
        onClose={() => setUserMemoryTarget(null)}
      />
    </section>
  );
}
