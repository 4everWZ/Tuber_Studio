import { CampaignsPanel } from "./CampaignsPanel";
import { originLabel } from "./messageLabels";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Paginator, StatusPill } from "@/shared";
import { isAbortError } from "@/shared/api/client";
import { useDisplayTimezone } from "@/shared/lib/displayTimezone";
import { emitNotice, errorMessage, safeMessage } from "@/shared/lib/errors";
import { formatRelativeTime, formatTimestamp } from "@/shared/lib/formatters";
import {
  ACTOR_TIER_FILTER_OPTIONS,
  ACTOR_TIER_META,
  MESSAGE_KIND_LABELS,
  MESSAGE_KIND_OPTIONS,
  approveFollowDraft,
  fetchAccountStats,
  fetchFollowDrafts,
  fetchMessagesCenter,
  formatMetricCount,
  formatSignedDelta,
  normalizeAccountStats,
  rejectFollowDraft,
  resolveFollowDraftSourceHref,
  resolveMessagesCenterItemSourceHref,
} from "./messagesCenterApi";
import styles from "./operations.module.css";
import type {
  AccountStatsResponse,
  ActorTier,
  FollowDraftItem,
  MessagesCenterItem,
  MessagesCenterKind,
  MessagesCenterResponse,
  MessagesCenterUnreadSummary,
} from "./types";

const PAGE_SIZE = 20;

const ROUTE_MODE_LABELS: Record<string, string> = {
  archive_only: "仅归档",
  pulse_only: "脉冲提醒",
  interact: "触发互动",
};

function formatUnreadBadges(unread: MessagesCenterUnreadSummary | null | undefined): string[] {
  if (!unread) return [];
  const entries: Array<[string, number | undefined]> = [
    ["回复", unread.reply],
    ["@我", unread.at],
    ["点赞", unread.like],
    ["系统", unread.sys_msg],
    ["动态", unread.up],
  ];
  return entries
    .filter(([, count]) => typeof count === "number" && Number.isFinite(count) && count > 0)
    .map(([label, count]) => `${label} ${count}`);
}

function summarizeItemActor(item: MessagesCenterItem): string {
  const payloadUsers = Array.isArray(item.payload?.users)
    ? (item.payload.users as Array<{ uid?: string | number | null; name?: string | null }>)
    : undefined;
  const users = Array.isArray(item.users) && item.users.length > 0 ? item.users : payloadUsers;
  if (Array.isArray(users) && users.length > 0) {
    const names = users
      .map((u) => (u.name ? String(u.name).trim() : u.uid ? `UID ${u.uid}` : ""))
      .filter(Boolean);
    const rawCount = item.counts ?? (typeof item.payload?.counts === "number" ? item.payload.counts : undefined);
    const total = typeof rawCount === "number" && rawCount > names.length ? rawCount : names.length;
    if (names.length > 0) {
      return total > names.length
        ? `${names.slice(0, 2).join("、")} 等 ${total} 人`
        : names.join("、");
    }
    if (total > 0) return `${total} 位用户`;
  }
  const direct = item.actor_name || item.sender_name || item.author_name;
  if (direct) return String(direct);
  const uid = item.actor_uid ?? item.sender_uid ?? item.uid;
  if (uid != null && String(uid).trim() !== "") return `UID ${uid}`;
  return "";
}

function resolveItemBody(item: MessagesCenterItem): string {
  return (
    item.source_text ||
    item.text ||
    item.summary ||
    item.content ||
    (item.payload && typeof item.payload.source_text === "string" ? item.payload.source_text : "") ||
    ""
  );
}

export interface MessagesCenterPanelProps {
  refreshTick?: number;
}

