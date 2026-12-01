import { useEffect, useSyncExternalStore } from "react";
import { apiGet, apiPost, isAbortError } from "@/shared/api/client";
import { errorMessage, safeMessage, subscribeWorkspaceIssues } from "@/shared/lib/errors";
import type { DiscoveryRecordsResponse, IssueRecordItem } from "./types";

const ABORT_MESSAGE_RE =
  /^(?:signal is aborted(?: without reason)?|the user aborted a request\.?|the operation was aborted\.?|bodystreambuffer was aborted|fetch is aborted|aborterror(?:\s*:.*)?)$/i;

const PYDANTIC_VALIDATION_RE = /(\d+)\s+validation errors?\s+for\s+([A-Za-z0-9_]+)\b/i;
const PYDANTIC_DOC_LINK_RE = /\s*For further information visit https?:\/\/errors\.pydantic\.dev\/\S+/gi;
const FINISH_REASON_RE = /finish_reason\s*=\s*([A-Za-z0-9_-]+)/i;
const TOKEN_LIMIT_RE = /(\d+)\s*tokens?/i;
const TOKEN_KV_RE = /完成\s*tokens?\s*=\s*(\d+)/i;

const SCHEMA_LABELS: Record<string, string> = {
  ResponseDecision: "回应决策结构",
  ContentDecision: "内容决策结构",
  VideoEngagementDecision: "视频互动决策结构",
  CandidateBatchPlan: "候选视频批计划",
  ConversationReply: "私信回复结构",
  OutreachAssessment: "私信跟进评估",
  CloseoutEditorial: "定时收尾文案",
};

export interface FormattedIssueDiagnostic {
  summary: string;
  detail?: string;
}

/** Format raw backend validation traces and finish_reason debug strings into concise Chinese summaries. */
export function formatIssueDiagnostic(rawMessage: unknown): FormattedIssueDiagnostic {
  const sanitized = safeMessage(rawMessage).trim();
  if (!sanitized) return { summary: "" };

  const validationMatch = PYDANTIC_VALIDATION_RE.exec(sanitized);
  if (validationMatch) {
    const count = validationMatch[1];
    const modelName = validationMatch[2];
    const modelLabel = SCHEMA_LABELS[modelName] || modelName;
    const cues: string[] = [];
    if (/String should have at most/i.test(sanitized)) cues.push("字段长度超出限制");
    if (/String should have at least/i.test(sanitized)) cues.push("字段内容过短");
    if (/Field required/i.test(sanitized)) cues.push("缺少必填字段");
    if (/Input should be/i.test(sanitized)) cues.push("字段格式或类型不符");
    if (/Extra inputs are not permitted/i.test(sanitized)) cues.push("包含未允许的多余字段");
    const cueText = cues.length > 0 ? `：${[...new Set(cues)].join("、")}` : "";
    const cleanedDetail = sanitized.replace(PYDANTIC_DOC_LINK_RE, "").trim();
    return {
      summary: `模型输出结构校验未通过（${modelLabel}，共 ${count} 项${cueText}），已保留原始诊断记录`,
      detail: cleanedDetail || undefined,
    };
  }

  const finishMatch = FINISH_REASON_RE.exec(sanitized);
  if (finishMatch) {
    const reason = finishMatch[1].toLowerCase();
    const tokenMatch = TOKEN_LIMIT_RE.exec(sanitized) || TOKEN_KV_RE.exec(sanitized);
    const tokenHint = tokenMatch ? `（约 ${tokenMatch[1]} tokens）` : "";
    if (reason === "length") {
      return {
        summary: `模型回复因达到单次输出上限而被截断${tokenHint}，可在「设置 → 推理与任务」调高输出上限`,
        detail: sanitized,
      };
    }
    if (reason === "content_filter" || reason === "safety") {
      return {
        summary: "模型回复触发内容安全过滤而中断，建议人工核对当前上下文",
        detail: sanitized,
      };
    }
    if (reason !== "stop") {
      return {
        summary: `模型回复未正常结束（中断原因：${finishMatch[1]}）`,
        detail: sanitized,
      };
    }
  }

  return { summary: sanitized };
}

