import { useCallback, useEffect, useRef, useState } from "react";
import { apiGet } from "@/shared/api/client";
import { useDisplayTimezone } from "@/shared/lib/displayTimezone";
import { formatTimestamp, humanizeStatus } from "@/shared/lib/formatters";
import type { ParsedRoute } from "@/shell/navigation";
import { OperationsWorkbench, type WorkbenchTab } from "./OperationsWorkbench";
import styles from "./operations.module.css";
import {
  extractBrowsingIntentId,
  formatVisibilityDetail,
  getVisibilityMeta,
  sentLinkLabel,
  verifyIntentVisibility,
} from "./visibility";
import type {
  ActivityItem,
  ActivityResponse,
  BrowsingIntent,
  BrowsingRound,
  BrowsingTask,
  DiscoveryHistoryItem,
  DiscoveryHistoryResponse,
  DiscoveryPublishedItem,
  DiscoveryRecordsResponse,
  EvidenceSegment,
  InboxEventItem,
  InboxRecordsResponse,
  QueueDetail,
} from "./types";

function toArray<T>(value: T[] | { items?: T[] } | null | undefined): T[] {
  if (Array.isArray(value)) return value;
  if (value && Array.isArray(value.items)) return value.items;
  return [];
}

const OUTCOME_LABELS: Record<string, string> = {
  new_reply: "本轮新回",
  previous_reply: "此前已回",
  same_account: "同账号已回 · 归属未确认",
  pending_verification: "待核对",
  read: "已读",
  published: "已发送",
};