export function MessagesCenterPanel({ refreshTick = 0 }: MessagesCenterPanelProps) {
  const displayTimezone = useDisplayTimezone();

  // Account stats state
  const [accountStats, setAccountStats] = useState<AccountStatsResponse | null>(null);
  const [statsLoading, setStatsLoading] = useState(true);
  const [statsRefreshing, setStatsRefreshing] = useState(false);
  const [statsError, setStatsError] = useState("");
  const statsSeqRef = useRef(0);
  const statsAbortRef = useRef<AbortController | null>(null);

  // Follow drafts state
  const [followDrafts, setFollowDrafts] = useState<FollowDraftItem[]>([]);
  const [draftsLoading, setDraftsLoading] = useState(true);
  const [draftsError, setDraftsError] = useState("");
  const [actingDraftIds, setActingDraftIds] = useState<Set<string>>(() => new Set());
  const draftsSeqRef = useRef(0);
  const draftsAbortRef = useRef<AbortController | null>(null);

  // Messages center feed state
  const [kind, setKind] = useState<MessagesCenterKind>("all");
  const [tier, setTier] = useState<"all" | ActorTier>("all");
  const [page, setPage] = useState(1);
  const [feedData, setFeedData] = useState<MessagesCenterResponse | null>(null);
  const [feedLoading, setFeedLoading] = useState(true);
  const [feedError, setFeedError] = useState("");
  const feedSeqRef = useRef(0);
  const feedAbortRef = useRef<AbortController | null>(null);

  const loadAccountStats = useCallback(async (forceRefresh = false) => {
    statsAbortRef.current?.abort();
    const controller = new AbortController();
    statsAbortRef.current = controller;
    const seq = ++statsSeqRef.current;

    if (forceRefresh) {
      setStatsRefreshing(true);
    } else {
      setStatsLoading((prev) => prev || !accountStats);
    }
    setStatsError("");

    try {
      const next = await fetchAccountStats(forceRefresh, controller.signal);
      if (seq !== statsSeqRef.current || controller.signal.aborted) return;
      setAccountStats(next);
      if (forceRefresh) {
        emitNotice(next.stale ? "账号状态刷新遇到限流，已回退至最近缓存。" : "账号状态已刷新。");
      }
    } catch (err) {
      if (seq === statsSeqRef.current && !controller.signal.aborted && !isAbortError(err)) {
        const msg = errorMessage(err, "账号状态读取失败");
        setStatsError(msg);
        if (forceRefresh) emitNotice(msg, true);
      }
    } finally {
      if (statsAbortRef.current === controller) statsAbortRef.current = null;
      if (seq === statsSeqRef.current && !controller.signal.aborted) {
        setStatsLoading(false);
        setStatsRefreshing(false);
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const loadFollowDrafts = useCallback(async () => {
    draftsAbortRef.current?.abort();
    const controller = new AbortController();
    draftsAbortRef.current = controller;
    const seq = ++draftsSeqRef.current;
    setDraftsError("");

    try {
      const list = await fetchFollowDrafts(controller.signal);
      if (seq !== draftsSeqRef.current || controller.signal.aborted) return;
      setFollowDrafts(list);
    } catch (err) {
      if (seq === draftsSeqRef.current && !controller.signal.aborted && !isAbortError(err)) {
        setDraftsError(errorMessage(err, "关注草稿读取失败"));
      }
    } finally {
      if (draftsAbortRef.current === controller) draftsAbortRef.current = null;
      if (seq === draftsSeqRef.current && !controller.signal.aborted) {
        setDraftsLoading(false);
      }
    }
  }, []);

  const loadMessagesCenter = useCallback(
    async (targetKind: MessagesCenterKind, targetTier: "all" | ActorTier, targetPage: number) => {
      feedAbortRef.current?.abort();
      const controller = new AbortController();
      feedAbortRef.current = controller;
      const seq = ++feedSeqRef.current;
      setFeedLoading(true);
      setFeedError("");

      try {
        const data = await fetchMessagesCenter(
          {
            kind: targetKind,
            tier: targetTier,
            page: targetPage,
            page_size: PAGE_SIZE,
          },
          controller.signal
        );
        if (seq !== feedSeqRef.current || controller.signal.aborted) return;
        setFeedData(data);
      } catch (err) {
        if (seq === feedSeqRef.current && !controller.signal.aborted && !isAbortError(err)) {
          setFeedError(errorMessage(err, "消息中心加载失败"));
        }
      } finally {
        if (feedAbortRef.current === controller) feedAbortRef.current = null;
        if (seq === feedSeqRef.current && !controller.signal.aborted) {
          setFeedLoading(false);
        }
      }
    },
    []
  );

  // Initial load & cleanup
  useEffect(() => {
    void loadAccountStats(false);
    return () => {
      statsAbortRef.current?.abort();
    };
  }, [loadAccountStats]);

  useEffect(() => {
    void loadFollowDrafts();
    return () => {
      draftsAbortRef.current?.abort();
    };
  }, [loadFollowDrafts, refreshTick]);

  useEffect(() => {
    void loadMessagesCenter(kind, tier, page);
    return () => {
      feedAbortRef.current?.abort();
    };
  }, [kind, tier, page, refreshTick, loadMessagesCenter]);

  const normalizedStats = useMemo(() => normalizeAccountStats(accountStats), [accountStats]);
  const unreadSummary = useMemo(() => {
    const fromStats = formatUnreadBadges(normalizedStats.unread);
    if (fromStats.length > 0) return fromStats;
    if (feedData?.unread && typeof feedData.unread === "object") {
      return formatUnreadBadges(feedData.unread);
    }
    return [];
  }, [normalizedStats.unread, feedData?.unread]);

  const pendingFollowDrafts = useMemo(
    () =>
      followDrafts.filter((draft) =>
        ["pending_review", "pending"].includes(String(draft.status || "pending_review"))
      ),
    [followDrafts]
  );

  async function handleFollowDraftAction(draft: FollowDraftItem, action: "approve" | "reject") {
    const id = String(draft.draft_id ?? draft.id ?? "");
    if (!id || actingDraftIds.has(id)) return;
    setActingDraftIds((prev) => new Set(prev).add(id));
    setDraftsError("");
    try {
      if (action === "approve") {
        await approveFollowDraft(id);
        emitNotice(`已通过关注 ${draft.target_name || draft.name || `UID ${draft.target_uid}`}。`);
      } else {
        await rejectFollowDraft(id);
        emitNotice(`已拒绝关注草稿（UID ${draft.target_uid}）。`);
      }
      await loadFollowDrafts();
    } catch (err) {
      const msg = errorMessage(err, action === "approve" ? "通过关注失败" : "拒绝关注失败");
      setDraftsError(msg);
      emitNotice(msg, true);
    } finally {
      setActingDraftIds((prev) => {
        const next = new Set(prev);
        next.delete(id);
        return next;
      });
    }
  }

  const dmCount = Number(feedData?.dm_count ?? 0);
  const privateHref = feedData?.private_href || "#messages";
  const items = feedData?.items || [];
  const totalItems = Number(feedData?.total ?? items.length);
  const followerDeltaText = formatSignedDelta(normalizedStats.follower24h);

  return (
    <div id="messages-center-view" className={styles.messagesCenterStack}>
      {/* 1. Compact Account Status Card */}
      <section
        id="account-status-card"
        className={styles.accountStatusCard}
        aria-label="账号状态卡片"
      >
        <div className={styles.accountStatusHeader}>
          <div className="actions">
            <h2 className="win-group-title" style={{ margin: 0 }}>
              账号状态
            </h2>
            {normalizedStats.stale && (
              <StatusPill
                label="缓存回退 · 数据可能陈旧"
                tone="amber"
                title={safeMessage(normalizedStats.staleReason) || "接口触发 412 风控或暂不可用，当前展示缓存快照"}
              />
            )}
            <span className="hint" data-account-captured-at="">
              {normalizedStats.capturedAt
                ? `采集于 ${formatTimestamp(normalizedStats.capturedAt, { timeZone: displayTimezone })}`
                : statsLoading
                  ? "正在读取账号状态…"
                  : "暂无采集时间"}
            </span>
          </div>
          <div className="actions">
            <button
              id="btn-refresh-account-stats"
              type="button"
              className="win-btn"
              disabled={statsRefreshing}
              aria-busy={statsRefreshing}
              onClick={() => void loadAccountStats(true)}
            >
              {statsRefreshing ? "刷新中…" : "刷新账号状态"}
            </button>
          </div>
        </div>

        {statsError && (
          <p className="error-text" role="alert" style={{ margin: 0 }}>
            {statsError}
          </p>
        )}

        {(normalizedStats.stale && normalizedStats.staleReason) && (
          <p className="hint" role="status" data-account-stale-reason="" style={{ margin: 0 }}>
            回退说明：{safeMessage(normalizedStats.staleReason)}
          </p>
        )}
        {normalizedStats.partial && normalizedStats.partialReasons.length > 0 && (
          <p className="hint" role="status" data-account-partial-reason="" style={{ margin: 0 }}>
            部分指标不可用：{normalizedStats.partialReasons.map(safeMessage).join("；")}
          </p>
        )}

        <dl className={styles.accountStatsGrid} aria-label="账号核心指标">
          <div className={styles.accountStatCell}>
            <dt>粉丝数</dt>
            <dd>
              <span data-stat="follower">{formatMetricCount(normalizedStats.follower)}</span>
              {followerDeltaText && (
                <span
                  data-stat="follower-24h"
                  className={
                    (normalizedStats.follower24h ?? 0) > 0
                      ? styles.deltaPositive
                      : (normalizedStats.follower24h ?? 0) < 0
                        ? styles.deltaNegative
                        : styles.deltaNeutral
                  }
                >
                  24h {followerDeltaText}
                </span>
              )}
            </dd>
          </div>

          <div className={styles.accountStatCell}>
            <dt>关注数</dt>
            <dd data-stat="following">{formatMetricCount(normalizedStats.following)}</dd>
          </div>

          <div className={styles.accountStatCell}>
            <dt>获赞总计</dt>
            <dd data-stat="likes">{formatMetricCount(normalizedStats.likes)}</dd>
          </div>

          <div className={styles.accountStatCell}>
            <dt>总播放量</dt>
            <dd data-stat="views">{formatMetricCount(normalizedStats.views)}</dd>
          </div>

          <div className={styles.accountStatCell}>
            <dt>未读摘要</dt>
            <dd className={styles.unreadSummaryText} data-stat="unread">
              {unreadSummary.length > 0 ? unreadSummary.join(" · ") : "暂无未读"}
            </dd>
          </div>
        </dl>
      </section>

      {/* 2. Pending Follow Drafts Approval Card */}
      <section
        id="follow-drafts-card"
        className="win-group-box"
        aria-label="待审核关注草稿"
      >
        <div className="panel-heading">
          <div className="actions">
            <h2 className="win-group-title" style={{ margin: 0 }}>
              待审核关注草稿
            </h2>
            <span className={styles.badgeCounter} data-follow-drafts-count="">
              {pendingFollowDrafts.length}
            </span>
          </div>
          <span className="hint">关注仅支持草稿人工审批，不自动关注</span>
        </div>

        {draftsError && (
          <p className="error-text" role="alert">
            {draftsError}
          </p>
        )}

        {draftsLoading && pendingFollowDrafts.length === 0 ? (
          <p className="hint">正在读取关注草稿…</p>
        ) : pendingFollowDrafts.length === 0 ? (
          <p className="hint" style={{ margin: 0 }}>
            暂无待审核的关注草稿。
          </p>
        ) : (
          <div className={styles.followDraftList}>
            {pendingFollowDrafts.map((draft) => {
              const id = String(draft.draft_id ?? draft.id ?? "");
              const isActing = actingDraftIds.has(id);
              const sourceHref = resolveFollowDraftSourceHref(draft);
              const targetLabel = draft.target_name || draft.name || `UID ${draft.target_uid}`;
              return (
                <article
                  key={id}
                  data-follow-draft-id={id}
                  className={styles.followDraftCard}
                >
                  <div className={styles.followDraftMain}>
                    <div className="actions">
                      <strong>{targetLabel}</strong>
                      <span className="badge">UID {draft.target_uid}</span>
                      {draft.created_at && (
                        <span className="hint">{formatRelativeTime(draft.created_at)}</span>
                      )}
                    </div>
                    {draft.reason && <p className={styles.followDraftReason}>{draft.reason}</p>}
                    {sourceHref && (
                      <a href={sourceHref} target="_blank" rel="noreferrer" className="win-link-btn">
                        查看来源 ↗
                      </a>
                    )}
                  </div>
                  <div className={styles.followDraftActions}>
                    <button
                      type="button"
                      className="primary"
                      disabled={isActing}
                      onClick={() => void handleFollowDraftAction(draft, "approve")}
                    >
                      {isActing ? "处理中…" : "通过关注"}
                    </button>
                    <button
                      type="button"
                      disabled={isActing}
                      onClick={() => void handleFollowDraftAction(draft, "reject")}
                    >
                      拒绝
                    </button>
                  </div>
                </article>
              );
            })}
          </div>
        )}
      </section>

      {Array.isArray(feedData?.campaigns) && (
        <CampaignsPanel items={feedData.campaigns} refresh={() => loadMessagesCenter(kind, tier, page)} />
      )}

      {/* 3. Unified Messages Center Feed */}
      <section
        id="messages-center-feed"
        className="win-group-box"
        aria-label="消息中心列表"
      >
        <div className="panel-heading">
          <div className="actions">
            <h2 className="win-group-title" style={{ margin: 0 }}>
              消息中心
            </h2>
            <span className="hint">共 {totalItems} 条</span>
          </div>
          <div className="actions">
            <a
              id="messages-center-dm-pill"
              href={privateHref}
              className={styles.dmCountPill}
              title="私信正文仅在私信工作台查看"
            >
              <span>用户私信 {dmCount} 条</span>
              {feedData?.inbound_counts?.filter(item => item.source_kind !== "user").map(item =>
                <span key={item.platform + item.source_kind}>{item.platform} · {originLabel(item.source_kind)} {item.messages} 条</span>
              )}
              {!!feedData?.dm_fault_count && <span>私信异常 {feedData.dm_fault_count} 项</span>}
              <span>前往私信 →</span>
            </a>
            <button
              type="button"
              className="win-btn"
              onClick={() => {
                void loadMessagesCenter(kind, tier, page);
                void loadFollowDrafts();
              }}
            >
              刷新列表
            </button>
          </div>
        </div>

        {/* Category filter chips */}
        <div className={styles.messagesFilterBar}>
          <div
            className={styles.filterGroup}
            role="group"
            aria-label="消息分类筛选"
          >
            {MESSAGE_KIND_OPTIONS.map((opt) => (
              <button
                key={opt.key}
                type="button"
                data-msg-kind={opt.key}
                aria-pressed={kind === opt.key}
                onClick={() => {
                  setKind(opt.key);
                  setPage(1);
                }}
              >
                {opt.label}
              </button>
            ))}
          </div>

          <label className={styles.dayLabel}>
            <span>身份层级</span>
            <select
              id="messages-center-tier-filter"
              aria-label="按社交身份筛选"
              value={tier}
              onChange={(event) => {
                setTier(event.target.value as "all" | ActorTier);
                setPage(1);
              }}
            >
              {ACTOR_TIER_FILTER_OPTIONS.map((opt) => (
                <option key={opt.key} value={opt.key}>
                  {opt.label}
                </option>
              ))}
            </select>
          </label>
        </div>

        {feedError && (
          <p className="error-text" role="alert">
            {feedError}
          </p>
        )}

        {feedLoading && items.length === 0 ? (
          <p className="hint" role="status">
            正在读取消息中心…
          </p>
        ) : items.length === 0 ? (
          <p className="hint">暂无符合筛选的消息或动态。</p>
        ) : (
          <div className={styles.messagesFeedList}>
            {items.map((item, idx) => {
              const key = item.id || item.event_id || `${item.kind}-${idx}`;
              const kindLabel = MESSAGE_KIND_LABELS[item.kind] || item.kind;
              const tierMeta = item.actor_tier ? ACTOR_TIER_META[item.actor_tier] : undefined;
              const actorSummary = summarizeItemActor(item);
              const body = resolveItemBody(item);
              const sourceHref = resolveMessagesCenterItemSourceHref(item);
              const ts = item.occurred_at ?? item.timestamp ?? item.created_at;
              const routeLabel = item.route ? ROUTE_MODE_LABELS[item.route] || item.route : null;

              return (
                <article
                  key={key}
                  data-msg-item-id={key}
                  className={styles.messagesFeedItem}
                >
                  <div className="panel-heading">
                    <div className="actions">
                      <span className="badge" data-msg-item-kind={item.kind}>
                        {kindLabel}
                      </span>
                      {tierMeta && (
                        <StatusPill
                          label={tierMeta.label}
                          tone={tierMeta.tone}
                        />
                      )}
                      {item.urgent && (
                        <StatusPill label="重要提醒" tone="bad" />
                      )}
                      {routeLabel && (
                        <span className="hint">[{routeLabel}]</span>
                      )}
                      {actorSummary && <strong>{actorSummary}</strong>}
                    </div>
                    <span className="hint">
                      {ts ? formatRelativeTime(ts, { timeZone: displayTimezone }) : ""}
                    </span>
                  </div>

                  {item.title && (
                    <div className={styles.messagesFeedTitle}>{item.title}</div>
                  )}
                  {item.resource_title && item.resource_title !== item.title && (
                    <div className="hint">来源作品：{item.resource_title}</div>
                  )}
                  {body && (
                    <p className="quoted-text" style={{ margin: "6px 0" }}>
                      {body}
                    </p>
                  )}
                  {item.status === "invalid" && (
                    <p className="error-text" data-generation-diagnostic="">
                      {item.generation_diagnostic?.message || "输出无效，已保留诊断记录"}
                    </p>
                  )}
                  {sourceHref && (
                    <a href={sourceHref} target="_blank" rel="noreferrer" className="win-link-btn">
                      查看来源 ↗
                    </a>
                  )}
                </article>
              );
            })}
          </div>
        )}

        <div style={{ marginTop: 12 }}>
          <Paginator
            currentPage={feedData?.page || page}
            totalItems={totalItems}
            pageSize={feedData?.page_size || PAGE_SIZE}
            onPageChange={setPage}
          />
        </div>
      </section>
    </div>
  );
}