export function isAbortMessage(message: unknown): boolean {
  if (typeof message !== "string") return false;
  return ABORT_MESSAGE_RE.test(message.trim());
}

export interface UnifiedIssueEntry {
  key: string;
  severity: "warning" | "error";
  unread: number;
  text: string;
  detail?: string;
  time: number;
  href: string | null;
  observation?: {
    id: string;
    updated_at: number;
    occurrences: number;
  };
}

interface IssueStoreSnapshot {
  entries: UnifiedIssueEntry[];
  loading: boolean;
  error: string | null;
  records: DiscoveryRecordsResponse | null;
}

const MAX_LOCAL_ISSUES = 50;
const LOCAL_ISSUES_STORAGE_KEY = "aqua.localIssues";
export const ISSUE_UNREAD_SYNC_EVENT = "aqua:issue-unread-sync";

class IssueLogStoreImpl {
  private localEntries = new Map<string, UnifiedIssueEntry>();
  private remoteEntries: UnifiedIssueEntry[] = [];
  private records: DiscoveryRecordsResponse | null = null;
  private loading = false;
  private error: string | null = null;
  private requestSeq = 0;
  private refreshAbortController: AbortController | null = null;
  private listeners = new Set<() => void>();
  private snapshot: IssueStoreSnapshot = {
    entries: [],
    loading: false,
    error: null,
    records: null,
  };
  private unsubWorkspaceIssue: (() => void) | null = null;

  constructor() {
    this.restoreLocalEntries();
    this.rebuildSnapshot();
    this.ensureSubscription();
  }

  private restoreLocalEntries(): void {
    if (typeof sessionStorage === "undefined") return;
    try {
      const raw = sessionStorage.getItem(LOCAL_ISSUES_STORAGE_KEY);
      if (!raw) return;
      const parsed = JSON.parse(raw);
      if (!Array.isArray(parsed)) return;
      for (const item of parsed) {
        if (
          item &&
          typeof item === "object" &&
          typeof item.key === "string" &&
          typeof item.text === "string" &&
          typeof item.time === "number"
        ) {
          const mapKey = item.key.startsWith("local:") ? item.key.slice(6) : item.key;
          this.localEntries.set(mapKey, {
            key: `local:${mapKey}`,
            severity: item.severity === "warning" ? "warning" : "error",
            unread: typeof item.unread === "number" ? item.unread : 1,
            text: item.text,
            detail: typeof item.detail === "string" ? item.detail : undefined,
            time: item.time,
            href: typeof item.href === "string" ? item.href : null,
          });
        }
      }
    } catch {
      // Ignore corrupt or restricted sessionStorage state.
    }
  }

  private persistLocalEntries(): void {
    if (typeof sessionStorage === "undefined") return;
    try {
      const items = [...this.localEntries.values()];
      if (items.length === 0) {
        sessionStorage.removeItem(LOCAL_ISSUES_STORAGE_KEY);
      } else {
        sessionStorage.setItem(LOCAL_ISSUES_STORAGE_KEY, JSON.stringify(items));
      }
    } catch {
      // Ignore storage quota or restricted-mode errors.
    }
  }

  private emitUnreadSync(): void {
    if (typeof window === "undefined") return;
    const localUnreadCount = [...this.localEntries.values()].filter((item) => item.unread > 0).length;
    const remoteUnreadCount =
      this.records !== null
        ? this.remoteEntries.filter((item) => item.unread > 0).length
        : null;
    window.dispatchEvent(
      new CustomEvent(ISSUE_UNREAD_SYNC_EVENT, {
        detail: {
          localUnreadCount,
          remoteUnreadCount,
          unreadCount: localUnreadCount + (remoteUnreadCount ?? 0),
        },
      })
    );
  }

