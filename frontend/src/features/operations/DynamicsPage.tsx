import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  MemePickerModal,
  OperationContinuationCard,
  StatusPill,
  useUnsavedGuard,
  type MemeAsset,
} from "@/shared";
import { apiGet, apiPost, apiPut } from "@/shared/api/client";
import { useAppSession } from "@/shared/hooks/useAppSession";
import { emitNotice, errorMessage } from "@/shared/lib/errors";
import { DynamicHistory } from "./DynamicHistory";
import { DraftDispositionNotice } from "./DraftDispositionNotice";
import { DynamicPostEvidence, type DynamicReviewInput } from "./DynamicPostEvidence";
import { DynamicPublishedActions } from "./DynamicPublishedActions";
import { formatDateTime } from "./DynamicSources";
import type { ParsedRoute } from "@/shell/navigation";
import { useOperationsControl } from "@/shared/operations/operationsStore";
import { DynamicPolicyForm } from "./PolicyForms";
import styles from "./operations.module.css";
import type {
  DynamicDecision,
  DynamicEditResult,
  DynamicMaterials,
  DynamicMemory,
  DynamicPolicy,
  DynamicPost,
} from "./types";

const POST_STATUS_LABELS: Record<string, string> = {
  pending_review: "待审核",
  approved: "已审核 · 待发布",
  publish_uncertain: "待核对",
  publishing: "发布中",
  published: "已发布",
  publish_failed: "发布失败",
  rejected: "已拒绝",
  invalidated: "已失效",
  duplicate: "已合并",
  deferred: "已暂缓",
  reconsidered: "已重新评估",
  retired: "已淘汰",
};

const TERMINAL_POST_STATUSES = new Set(["published", "rejected", "invalidated", "deferred", "reconsidered", "duplicate", "retired"]);
const BG_REFRESH_THROTTLE_MS = 8_000;
const ACCEPT_ALL_CHANNELS_MEMES = (asset: MemeAsset) =>
  (asset.usage_scope || "all_channels") === "all_channels";

function postStatusTone(status: string): "good" | "amber" | "bad" | "neutral" {
  if (status === "published") return "good";
  if (status === "approved" || status === "publishing") return "neutral";
  if (status === "rejected" || status === "publish_failed") return "bad";
  if (status === "publish_uncertain" || status === "invalidated") return "amber";
  return "neutral";
}

