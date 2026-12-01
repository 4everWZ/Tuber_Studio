import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { apiGet, apiPost, apiPut } from "@/shared/api/client";
import { useUnsavedGuard } from "@/shared/hooks/useUnsavedGuard";
import { display } from "@/shared/lib/display";
import { getDisplayTimezoneLabel, useDisplayTimezone } from "@/shared/lib/displayTimezone";
import { emitNotice, errorMessage } from "@/shared/lib/errors";
import { formatTimestamp } from "@/shared/lib/formatters";
import styles from "./OverviewPage.module.css";
import {
  buildRetentionRequest,
  type RetentionCleanupResponse,
  type RetentionPolicyResponse,
  type RetentionPreviewResponse,
} from "./types";

const PREVIEW_COUNT_LABELS: Record<string, string> = {
  context_windows: "上下文窗口",
  grounded_memory: "来源检索索引",
  conversations: "对话记录",
  jobs: "直播任务",
  events: "直播事件",
  sessions: "直播会话",
  dynamic_memory_summaries: "运营记忆摘要",
  operator_chat_turns: "控制台对话记录",
  context_history_audit: "上下文历史审计",
  session_summaries: "会话摘要字段",
};

const PRESERVED_CATEGORY_LABELS: Record<string, string> = {
  comments: "公开评论",
  drafts: "审核草稿",
  publish_attempts: "发送回执",
  characters: "角色设定",
  users: "观众资料",
  relations: "关系记录",
  dynamic_posts: "公开动态",
  dynamic_decisions: "动态决策",
  dm_inbox: "私信收件箱",
  dm_drafts: "私信草稿",
  dm_attempts: "私信回执",
  relation_events: "关系事件",
  account_relations: "账号关系",
  account_relation_events: "账号关系事件",
  account_writes: "账号写入记录",
  operation_write_bindings: "来源绑定",
  operation_write_retries: "发送重试记录",
  operation_revision_tickets: "修订工单",
  operation_write_resolutions: "回执核对记录",
  operation_claims: "任务租约",
  browsing_intents: "运营意图",
  browsing_events: "运营事件",
  browsing_cursors: "评论游标",
};

interface RetentionLastResultData {
  cutoff?: string | null;
  counts?: Record<string, number> | null;
  cleared_fields?: Record<string, number> | null;
  preserved?: string[] | null;
  completed_at?: number | string | null;
  manual?: boolean | null;
}

function asRetentionLastResult(raw: unknown): RetentionLastResultData | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  return raw as RetentionLastResultData;
}

function formatRetentionCountsSummary(counts?: Record<string, number> | null): string {
  if (!counts || typeof counts !== "object") return "无到期记录";
  const entries = Object.entries(counts).filter(([, count]) => typeof count === "number");
  if (entries.length === 0) return "无到期记录";
  const total = entries.reduce((sum, [, count]) => sum + count, 0);
  const details = entries
    .map(([key, count]) => `${PREVIEW_COUNT_LABELS[key] || key} ${count} 条`)
    .join("、");
  return `共 ${total} 条（${details}）`;
}

function formatPreservedCategories(preserved?: string[] | null): string {
  if (!Array.isArray(preserved) || preserved.length === 0) return "原始评论、私信与审核草稿";
  return preserved.map((key) => PRESERVED_CATEGORY_LABELS[key] || key).join("、");
}

interface ActivePreviewState {
  signature: string;
  cutoff: string;
  counts: Record<string, number>;
}