  private ensureSubscription(): void {
    if (this.unsubWorkspaceIssue) return;
    this.unsubWorkspaceIssue = subscribeWorkspaceIssues((payload) => {
      const href = payload.source || (typeof window !== "undefined" ? window.location.hash || "#automation" : "#automation");
      this.recordLocal(payload.message, href);
    });
  }

  private rebuildSnapshot(): void {
    const merged = [...this.localEntries.values(), ...this.remoteEntries].sort(
      (a, b) => b.time - a.time
    );
    this.snapshot = {
      entries: merged,
      loading: this.loading,
      error: this.error,
      records: this.records,
    };
  }

  private notify(): void {
    this.rebuildSnapshot();
    this.emitUnreadSync();
    for (const listener of this.listeners) {
      listener();
    }
  }

  subscribe = (listener: () => void): (() => void) => {
    this.ensureSubscription();
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };

  getSnapshot = (): IssueStoreSnapshot => this.snapshot;

  unreadCount(): number {
    return this.snapshot.entries.filter((item) => item.unread > 0).length;
  }

  recordLocal(message: string, href = "#automation"): void {
    const raw = safeMessage(message);
    if (!raw || isAbortMessage(raw)) return;
    const formatted = formatIssueDiagnostic(raw);
    const text = formatted.summary;
    if (!text) return;
    const key = JSON.stringify([text, href]);
    const existing = this.localEntries.get(key);
    if (existing && existing.unread > 0) return;
    this.localEntries.set(key, {
      key: `local:${key}`,
      severity: "error",
      unread: 1,
      text,
      detail: formatted.detail,
      time: Date.now() / 1000,
      href,
    });
    if (this.localEntries.size > MAX_LOCAL_ISSUES) {
      const oldestKey = this.localEntries.keys().next().value;
      if (oldestKey !== undefined) {
        this.localEntries.delete(oldestKey);
      }
    }
    this.persistLocalEntries();
    this.notify();
  }

  acknowledgeLocal(key: string): void {
    const mapKey = key.startsWith("local:") ? key.slice(6) : key;
    const existing = this.localEntries.get(mapKey);
    if (!existing || existing.unread === 0) return;
    this.localEntries.set(mapKey, { ...existing, unread: 0 });
    this.persistLocalEntries();
    this.notify();
  }

  private mapRemoteIssue(item: IssueRecordItem): UnifiedIssueEntry {
    const severity =
      item.severity || (["retry_wait", "recovered"].includes(item.status || "") ? "warning" : "error");
    const unread = item.unread_occurrences ?? item.occurrences ?? 1;
    const totalOccurrences = item.total_occurrences ?? item.occurrences ?? 1;
    const formatted = formatIssueDiagnostic(item.error);
    const text = `${severity === "warning" ? "告警" : "错误"} · ${item.bvid ? `${item.bvid} · ` : ""}${formatted.summary}${(item.occurrences ?? 1) > 1 ? `（记录 ${item.occurrences} 次）` : ""}`;
    const href =
      item.href ||
      (item.round_id ? `#automation/round/${item.round_id}${item.bvid ? `/${item.id}` : ""}` : null);
    return {
      key: `remote:${item.id}:${item.updated_at}:${totalOccurrences}`,
      severity,
      unread,
      text,
      detail: formatted.detail,
      time: item.updated_at,
      href,
      observation: item.id
        ? {
            id: item.id,
            updated_at: item.updated_at,
            occurrences: totalOccurrences,
          }
        : undefined,
    };
  }

  applyRecords(data: DiscoveryRecordsResponse): void {
    this.records = data;
    const raw = (data.issue_history?.length ? data.issue_history : data.issues) || [];
    this.remoteEntries = raw.map((item) => this.mapRemoteIssue(item));
    this.error = null;
    this.notify();
  }