export function AutomationRecordsPage({ route }: { route: ParsedRoute }) {
  const displayTimezone = useDisplayTimezone();
  const routeRoundId =
    route.routeKind === "round" && /^[\w-]+$/.test(route.routeId || "")
      ? route.routeId || null
      : null;
  const routeTaskId =
    routeRoundId && /^[\w-]+$/.test(route.taskId || "") ? route.taskId || null : null;

  const [activeTab, setActiveTab] = useState<WorkbenchTab>(routeRoundId ? "tasks" : "rounds");
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(routeTaskId);

  const [tasks, setTasks] = useState<BrowsingTask[]>([]);
  const [rounds, setRounds] = useState<BrowsingRound[]>([]);
  const [intents, setIntents] = useState<BrowsingIntent[]>([]);
  const [inbox, setInbox] = useState<InboxEventItem[]>([]);
  const [publishedItems, setPublishedItems] = useState<DiscoveryPublishedItem[]>([]);
  const [watchedVideos, setWatchedVideos] = useState<DiscoveryHistoryItem[]>([]);
  const [watchedDay, setWatchedDay] = useState("");
  const [watchedTotal, setWatchedTotal] = useState(0);
  const [evidenceCache, setEvidenceCache] = useState<Record<string, EvidenceSegment[]>>({});

  // Round activity
  const [activityItems, setActivityItems] = useState<ActivityItem[]>([]);
  const [activityPage, setActivityPage] = useState(1);
  const [activityPages, setActivityPages] = useState(1);
  const [activityError, setActivityError] = useState("");
  const [selectedActivityRoundId, setSelectedActivityRoundId] = useState<string | null>(null);
  const [openEvents, setOpenEvents] = useState<Set<string>>(() => new Set());
  const [recheckingIds, setRecheckingIds] = useState<Set<string>>(() => new Set());

  const prevRoundRef = useRef<string | null | undefined>(undefined);
  const activeActivityRoundRef = useRef<string | undefined>(undefined);
  const activityRequestSeq = useRef(0);
  const refreshSeq = useRef(0);

  useEffect(() => {
    if (prevRoundRef.current !== routeRoundId) {
      prevRoundRef.current = routeRoundId;
      setActiveTab(routeRoundId ? "tasks" : "rounds");
      setActivityPage(1);
    }
    if (routeTaskId) {
      setActiveTab("tasks");
      setSelectedTaskId(routeTaskId);
    }
  }, [routeRoundId, routeTaskId]);

  const loadRoundActivity = useCallback(
    async (roundId: string | undefined, targetPage: number): Promise<number> => {
      if (!roundId) {
        setActivityItems([]);
        setActivityPages(1);
        setActivityError("");
        setSelectedActivityRoundId(null);
        return 0;
      }
      const seq = ++activityRequestSeq.current;
      try {
        const data = await apiGet<"/api/v1/operations/activity", ActivityResponse>(
          "/api/v1/operations/activity",
          {
            query: {
              page_size: 20,
              page: targetPage,
              round_id: roundId,
            },
          }
        );
        if (seq !== activityRequestSeq.current) return 0;
        const nextItems = data.items || [];
        setActivityItems(nextItems);
        setActivityPage(data.page || targetPage);
        setActivityPages(data.pages || 1);
        setActivityError("");
        setSelectedActivityRoundId(roundId);
        return nextItems.length;
      } catch {
        if (seq === activityRequestSeq.current) {
          setActivityError("本轮事件读取失败，刷新后重试。");
        }
        return 0;
      }
    },
    []
  );

  // IMPORTANT: record refresh reads ONLY record collections; parent status stays with coordinator.
  const refreshRecords = useCallback(async () => {
    const seq = ++refreshSeq.current;
    const tasksQuery = routeRoundId ? { round_id: routeRoundId } : undefined;
    const results = await Promise.allSettled([
      apiGet<"/api/v1/operations/tasks", BrowsingTask[] | { items: BrowsingTask[] }>(
        "/api/v1/operations/tasks",
        tasksQuery ? { query: tasksQuery } : undefined
      ),
      apiGet<"/api/v1/operations/rounds", BrowsingRound[] | { items: BrowsingRound[] }>(
        "/api/v1/operations/rounds"
      ),
      apiGet<"/api/v1/operations/intents", BrowsingIntent[] | { items: BrowsingIntent[] }>(
        "/api/v1/operations/intents"
      ),
      apiGet<"/api/v1/operations/inbox", InboxRecordsResponse>("/api/v1/operations/inbox"),
      apiGet<"/api/v1/operations/discovery/records", DiscoveryRecordsResponse>(
        "/api/v1/operations/discovery/records"
      ),
      apiGet<"/api/v1/operations/discovery/history", DiscoveryHistoryResponse>(
        "/api/v1/operations/discovery/history",
        { query: { page: 1, page_size: 20 } }
      ),
    ]);
    if (seq !== refreshSeq.current) return;

    let nextRounds = rounds;
    if (results[0].status === "fulfilled") setTasks(toArray(results[0].value));
    if (results[1].status === "fulfilled") {
      nextRounds = toArray(results[1].value);
      setRounds(nextRounds);
    }
    if (results[2].status === "fulfilled") {
      setIntents(
        toArray(results[2].value).filter((row) => ["video_like", "video_fav"].includes(row.kind))
      );
    }
    if (results[3].status === "fulfilled") setInbox(toArray(results[3].value));
    if (results[4].status === "fulfilled") {
      setPublishedItems(results[4].value.sent || []);
    }
    if (results[5].status === "fulfilled") {
      setWatchedVideos(results[5].value.items || []);
      setWatchedDay(results[5].value.day || "");
      setWatchedTotal(results[5].value.total ?? (results[5].value.items || []).length);
    }

    const preferredRound =
      routeRoundId ||
      nextRounds.find((item) => item.status === "running")?.id ||
      nextRounds[0]?.id;

    let nextPage = activityPage;
    if (preferredRound !== activeActivityRoundRef.current) {
      activeActivityRoundRef.current = preferredRound;
      nextPage = 1;
      setActivityPage(1);
    }
    const count = await loadRoundActivity(preferredRound, nextPage);
    if (!routeRoundId && count === 0 && nextRounds.length > 1) {
      for (const candidate of nextRounds.slice(0, 10)) {
        if (!candidate?.id || candidate.id === preferredRound) continue;
        const foundCount = await loadRoundActivity(candidate.id, 1);
        if (seq !== refreshSeq.current) return;
        if (foundCount > 0) {
          activeActivityRoundRef.current = candidate.id;
          setActivityPage(1);
          return;
        }
      }
      // Restore preferred round if all recent rounds are genuinely empty
      await loadRoundActivity(preferredRound, 1);
    }
  }, [routeRoundId, activityPage, loadRoundActivity, rounds]);

  useEffect(() => {
    void refreshRecords();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [routeRoundId]);

  useEffect(() => {
    const timer = setInterval(() => {
      if (typeof document !== "undefined" && document.hidden) return;
      void refreshRecords();
    }, 8000);
    return () => clearInterval(timer);
  }, [refreshRecords]);

  async function loadEvidenceForPublished(id: string) {
    if (evidenceCache[id]) return;
    try {
      const record = await apiGet<
        "/api/v1/operations/comments/workbench/{channel}/{identity}",
        QueueDetail
      >("/api/v1/operations/comments/workbench/{channel}/{identity}", {
        pathParams: { channel: "browsing", identity: id },
      });
      if (record.evidence_segments?.length) {
        setEvidenceCache((prev) => ({ ...prev, [id]: record.evidence_segments! }));
      }
    } catch {
      // Allow retry on next expand
    }
  }

  return (
    <section data-section="automation-records" className="win-page-view">
      <div className="page-heading win-heading">
        <h1>运行记录</h1>
        <a href="#automation" className="button quiet">
          返回控制台
        </a>
      </div>

      <section className="win-group-box">
        <div className="panel-heading">
          <h2 id="automation-round-activity-title">本轮事件</h2>
          {selectedActivityRoundId && (
            <span className="hint">轮次 {selectedActivityRoundId.slice(0, 8)}</span>
          )}
        </div>
        <div id="automation-round-activity">
          {activityError ? (
            <p role="status">{activityError}</p>
          ) : activityItems.length === 0 ? (
            <p className="hint">本轮暂无可展示的事件。</p>
          ) : (
            activityItems.map((item) => {
              const resultLabel =
                OUTCOME_LABELS[item.comment_outcome || item.status || ""] ||
                humanizeStatus(item.status).label;
              const ownership = [
                item.own_resource === true ? (item.bvid ? "自有投稿" : "自有动态") : "",
                item.own_thread === true
                  ? "号主的楼"
                  : item.own_thread === false
                    ? "观众的楼"
                    : "",
              ].filter(Boolean);
              const body = item.account_reply_text || item.confirmed_reply_text || item.text;
              const sourceLink = item.source_href || item.href;
              const visMeta =
                item.kind === "comment"
                  ? getVisibilityMeta(item.visibility) ||
                    (item.sent_href ? getVisibilityMeta("not_checked") : null)
                  : null;
              const visDetailText =
                item.kind === "comment"
                  ? formatVisibilityDetail(item.visibility_detail, item.visibility_checked_at)
                  : "";
              const verifyIntentId = item.kind === "comment" ? extractBrowsingIntentId(item) : null;
              const isRechecking = Boolean(verifyIntentId && recheckingIds.has(verifyIntentId));

              return (
                <article key={item.id} className={styles.activityRow}>
                  <div>
                    <strong>
                      {item.title} · {resultLabel}
                      {visMeta ? ` · ${visMeta.label}` : ""}
                    </strong>
                    {ownership.length > 0 && <p>{ownership.join(" · ")}</p>}
                    {item.source_text && <blockquote>{item.source_text}</blockquote>}
                    {body && <p>{body}</p>}
                    <div className="actions">
                      {sourceLink && (
                        <a
                          href={sourceLink}
                          target={sourceLink.startsWith("https://") ? "_blank" : undefined}
                          rel={sourceLink.startsWith("https://") ? "noreferrer" : undefined}
                        >
                          {item.source_href ? "打开原评论" : "打开来源"}
                        </a>
                      )}
                      {item.sent_href && (
                        <a
                          href={item.sent_href}
                          data-sent-link-visibility={item.visibility || "not_checked"}
                          target={item.sent_href.startsWith("https://") ? "_blank" : undefined}
                          rel={item.sent_href.startsWith("https://") ? "noreferrer" : undefined}
                        >
                          {sentLinkLabel(item.visibility)}
                        </a>
                      )}
                      {verifyIntentId && (
                        <button
                          type="button"
                          disabled={isRechecking}
                          onClick={async () => {
                            setRecheckingIds((prev) => new Set(prev).add(verifyIntentId));
                            try {
                              await verifyIntentVisibility(verifyIntentId);
                              await loadRoundActivity(activeActivityRoundRef.current, activityPage);
                            } finally {
                              setRecheckingIds((prev) => {
                                const next = new Set(prev);
                                next.delete(verifyIntentId);
                                return next;
                              });
                            }
                          }}
                        >
                          {isRechecking ? "复查中…" : "复查可见性"}
                        </button>
                      )}
                    </div>
                    {(item.reason || item.error || visMeta) && (
                      <details
                        data-event={item.id}
                        open={openEvents.has(item.id)}
                        onToggle={(e) => {
                          const open = e.currentTarget.open;
                          setOpenEvents((prev) => {
                            if (prev.has(item.id) === open) return prev;
                            const next = new Set(prev);
                            if (open) next.add(item.id);
                            else next.delete(item.id);
                            return next;
                          });
                        }}
                      >
                        <summary>处理详情</summary>
                        {visMeta && (
                          <p className={visMeta.isIssue ? "error-text" : "hint"}>
                            平台可见性：{visMeta.label}
                            {visDetailText ? ` · ${visDetailText}` : ""}
                          </p>
                        )}
                        {item.reason && <p>{item.reason}</p>}
                        {item.error && <p>{item.error}</p>}
                      </details>
                    )}
                  </div>
                </article>
              );
            })
          )}

          {activityPages > 1 && (
            <div className="actions" style={{ marginTop: 10 }}>
              <button
                type="button"
                disabled={activityPage <= 1}
                onClick={() => {
                  const target = Math.max(1, activityPage - 1);
                  setActivityPage(target);
                  void loadRoundActivity(activeActivityRoundRef.current, target);
                }}
              >
                上一页
              </button>
              <span>
                第 {activityPage} / {activityPages} 页
              </span>
              <button
                type="button"
                disabled={activityPage >= activityPages}
                onClick={() => {
                  const target = activityPage + 1;
                  setActivityPage(target);
                  void loadRoundActivity(activeActivityRoundRef.current, target);
                }}
              >
                下一页
              </button>
            </div>
          )}
        </div>
      </section>

      <section className="win-group-box" id="automation-watched-videos" style={{ marginTop: 16 }}>
        <div className="panel-heading">
          <h2 id="automation-watched-videos-title">近期观看视频</h2>
          <span className="hint">
            {watchedDay ? `${watchedDay} · ` : ""}共 {watchedTotal} 条
          </span>
        </div>
        <div id="automation-watched-list">
          {watchedVideos.length === 0 ? (
            <p className="hint">暂无已观看视频记录。</p>
          ) : (
            watchedVideos.map((video) => {
              const statusMeta = humanizeStatus(video.status);
              const decisionText = video.main_decision?.explanation || video.reason || video.error;
              const pref = video.main_decision?.video_preference;
              const prefLabel =
                pref === "like"
                  ? "喜欢"
                  : pref === "not_interested"
                    ? "不感兴趣"
                    : pref === "neutral"
                      ? "一般"
                      : "";
              const href = video.href || `https://www.bilibili.com/video/${video.bvid}`;
              return (
                <article key={video.bvid} className={styles.activityRow}>
                  <div>
                    <strong>
                      {video.title || video.bvid} · {video.bvid} · {statusMeta.label}
                    </strong>
                    <p className="hint">
                      {[
                        video.watched ? "已观看" : "已收录",
                        prefLabel ? `偏好：${prefLabel}` : "",
                        (video.reply_count ?? 0) > 0 ? `已发评论 ${video.reply_count} 条` : "",
                        formatTimestamp(video.updated_at, {
                          includeSeconds: true,
                          timeZone: displayTimezone,
                        }),
                      ]
                        .filter(Boolean)
                        .join(" · ")}
                    </p>
                    {decisionText && <p>{decisionText}</p>}
                    <div className="actions">
                      <a href={href} target="_blank" rel="noreferrer">
                        打开视频
                      </a>
                      {video.round_id && (
                        <a href={`#automation-records/${video.round_id}`}>查看所在轮次</a>
                      )}
                    </div>
                  </div>
                </article>
              );
            })
          )}
        </div>
      </section>

      <details
        className="win-group-box"
        id="automation-diagnostics"
        open={Boolean(routeTaskId || routeRoundId)}
        style={{ marginTop: 16 }}
      >
        <summary>任务与诊断</summary>
        <div id="automation-panel" style={{ marginTop: 12 }}>
          <OperationsWorkbench
            tasks={tasks}
            rounds={rounds}
            intents={intents}
            inbox={inbox}
            activeTab={activeTab}
            onTabChange={setActiveTab}
            roundFilter={routeRoundId}
            selectedTaskId={selectedTaskId}
            onSelectTaskId={setSelectedTaskId}
            onRefresh={refreshRecords}
          />
        </div>
      </details>

      <details className="win-group-box" style={{ marginTop: 16 }}>
        <summary>近期公开发布</summary>
        <div className="panel-heading">
          <a href="#comments/history" className="win-link-btn">
            查看全部已执行评论 →
          </a>
        </div>
        <div id="discovery-published">
          {publishedItems.length === 0 ? (
            <p className="hint">暂无发送记录。</p>
          ) : (
            publishedItems.map((item) => (
              <details
                key={item.id}
                className={styles.issueRow}
                onToggle={(e) => {
                  if (e.currentTarget.open) {
                    void loadEvidenceForPublished(item.id);
                  }
                }}
              >
                <summary>
                  {item.kind === "top_level" ? "主评" : "跟帖"} · {item.bvid} ·{" "}
                  {formatTimestamp(item.updated_at, { includeSeconds: true, timeZone: displayTimezone })}
                </summary>
                {item.text && <blockquote className="quoted-text">{item.text}</blockquote>}
                {item.receipt_id && <p className="hint">平台回执 {item.receipt_id}</p>}
                <a href={`#comments/history/browsing/${item.id}`}>查看来源与回执</a>
                {evidenceCache[item.id] && (
                  <div className="evidence-list" style={{ marginTop: 8 }}>
                    {evidenceCache[item.id].map((seg, idx) => {
                      const sec = seg.start ?? seg.time ?? seg.timestamp;
                      const meta = [
                        seg.id?.startsWith("frame:") ? "画面观察" : "字幕原文",
                        seg.cid && `CID ${seg.cid}`,
                        Number.isFinite(sec) && `${sec} 秒`,
                      ].filter(Boolean);
                      return (
                        <div key={seg.id || idx}>
                          {meta.length > 0 && <p className="hint">{meta.join(" · ")}</p>}
                          <blockquote className="quoted-text">
                            {seg.text || seg.observation || seg.content || "材料正文不可用"}
                          </blockquote>
                        </div>
                      );
                    })}
                  </div>
                )}
              </details>
            ))
          )}
        </div>
      </details>
    </section>
  );
}