export function RetentionPanel({ className }: { className?: string }) {
  const displayTimezone = useDisplayTimezone();
  const tzLabel = getDisplayTimezoneLabel(displayTimezone);
  const [policy, setPolicy] = useState<RetentionPolicyResponse | null>(null);
  const [daysInput, setDaysInput] = useState("");
  const [neverClean, setNeverClean] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [pendingKind, setPendingKind] = useState<"save" | "preview" | "cleanup" | null>(null);
  const [policyState, setPolicyState] = useState<{ text: string; error: boolean }>({
    text: "正在读取服务留存策略…",
    error: false,
  });

  const [beforeDate, setBeforeDate] = useState("");
  const [preview, setPreview] = useState<ActivePreviewState | null>(null);
  const [confirmed, setConfirmed] = useState(false);
  const [cleanupState, setCleanupState] = useState<{ text: string; error: boolean }>({
    text: "",
    error: false,
  });

  const dirtyRef = useRef(dirty);
  const pendingRef = useRef(pendingKind);
  const beforeDateRef = useRef(beforeDate);
  const policyRef = useRef(policy);
  dirtyRef.current = dirty;
  pendingRef.current = pendingKind;
  beforeDateRef.current = beforeDate;
  policyRef.current = policy;

  useUnsavedGuard("retention-panel", dirty);

  const loadRetention = useCallback(async () => {
    try {
      const next = await apiGet<"/api/v1/system/retention", RetentionPolicyResponse>(
        "/api/v1/system/retention"
      );
      policyRef.current = next;
      setPolicy(next);
      if (!dirtyRef.current) {
        const isNever = next.days == null;
        setNeverClean(isNever);
        setDaysInput(isNever ? "" : String(next.days));
      }
      setPolicyState({
        text: dirtyRef.current ? "有未保存修改，请保存后预览。" : "显示服务已保存策略。",
        error: false,
      });
    } catch (error) {
      setPolicyState({ text: `留存策略读取失败：${errorMessage(error)}`, error: true });
    }
  }, []);

  useEffect(() => {
    void loadRetention();
  }, [loadRetention]);

  function invalidatePreview(message = "请先预览待清理范围，再明确确认。", isError = false) {
    setPreview(null);
    setConfirmed(false);
    setCleanupState({ text: message, error: isError });
  }

  async function runRetentionAction(
    kind: "save" | "preview" | "cleanup",
    action: () => Promise<void>
  ) {
    if (pendingRef.current) return;
    pendingRef.current = kind;
    setPendingKind(kind);
    try {
      await action();
    } catch (error) {
      const msg = errorMessage(error);
      if (kind !== "save") {
        invalidatePreview(`${msg} 请重新预览后再清理。`, true);
      } else {
        setPolicyState({ text: `策略保存失败：${msg}`, error: true });
      }
      emitNotice(msg, true);
    } finally {
      pendingRef.current = null;
      setPendingKind(null);
    }
  }

  async function handleSavePolicy(event: FormEvent) {
    event.preventDefault();
    await runRetentionAction("save", async () => {
      const days = neverClean ? null : Number(daysInput);
      await apiPut<"/api/v1/system/retention", RetentionPolicyResponse, { days: number | null }>(
        "/api/v1/system/retention",
        { body: { days } }
      );
      dirtyRef.current = false;
      setDirty(false);
      await loadRetention();
      emitNotice("留存策略已保存。");
    });
  }

  async function handlePreviewClick() {
    await runRetentionAction("preview", async () => {
      const payload = buildRetentionRequest(policyRef.current, dirtyRef.current, beforeDateRef.current);
      const signature = JSON.stringify(payload);
      invalidatePreview("正在统计待清理记录；尚未删除…", false);
      const result = await apiPost<
        "/api/v1/system/retention/preview",
        RetentionPreviewResponse,
        { before?: string }
      >("/api/v1/system/retention/preview", { body: payload });

      const currentSig = JSON.stringify(
        buildRetentionRequest(policyRef.current, dirtyRef.current, beforeDateRef.current)
      );
      if (currentSig !== signature) return;
      if (result.cutoff == null) {
        throw new Error("服务未返回清理截止时间，请指定日期后重新预览。");
      }
      setPreview({
        signature,
        cutoff: result.cutoff,
        counts: result.counts || {},
      });
      setCleanupState({ text: "预览完成，尚未删除。请核对数量和范围后确认。", error: false });
    });
  }

  async function handleCleanupClick() {
    await runRetentionAction("cleanup", async () => {
      const currentSig = JSON.stringify(
        buildRetentionRequest(policyRef.current, dirtyRef.current, beforeDateRef.current)
      );
      if (!preview || !confirmed || currentSig !== preview.signature) {
        throw new Error("请先预览当前范围并明确确认清理。");
      }
      const result = await apiPost<
        "/api/v1/system/retention/cleanup",
        RetentionCleanupResponse,
        { before: string; confirm: boolean }
      >("/api/v1/system/retention/cleanup", {
        body: { before: preview.cutoff, confirm: true },
      });
      invalidatePreview(`清理已完成：${formatRetentionCountsSummary(result.counts)}`, false);
      await loadRetention();
    });
  }

  const loaded = Boolean(policy);
  const busy = pendingKind !== null;
  const lastResult = asRetentionLastResult(policy?.last_result);
  const lastCompleteUtcDay = (() => {
    const d = new Date();
    d.setUTCDate(d.getUTCDate() - 1);
    return d.toISOString().slice(0, 10);
  })();

  return (
    <article
      className={["win-group-box", className].filter(Boolean).join(" ")}
      id="retention-panel"
    >
      <div className="panel-heading">
        <div className="win-group-title" style={{ margin: 0 }}>
          对话与流水数据留存策略
        </div>
        <span className="hint">按已配置策略自动在后台执行</span>
      </div>

      <form id="retention-form" style={{ marginTop: 10 }} onSubmit={(event) => void handleSavePolicy(event)}>
        <div className="retention-policy win-checks-bar">
          <label>
            保留天数
            <input
              id="retention-days"
              className={styles.retentionDaysInput}
              type="number"
              min={1}
              max={36500}
              step={1}
              placeholder={neverClean ? "未启用" : "30"}
              required={!neverClean}
              disabled={!loaded || busy || neverClean}
              value={daysInput}
              onChange={(event) => {
                dirtyRef.current = true;
                setDirty(true);
                setDaysInput(event.target.value);
              }}
            />
          </label>
          <label className="check-field">
            <input
              id="retention-never"
              type="checkbox"
              disabled={!loaded || busy}
              checked={neverClean}
              onChange={(event) => {
                const checked = event.target.checked;
                dirtyRef.current = true;
                setDirty(true);
                setNeverClean(checked);
                if (!checked && !daysInput.trim()) {
                  setDaysInput("30");
                }
              }}
            />
            {" 永不自动清理历史数据"}
          </label>
          <button
            id="retention-save"
            type="submit"
            className="win-btn"
            disabled={!loaded || busy || !dirty}
            aria-busy={pendingKind === "save" ? "true" : undefined}
          >
            保存留存策略
          </button>
        </div>
        <p
          id="retention-policy-state"
          className={policyState.error ? "hint error-text" : "hint"}
          role="status"
        >
          {policyState.text}
        </p>
      </form>

      <dl id="retention-status" className="description-list" style={{ marginTop: 10 }}>
        {policy && (
          <>
            <dt>已保存策略</dt>
            <dd>{policy.days == null ? "永不自动清理" : `保留 ${policy.days} 天`}</dd>
            <dt>自动清理</dt>
            <dd>{policy.enabled ? "已启用" : "已关闭"}</dd>
            <dt>最近执行（{tzLabel}）</dt>
            <dd>{formatTimestamp(policy.last_run, { includeSeconds: true, timeZone: displayTimezone })}</dd>
            <dt>下次执行（{tzLabel}）</dt>
            <dd>{formatTimestamp(policy.next_run, { includeSeconds: true, timeZone: displayTimezone })}</dd>
          </>
        )}
      </dl>

      {lastResult && (
        <div className="win-subgroup-box" style={{ marginTop: 12 }}>
          <div className="win-subgroup-title">最近一次清理结果</div>
          <dl id="retention-last-result" className="description-list" style={{ marginTop: 6 }}>
            <dt>截止时间（{tzLabel}）</dt>
            <dd>{formatTimestamp(lastResult.cutoff, { includeSeconds: true, timeZone: displayTimezone })}</dd>
            {lastResult.completed_at != null && (
              <>
                <dt>完成时间（{tzLabel}）</dt>
                <dd>{formatTimestamp(lastResult.completed_at, { includeSeconds: true, timeZone: displayTimezone })}</dd>
              </>
            )}
            <dt>清理条目分类计数</dt>
            <dd>{formatRetentionCountsSummary(lastResult.counts)}</dd>
            <dt>保留类别</dt>
            <dd>{formatPreservedCategories(lastResult.preserved)}</dd>
          </dl>
        </div>
      )}

      <div className="win-subgroup-box" style={{ marginTop: 16 }}>
        <div className="win-subgroup-title">手动预览与安全清理</div>
        <p className="hint">
          清理会永久删除到期的对话上下文、检索索引与直播记录。原始评论、私信与审核草稿予以保留。
        </p>
        <div className="actions" style={{ marginTop: 8 }}>
          <label className={styles.inlineField}>
            截止日期（可选）
            <input
              id="retention-before"
              type="date"
              max={lastCompleteUtcDay}
              aria-describedby="retention-date-help"
              disabled={!loaded || busy}
              value={beforeDate}
              onChange={(event) => {
                beforeDateRef.current = event.target.value;
                setBeforeDate(event.target.value);
                invalidatePreview();
              }}
            />
          </label>
          <button
            id="retention-preview"
            type="button"
            className="win-btn"
            disabled={!loaded || busy || dirty}
            aria-busy={pendingKind === "preview" ? "true" : undefined}
            onClick={() => void handlePreviewClick()}
          >
            预览待清理范围
          </button>
        </div>
        <p id="retention-date-help" className="hint" />

        <div id="retention-preview-panel" className={styles.retentionPreview} hidden={!preview}>
          <p id="retention-preview-cutoff" className="hint">
            {preview
              ? `删除时间早于 ${formatTimestamp(preview.cutoff, { includeSeconds: true, timeZone: displayTimezone })}（UTC ${preview.cutoff}，边界不包含）的适用记录。`
              : ""}
          </p>
          <dl id="retention-preview-counts" className="description-list">
            {preview &&
              Object.entries(preview.counts).map(([key, count]) => (
                <div key={key} style={{ display: "contents" }}>
                  <dt>{PREVIEW_COUNT_LABELS[key] || key}</dt>
                  <dd>{display(count)}</dd>
                </div>
              ))}
          </dl>
          <label className="check-field" style={{ marginTop: 8 }}>
            <input
              id="retention-confirm"
              type="checkbox"
              disabled={busy || !preview}
              checked={confirmed}
              onChange={(event) => setConfirmed(event.target.checked)}
            />
            {" 我已核对以上清理范围与数量，确认永久执行清理"}
          </label>
          <button
            id="retention-cleanup"
            className="danger win-btn"
            type="button"
            style={{ marginTop: 8 }}
            disabled={busy || !preview || !confirmed}
            aria-busy={pendingKind === "cleanup" ? "true" : undefined}
            onClick={() => void handleCleanupClick()}
          >
            确认清理预览记录
          </button>
        </div>
        <p
          id="retention-cleanup-state"
          className={cleanupState.error ? "hint error-text" : "hint"}
          role="status"
        >
          {cleanupState.text}
        </p>
      </div>
    </article>
  );
}