export function DynamicsPage({ route }: { route: ParsedRoute }) {
  const { status: sysStatus } = useAppSession();
  const control = useOperationsControl();
  const routeEditRequestId =
    route.routeKind === "edits" && route.routeId ? route.routeId : "";
  const routePostId = route.routeKind === "posts" && route.routeId ? Number(route.routeId) : null;

  const [policy, setPolicy] = useState<DynamicPolicy | null>(null);
  const [policyLoadError, setPolicyLoadError] = useState<string | null>(null);
  const [policyDirty, setPolicyDirty] = useState(false);

  const [posts, setPosts] = useState<DynamicPost[]>([]);
  const [decisions, setDecisions] = useState<DynamicDecision[]>([]);
  const [memories, setMemories] = useState<DynamicMemory[]>([]);
  const [materials, setMaterials] = useState<DynamicMaterials | null>(null);
  const [materialsLoadError, setMaterialsLoadError] = useState<string | null>(null);
  const [pageLoadError, setPageLoadError] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);

  const [postView, setPostView] = useState<"pending" | "history">("pending");
  const [selectedPostId, setSelectedPostId] = useState<number | null>(null);
  const [detachedPost, setDetachedPost] = useState<DynamicPost | null>(null);
  const [listPlaceholder, setListPlaceholder] = useState("请选择左侧一条动态查看详情。");

  const [draftEdits, setDraftEdits] = useState<Map<number, string>>(() => new Map());
  const [topicInput, setTopicInput] = useState("");
  const [evaluateStatus, setEvaluateStatus] = useState("");
  const [actionStatus, setActionStatus] = useState("");
  const [actionError, setActionError] = useState("");
  const [busy, setBusy] = useState(false);

  const [memePickerOpen, setMemePickerOpen] = useState(false);
  const [memoryErrors, setMemoryErrors] = useState<Map<number, string>>(() => new Map());

  const [editRequestIdInput, setEditRequestIdInput] = useState(routeEditRequestId);
  const [editResult, setEditResult] = useState<DynamicEditResult | null>(null);
  const [editApplyBusy, setEditApplyBusy] = useState(false);
  const [editApplyError, setEditApplyError] = useState("");

  const refreshSeqRef = useRef(0);
  const lastBgRefreshAtRef = useRef(0);
  const memoriesLoadedRef = useRef(false);
  const prevFingerprintRef = useRef("");

  const hasDirtyDrafts = useMemo(() => {
    for (const [postId, editedText] of draftEdits.entries()) {
      const existing = posts.find((p) => p.id === postId);
      const baseText = existing?.content ?? detachedPost?.content ?? "";
      if (editedText !== baseText) {
        return true;
      }
    }
    return false;
  }, [draftEdits, posts, detachedPost]);

  useUnsavedGuard("dynamics-draft-edits", hasDirtyDrafts || policyDirty);

  useEffect(() => {
    if (routeEditRequestId) {
      setEditRequestIdInput(routeEditRequestId);
      setEditResult((prev) =>
        prev?.request_id === routeEditRequestId ? prev : null
      );
      setEditApplyError("");
    }
  }, [routeEditRequestId]);

  const refreshDynamics = useCallback(
    async (options?: { background?: boolean; force?: boolean }) => {
      const isBg = Boolean(options?.background);
      const now = Date.now();
      if (isBg && !options?.force && now - lastBgRefreshAtRef.current < BG_REFRESH_THROTTLE_MS) {
        return;
      }
      if (isBg) {
        lastBgRefreshAtRef.current = now;
      }
      const seq = ++refreshSeqRef.current;

      try {
        const [policyRes, postsRes, decisionsRes, materialsRes] = await Promise.allSettled([
          apiGet<"/api/v1/operations/dynamics/policy", DynamicPolicy>(
            "/api/v1/operations/dynamics/policy"
          ),
          apiGet<"/api/v1/operations/dynamics/posts", DynamicPost[]>(
            "/api/v1/operations/dynamics/posts"
          ),
          apiGet<"/api/v1/operations/dynamics/decisions", DynamicDecision[]>(
            "/api/v1/operations/dynamics/decisions"
          ),
          apiGet<"/api/v1/operations/dynamics/materials", DynamicMaterials>(
            "/api/v1/operations/dynamics/materials"
          ),
        ]);
        if (seq !== refreshSeqRef.current) return;

        if (policyRes.status === "fulfilled") {
          setPolicy(policyRes.value);
          setPolicyLoadError(null);
        } else if (!isBg) {
          setPolicyLoadError(errorMessage(policyRes.reason, "动态策略读取失败。"));
        }

        if (materialsRes.status === "fulfilled") {
          setMaterials(materialsRes.value);
          setMaterialsLoadError(null);
        } else if (!isBg) {
          setMaterialsLoadError(errorMessage(materialsRes.reason, "可取材材料读取失败。"));
        }

        const postsArr =
          postsRes.status === "fulfilled" && Array.isArray(postsRes.value)
            ? postsRes.value
            : posts;
        const decisionsArr =
          decisionsRes.status === "fulfilled" && Array.isArray(decisionsRes.value)
            ? decisionsRes.value
            : [];

        const fingerprint = `${postsArr.map((p) => `${p.id}:${p.status}:${p.content || ""}`).join("|")}#${decisionsArr.map((d) => `${d.id}:${d.status}`).join("|")}`;
        const changed = fingerprint !== prevFingerprintRef.current;
        prevFingerprintRef.current = fingerprint;

        let nextMemories: DynamicMemory[] | null = null;
        let memoriesFailed: unknown = null;
        if (!isBg || !memoriesLoadedRef.current || changed) {
          try {
            const mems = await apiGet<"/api/v1/operations/dynamics/memories", DynamicMemory[]>(
              "/api/v1/operations/dynamics/memories",
              { query: { limit: 100 } }
            );
            if (seq !== refreshSeqRef.current) return;
            nextMemories = Array.isArray(mems) ? mems : [];
            memoriesLoadedRef.current = true;
          } catch (err) {
            memoriesFailed = err;
          }
        }

        if (postsRes.status === "fulfilled") setPosts(postsArr);
        if (decisionsRes.status === "fulfilled") setDecisions(decisionsArr);
        if (nextMemories !== null) {
          setMemories(nextMemories);
        }

        const generalFailure =
          postsRes.status === "rejected"
            ? postsRes.reason
            : decisionsRes.status === "rejected"
              ? decisionsRes.reason
              : memoriesFailed;
        if (generalFailure) {
          if (!isBg) {
            const msg = errorMessage(generalFailure, "动态工坊加载失败。");
            setPageLoadError(msg);
            setActionError(msg);
          }
        } else {
          setPageLoadError(null);
        }
        if (
          postsRes.status === "fulfilled" &&
          decisionsRes.status === "fulfilled" &&
          materialsRes.status === "fulfilled"
        ) {
          setLoaded(true);
        }

        // Background reconciliation when selected pending post leaves the active list
        if (postsRes.status === "fulfilled" && selectedPostId != null && postView === "pending") {
          const updated = postsArr.find((p) => p.id === selectedPostId);
          const removedFromPending = !updated || TERMINAL_POST_STATUSES.has(updated.status);
          if (removedFromPending) {
            const editedText = draftEdits.get(selectedPostId);
            const originalText =
              updated?.content ??
              posts.find((p) => p.id === selectedPostId)?.content ??
              detachedPost?.content ??
              "";
            const isDirty = editedText !== undefined && editedText !== originalText;
            if (!isDirty) {
              setSelectedPostId(null);
              setDetachedPost(null);
              setMemePickerOpen(false);
              setDraftEdits((prev) => {
                if (!prev.has(selectedPostId)) return prev;
                const next = new Map(prev);
                next.delete(selectedPostId);
                return next;
              });
              setListPlaceholder("当前草稿已完成或移出待处理列表，请选择其他动态。");
            } else {
              const snapshot =
                updated ??
                posts.find((p) => p.id === selectedPostId) ??
                detachedPost;
              if (snapshot) {
                setDetachedPost(snapshot);
              }
            }
          } else {
            setDetachedPost(null);
          }
        }
      } catch (err) {
        if (seq !== refreshSeqRef.current) return;
        if (!isBg) {
          setActionError(errorMessage(err, "动态工坊加载失败。"));
        }
      }
    },
    [detachedPost, draftEdits, postView, posts, selectedPostId]
  );

  // Initial load & character/account scoped refresh
  const activeScopeKey = `${sysStatus?.character?.id || ""}:${control.status?.account_id || ""}`;
  useEffect(() => {
    if (!routePostId) return;
    let active = true;
    setSelectedPostId(null);
    setDetachedPost(null);
    void apiGet<"/api/v1/operations/dynamics/posts/{post_id}", DynamicPost>(
      "/api/v1/operations/dynamics/posts/{post_id}", { pathParams: { post_id: routePostId } }
    ).then((post) => {
      if (!active) return;
      setDetachedPost(post);
      setPostView(TERMINAL_POST_STATUSES.has(post.status) ? "history" : "pending");
      setSelectedPostId(post.id);
    }).catch((error) => { if (active) setActionError(errorMessage(error)); });
    return () => { active = false; };
  }, [routePostId, activeScopeKey]);
  useEffect(() => {
    void refreshDynamics({ force: true });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeScopeKey]);

  // Background poll every 10s (throttled at 8s inside refreshDynamics)
  useEffect(() => {
    const timer = window.setInterval(() => {
      void refreshDynamics({ background: true });
    }, 10_000);
    return () => window.clearInterval(timer);
  }, [refreshDynamics]);

  const filteredPosts = useMemo(() => {
    return posts.filter((post) =>
      postView === "history"
        ? TERMINAL_POST_STATUSES.has(post.status)
        : !TERMINAL_POST_STATUSES.has(post.status)
    );
  }, [posts, postView]);

  const activePost = useMemo(() => {
    if (selectedPostId == null) return null;
    const inView = filteredPosts.find((p) => p.id === selectedPostId);
    if (inView) return inView;
    if (detachedPost && detachedPost.id === selectedPostId) return detachedPost;
    return null;
  }, [detachedPost, filteredPosts, selectedPostId]);

  const isDetached = useMemo(() => {
    if (!activePost || !detachedPost || activePost.id !== detachedPost.id) return false;
    return !filteredPosts.some((p) => p.id === activePost.id);
  }, [activePost, detachedPost, filteredPosts]);

  const activeDraftText = activePost
    ? (draftEdits.get(activePost.id) ?? activePost.content ?? "")
    : "";

  const isSelectedEditable = Boolean(
    activePost &&
      !isDetached &&
      (activePost.status === "pending_review" ||
        activePost.status === "approved" ||
        activePost.status === "publish_failed")
  );
  const awaitingChoice = activePost?.illustration_choice === "awaiting_choice";

  const needsMentionReview = Boolean(
    activePost?.presentation?.mention_review || activePost?.pending_mentions?.length
  );
  const canPublish = Boolean(
    activePost && !isDetached && activePost.status === "approved" && !busy && !needsMentionReview && activeDraftText === activePost.content
  );

  async function handleEvaluate() {
    if (busy) return;
    setBusy(true);
    setActionError("");
    setEvaluateStatus("正在评估是否生成动态…");
    try {
      const payload = topicInput.trim() ? { topic: topicInput.trim() } : {};
      const res = await apiPost<
        "/api/v1/operations/dynamics/evaluate",
        { action?: string; reason?: string; post_id?: number },
        { topic?: string }
      >("/api/v1/operations/dynamics/evaluate", { body: payload });

      setEvaluateStatus(
        res.post_id
          ? "已生成新的动态草稿，请审核后发布。"
          : res.reason || "本轮评估决定暂不发动态。"
      );
      if (res.post_id) {
        setPostView("pending");
        setDetachedPost(null);
        setSelectedPostId(res.post_id);
        setTopicInput("");
      }
      await refreshDynamics({ force: true });
    } catch (err) {
      const msg = errorMessage(err, "触发动态评估失败。");
      setEvaluateStatus(msg);
      setActionError(msg);
      emitNotice(msg, true);
    } finally {
      setBusy(false);
    }
  }

  async function submitPostReview(
    post: DynamicPost,
    payload: DynamicReviewInput,
    successNotice: string
  ) {
    if (busy) return;
    setBusy(true);
    setActionError("");
    setActionStatus("");
    try {
      await apiPost<
        "/api/v1/operations/dynamics/posts/{post_id}/review",
        DynamicPost,
        typeof payload
      >("/api/v1/operations/dynamics/posts/{post_id}/review", {
        pathParams: { post_id: post.id },
        body: { ...payload, review_key: post.review_key },
      });

      if (payload.action === "edit" || payload.action === "approve" || payload.action === "reject") {
        setDraftEdits((prev) => {
          if (!prev.has(post.id)) return prev;
          const next = new Map(prev);
          next.delete(post.id);
          return next;
        });
      }
      if (payload.action === "reject") {
        setSelectedPostId(null);
        setDetachedPost(null);
        setMemePickerOpen(false);
        setListPlaceholder("已拒绝该动态草稿。请选择其他动态。");
      }
      setActionStatus(successNotice);
      emitNotice(successNotice);
      await refreshDynamics({ force: true });
    } catch (err) {
      const msg = errorMessage(err, "动态审核操作失败。");
      setActionError(msg);
      emitNotice(msg, true);
    } finally {
      setBusy(false);
    }
  }

  async function handlePublish(post: DynamicPost) {
    if (busy) return;
    setBusy(true);
    setActionError("");
    setActionStatus("");
    try {
      await apiPost<
        "/api/v1/operations/dynamics/posts/{post_id}/publish",
        DynamicPost,
        { text: string; review_key?: string }
      >("/api/v1/operations/dynamics/posts/{post_id}/publish", {
        pathParams: { post_id: post.id },
        body: {
          text: post.content ?? "",
          review_key: post.review_key,
        },
      });
      setDraftEdits((prev) => {
        if (!prev.has(post.id)) return prev;
        const next = new Map(prev);
        next.delete(post.id);
        return next;
      });
      setActionStatus("动态已提交发布，平台回执已保存。");
      emitNotice("动态已发布，平台回执已保存。");
      await refreshDynamics({ force: true });
    } catch (err) {
      await refreshDynamics({ force: true });
      const msg = errorMessage(err, "动态发布结果不确定，请核对 B 站动态与发布回执。");
      setActionError(`${msg} 请核对 B 站动态与发布回执。`);
      emitNotice(msg, true);
    } finally {
      setBusy(false);
    }
  }

  async function handleToggleMemoryPublic(mem: DynamicMemory, nextPublic: boolean) {
    setMemories((prev) =>
      prev.map((m) => (m.id === mem.id ? { ...m, public: nextPublic } : m))
    );
    setMemoryErrors((prev) => {
      if (!prev.has(mem.id)) return prev;
      const next = new Map(prev);
      next.delete(mem.id);
      return next;
    });
    try {
      const updated = await apiPut<
        "/api/v1/operations/dynamics/memories/{memory_id}",
        DynamicMemory,
        { public: boolean }
      >("/api/v1/operations/dynamics/memories/{memory_id}", {
        pathParams: { memory_id: mem.id },
        body: { public: nextPublic },
      });
      setMemories((prev) => prev.map((m) => (m.id === mem.id ? updated : m)));
      emitNotice(nextPublic ? "记忆已设为可公开提及。" : "记忆已取消公开。");
    } catch (err) {
      setMemories((prev) =>
        prev.map((m) => (m.id === mem.id ? { ...m, public: mem.public } : m))
      );
      const msg = errorMessage(err, "更新记忆公开状态失败。");
      setMemoryErrors((prev) => {
        const next = new Map(prev);
        next.set(mem.id, msg);
        return next;
      });
      emitNotice(msg, true);
    }
  }

  async function handleApplyDynamicEdit() {
    const requestId = editRequestIdInput.trim();
    if (!requestId || editApplyBusy) return;
    setEditApplyBusy(true);
    setEditApplyError("");
    try {
      const res = await apiPost<
        "/api/v1/operations/dynamics/edits/{request_id}/apply",
        DynamicEditResult,
        never
      >("/api/v1/operations/dynamics/edits/{request_id}/apply", {
        pathParams: { request_id: requestId },
      });
      setEditResult(res);
      if (res.status === "applied") {
        emitNotice("已核对原动态更新。");
      } else if (res.status === "pending_verification") {
        emitNotice("已提交修改请求，结果待核对。");
      }
      await refreshDynamics({ force: true });
    } catch (err) {
      const msg = errorMessage(err, "应用原动态修改失败。");
      setEditApplyError(msg);
      emitNotice(msg, true);
    } finally {
      setEditApplyBusy(false);
    }
  }

  return (
    <section data-section="dynamics" className="win-page-view">
      {pageLoadError && (
        <div className="feature-note" role="alert" style={{ marginBottom: 12 }}>
          <span>动态数据读取失败：{pageLoadError}</span>
          <button
            type="button"
            className="win-btn"
            style={{ marginLeft: 10 }}
            onClick={() => void refreshDynamics({ force: true })}
          >
            重试
          </button>
        </div>
      )}
      {/* 1. Dynamic Policy & Manual Evaluation */}
      <div className={styles.splitWorkspace} style={{ marginBottom: 16 }}>
        <section className="panel" data-dynamic-policy-panel="">
          <h2>动态自主发布规则</h2>
          <DynamicPolicyForm
            policy={policy}
            character={sysStatus?.character}
            loadError={policyLoadError}
            onRetry={() => void refreshDynamics({ force: true })}
            onSaved={(next) => {
              setPolicy(next);
              setPolicyLoadError(null);
              void refreshDynamics({ force: true });
            }}
            onDirtyChange={setPolicyDirty}
          />
        </section>

        <section className="panel" data-dynamic-evaluate-panel="">
          <h2>评估并起草动态</h2>
          <p className="hint">
            结合当前角色的近期动态决策材料、可用配图与公开记忆，按需起草动态草稿。
          </p>
          <div className="row-actions" style={{ marginTop: 10 }}>
            <label style={{ flex: "1 1 220px" }}>
              话题或灵感（可选）
              <input
                type="text"
                value={topicInput}
                disabled={busy}
                placeholder="留空则由当前角色自主决定是否起草"
                onChange={(e) => setTopicInput(e.target.value)}
              />
            </label>
            <button
              type="button"
              data-evaluate-dynamics=""
              disabled={busy}
              onClick={() => void handleEvaluate()}
            >
              {busy ? "评估中…" : "评估是否发动态"}
            </button>
            <button
              type="button"
              data-refresh-dynamics=""
              disabled={busy}
              onClick={() => void refreshDynamics({ force: true })}
            >
              刷新列表
            </button>
          </div>
          {evaluateStatus && (
            <p className="hint" role="status" data-evaluate-status="" style={{ marginTop: 8 }}>
              {evaluateStatus}
            </p>
          )}
        </section>
      </div>

      {/* 2. Inline Dynamic Edit Verification */}
      <section className="panel" data-dynamic-edit-verify="" style={{ marginBottom: 16 }}>
        <h2>已发动态原地编辑核对</h2>
        <div className="row-actions" style={{ alignItems: "flex-end" }}>
          <label style={{ flex: "1 1 240px" }}>
            发布请求编号
            <input
              type="text"
              data-dynamic-edit-request-id=""
              value={editRequestIdInput}
              disabled={editApplyBusy}
              placeholder="输入或从聊天卡片跳转的发布请求编号"
              onChange={(e) => {
                setEditRequestIdInput(e.target.value);
                setEditApplyError("");
              }}
            />
          </label>
          <button
            type="button"
            data-apply-dynamic-edit=""
            disabled={
              editApplyBusy ||
              !editRequestIdInput.trim() ||
              editResult?.status === "applied"
            }
            onClick={() => void handleApplyDynamicEdit()}
          >
            {editResult?.status === "pending_verification"
              ? "核对编辑结果"
              : "确认修改原动态"}
          </button>
        </div>
        {editResult?.status === "applied" && (
          <p className="hint" role="status" data-dynamic-edit-status="" style={{ marginTop: 8 }}>
            已核对原动态更新。{editResult.platform_id ? `（动态 ID：${editResult.platform_id}）` : ""}
          </p>
        )}
        {editResult?.status === "pending_verification" && (
          <p className="hint" role="status" data-dynamic-edit-status="" style={{ marginTop: 8 }}>
            结果待核对，请点击「核对编辑结果」确认原动态更新。
          </p>
        )}
        {editApplyError && (
          <p className="hint err" role="alert" style={{ marginTop: 8 }}>
            {editApplyError}
          </p>
        )}
      </section>

      {/* 3. Posts Queue & Review Detail */}
      <section className="panel" data-dynamics-posts="" style={{ marginBottom: 16 }}>
        <div className={styles.queueToolbar}>
          <fieldset data-post-views="" className={styles.queueStatusOptions}>
            <legend>动态草稿与发布记录</legend>
            {(
              [
                ["pending", "待处理"],
                ["history", "历史"],
              ] as const
            ).map(([val, label]) => (
              <label key={val}>
                <input
                  type="radio"
                  name="dynamics-post-view"
                  value={val}
                  checked={postView === val}
                  onChange={() => {
                    setPostView(val);
                    setDetachedPost(null);
                    setSelectedPostId(null);
                    setMemePickerOpen(false);
                    setActionStatus("");
                    setActionError("");
                  }}
                />
                <span>{label}</span>
              </label>
            ))}
          </fieldset>
        </div>

        <div className={styles.reviewLayout}>
          <div data-post-list="" className={styles.queueList}>
            {!loaded ? (
              <p className="hint">正在读取动态列表…</p>
            ) : filteredPosts.length === 0 ? (
              <p className="hint">
                {postView === "history" ? "暂无历史动态记录。" : "暂无待处理动态草稿。"}
              </p>
            ) : (
              filteredPosts.map((post) => {
                const isSelected = post.id === selectedPostId;
                const dirtyMark =
                  draftEdits.has(post.id) &&
                  draftEdits.get(post.id) !== (post.content ?? "");
                return (
                  <button
                    key={post.id}
                    type="button"
                    className={styles.queueRow}
                    data-post-id={String(post.id)}
                    aria-current={isSelected ? "true" : undefined}
                    onClick={() => {
                      setDetachedPost(null);
                      setSelectedPostId(post.id);
                      setMemePickerOpen(false);
                      setActionStatus("");
                      setActionError("");
                    }}
                  >
                    <strong>
                      #{post.id} · {POST_STATUS_LABELS[post.status] || post.status}
                      {dirtyMark ? " · 未保存" : ""}
                    </strong>
                    <span className={styles.cellSub}>
                      {(post.content || "").slice(0, 72) || "（空正文）"}
                    </span>
                    <span className={styles.cellSub}>{formatDateTime(post.created_at)}</span>
                  </button>
                );
              })
            )}
          </div>

          <div data-post-detail="" className={styles.draftEditor}>
            {!activePost ? (
              <p className="hint">{listPlaceholder}</p>
            ) : (
              <>
                <div className={styles.recordMeta}>
                  <strong>动态 #{activePost.id}</strong>
                  <StatusPill
                    label={POST_STATUS_LABELS[activePost.status] || activePost.status}
                    tone={postStatusTone(activePost.status)}
                  />
                  {activePost.character_id && (
                    <span className="hint">角色：{activePost.character_id}</span>
                  )}
                  <span className="hint">{formatDateTime(activePost.created_at)}</span>
                </div>

                {activePost.reason && (
                  <p className="hint" data-post-reason="">
                    起草理由：{activePost.reason}
                  </p>
                )}

                {isDetached && (
                  <p className="hint err" role="status" data-detached-notice="">
                    草稿已移出当前列表，本地修改可复制。
                  </p>
                )}

                {activePost.status === "publish_uncertain" && (
                  <p className="hint err" role="alert" data-publish-uncertain-notice="">
                    发送状态待核对，请核对 B 站动态与发布回执。
                    {activePost.error ? `（${activePost.error}）` : ""}
                  </p>
                )}

                {activePost.error && activePost.status !== "publish_uncertain" && (
                  <p className="hint err" role="alert">
                    {activePost.error}
                  </p>
                )}
                {["duplicate", "retired", "reconsidered"].includes(activePost.status) &&
                  <DraftDispositionNotice channel="dynamics" id={activePost.id} />}

                <label>
                  动态正文
                  <textarea
                    rows={5}
                    data-dynamic-textarea=""
                    value={activeDraftText}
                    readOnly={isDetached || !isSelectedEditable}
                    onChange={(e) => {
                      const val = e.target.value;
                      setDraftEdits((prev) => {
                        const next = new Map(prev);
                        next.set(activePost.id, val);
                        return next;
                      });
                    }}
                  />
                </label>

                <div className="row-actions" style={{ marginTop: 10 }}>
                  {isSelectedEditable && (
                    <>
                      <button
                        type="button"
                        data-save-dynamic-caption=""
                        disabled={busy}
                        onClick={() =>
                          void submitPostReview(
                            activePost,
                            { action: "edit", text: activeDraftText },
                            "动态正文修改已保存。"
                          )
                        }
                      >
                        保存正文修改
                      </button>
                      <button
                        type="button"
                        data-approve-dynamic=""
                        disabled={busy || awaitingChoice || needsMentionReview}
                        onClick={() =>
                          void submitPostReview(
                            activePost,
                            {
                              action: "approve",
                              text: activeDraftText,
                              review_key: activePost.review_key,
                            },
                            "动态已审核通过，可点击发布。"
                          )
                        }
                      >
                        审核通过
                      </button>
                      <button
                        type="button"
                        data-reject-dynamic=""
                        disabled={busy}
                        onClick={() =>
                          void submitPostReview(
                            activePost,
                            { action: "reject" },
                            "动态草稿已拒绝。"
                          )
                        }
                      >
                        拒绝
                      </button>
                    </>
                  )}
                  <button
                    type="button"
                    data-publish-dynamic=""
                    disabled={!canPublish}
                    onClick={() => void handlePublish(activePost)}
                  >
                    发布动态
                  </button>
                  {isDetached && (
                    <button
                      type="button"
                      onClick={() => {
                        setDraftEdits((prev) => {
                          const next = new Map(prev);
                          next.delete(activePost.id);
                          return next;
                        });
                        setDetachedPost(null);
                        setSelectedPostId(null);
                      }}
                    >
                      关闭并放弃本地草稿
                    </button>
                  )}
                </div>

                {!isDetached && ["published", "rejected", "invalidated"].includes(activePost.status) && (
                  <DynamicPublishedActions
                    activePost={activePost}
                    onRefresh={() => refreshDynamics({ force: true })}
                    onEdit={(result) => {
                      setEditRequestIdInput(result.request_id);
                      setEditResult(result);
                    }}
                    onRedraft={(created) => {
                      setPostView("pending");
                      setDetachedPost(null);
                      setSelectedPostId(created.id);
                      setActionStatus(`已复制为新草稿 #${created.id}，审核后可重新发布。`);
                    }}
                  />
                )}

                {actionStatus && (
                  <p className="hint" role="status" style={{ marginTop: 8 }}>
                    {actionStatus}
                  </p>
                )}
                {actionError && (
                  <p className="hint err" role="alert" style={{ marginTop: 8 }}>
                    {actionError}
                  </p>
                )}

                <DynamicPostEvidence
                  activePost={activePost}
                  activeDraftText={activeDraftText}
                  isSelectedEditable={isSelectedEditable}
                  busy={busy}
                  setMemePickerOpen={setMemePickerOpen}
                  submitPostReview={submitPostReview}
                />

                {activePost.continuation && (
                  <div style={{ marginTop: 12 }}>
                    <OperationContinuationCard
                      value={activePost.continuation}
                      channel="dynamics"
                      localId={activePost.id}
                      entityStatus={activePost.status}
                      onRefresh={() => refreshDynamics({ force: true })}
                    />
                  </div>
                )}

                {activePost.receipt != null && (
                  <pre className="code-small" data-dynamic-receipt="" style={{ marginTop: 10 }}>
                    {typeof activePost.receipt === "string"
                      ? activePost.receipt
                      : JSON.stringify(activePost.receipt, null, 2)}
                  </pre>
                )}
              </>
            )}
          </div>
        </div>
      </section>

      <DynamicHistory
        materials={materials}
        materialsLoadError={materialsLoadError}
        decisions={decisions}
        memories={memories}
        memoryErrors={memoryErrors}
        handleToggleMemoryPublic={handleToggleMemoryPublic}
        onRefresh={() => refreshDynamics({ force: true })}
      />

      <MemePickerModal
        open={memePickerOpen}
        selectedAssetId={activePost?.meme_id}
        title="选择动态配图"
        description="从共享表情/插画图库中选择一张图片附带在当前动态草稿中。"
        accept={ACCEPT_ALL_CHANNELS_MEMES}
        onClose={() => setMemePickerOpen(false)}
        onSelect={(assetId) => {
          setMemePickerOpen(false);
          if (!activePost) return;
          void submitPostReview(
            activePost,
            { action: "edit", meme_id: assetId },
            "动态配图已更新。"
          );
        }}
      />
    </section>
  );
}