  async refresh(options?: { signal?: AbortSignal }): Promise<DiscoveryRecordsResponse | null> {
    this.refreshAbortController?.abort();
    const controller = new AbortController();
    this.refreshAbortController = controller;
    const externalSignal = options?.signal;
    const onExternalAbort = () => controller.abort();
    if (externalSignal) {
      if (externalSignal.aborted) {
        controller.abort();
      } else {
        externalSignal.addEventListener("abort", onExternalAbort, { once: true });
      }
    }

    const current = ++this.requestSeq;
    this.loading = true;
    this.notify();
    try {
      const data = await apiGet<"/api/v1/operations/discovery/records", DiscoveryRecordsResponse>(
        "/api/v1/operations/discovery/records",
        { signal: controller.signal }
      );
      if (current !== this.requestSeq || controller.signal.aborted) return null;
      this.loading = false;
      this.applyRecords(data);
      return data;
    } catch (err) {
      if (current !== this.requestSeq) return null;
      this.loading = false;
      if (controller.signal.aborted || isAbortError(err)) {
        this.notify();
        return null;
      }
      this.error = errorMessage(err);
      this.recordLocal(this.error, "#issues");
      this.notify();
      return null;
    } finally {
      externalSignal?.removeEventListener("abort", onExternalAbort);
      if (this.refreshAbortController === controller) {
        this.refreshAbortController = null;
      }
    }
  }

  async acknowledgeOne(observation: { id: string; updated_at: number; occurrences: number }): Promise<void> {
    ++this.requestSeq;
    const data = await apiPost<
      "/api/v1/operations/issues/acknowledge",
      DiscoveryRecordsResponse,
      Array<{ id: string; updated_at: number; occurrences: number }>
    >("/api/v1/operations/issues/acknowledge", {
      body: [observation],
    });
    ++this.requestSeq;
    this.applyRecords(data);
  }

  async clearAll(): Promise<void> {
    ++this.requestSeq;
    const acknowledgedLocalKeys = new Set(this.localEntries.keys());
    const data = await apiPost<
      "/api/v1/operations/issues/clear",
      DiscoveryRecordsResponse & { records?: DiscoveryRecordsResponse },
      never
    >("/api/v1/operations/issues/clear");
    ++this.requestSeq;
    for (const key of acknowledgedLocalKeys) {
      this.localEntries.delete(key);
    }
    this.persistLocalEntries();
    this.applyRecords(data.records || data);
  }

  reset(): void {
    this.refreshAbortController?.abort();
    this.refreshAbortController = null;
    this.localEntries.clear();
    this.remoteEntries = [];
    this.records = null;
    this.loading = false;
    this.error = null;
    this.requestSeq = 0;
    this.persistLocalEntries();
    this.notify();
  }
}

export const issueLogStore = new IssueLogStoreImpl();

const stableRefresh = () => issueLogStore.refresh();
const stableAcknowledgeOne = (obs: { id: string; updated_at: number; occurrences: number }) =>
  issueLogStore.acknowledgeOne(obs);
const stableAcknowledgeLocal = (key: string) => issueLogStore.acknowledgeLocal(key);
const stableClearAll = () => issueLogStore.clearAll();
const stableRecordLocal = (message: string, href?: string) =>
  issueLogStore.recordLocal(message, href);

export function useIssueLog() {
  const state = useSyncExternalStore(
    issueLogStore.subscribe,
    issueLogStore.getSnapshot,
    issueLogStore.getSnapshot
  );

  useEffect(() => {
    // Ensure subscription stays active while mounted
  }, []);

  return {
    ...state,
    unreadCount: state.entries.filter((item) => item.unread > 0).length,
    refresh: stableRefresh,
    acknowledgeOne: stableAcknowledgeOne,
    acknowledgeLocal: stableAcknowledgeLocal,
    clearAll: stableClearAll,
    recordLocal: stableRecordLocal,
  };
}
