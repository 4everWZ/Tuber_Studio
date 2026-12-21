import { useEffect, useMemo, useState } from "react";
import { ApiError, apiRequest } from "@/shared/api/client";
import { errorMessage } from "@/shared/lib/errors";
import { scheduleEndLabel } from "@/shared/operations/schedule";
import { dispatchControlSync } from "@/shared/ui/SessionOverrideBanner";
import { StatusPill } from "@/shared/ui/StatusPill";
import { calmChatMessage, dispatchAutomationSync } from "./types";

export type ControlScope = "session" | "persistent" | "schedule";

export interface ControlDiffItem {
  op_id: string;
  domain: string;
  target: string;
  title?: string;
  kind?: string;
  risk_tier?: string;
  allowed_scopes?: ControlScope[];
  before?: unknown;
  after?: unknown;
  reversible?: boolean;
  description?: string;
}

export interface BlockedT2Item {
  op_id?: string;
  domain?: string;
  target: string;
  title?: string;
  risk_tier?: string;
  settings_href?: string;
  reason?: string;
}

export interface ControlCardState {
  type: "control_receipt" | "control_confirmation" | "control_t2_blocked" | "control_t2_confirmation";
  data: Record<string, unknown>;
}

export interface ControlBatchCardProps {
  requestId: string;
  type: "control_receipt" | "control_confirmation" | "control_t2_blocked" | "control_t2_confirmation";
  initial: Record<string, unknown>;
  onUpdated?: () => void;
}

const SCOPE_LABELS: Record<string, string> = {
  session: "仅本次有效",
  schedule: "仅本次排班有效",
  persistent: "永久设置",
};

const HREF_LABELS: Record<string, string> = {
  "#settings": "打开设置",
  "#automation": "打开运营设置",
  "#accounts": "打开账号与权限",
};

function scopeLabel(scope: unknown): string {
  if (typeof scope !== "string" || !scope) return "仅本次有效";
  return SCOPE_LABELS[scope] || scope;
}

function safeSettingsHref(href: unknown): string {
  if (typeof href !== "string") return "#settings";
  const trimmed = href.trim();
  if (trimmed.startsWith("#")) return trimmed;
  return "#settings";
}

function settingsLinkText(href: string): string {
  return HREF_LABELS[href] || "前往设置";
}

const WEEKDAY_NAMES = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];

const FIELD_LABELS: Record<string, string> = {
  kind: "类型",
  label: "名称",
  start_local: "开始时间",
  end_local: "结束时间",
  start_time: "开始时间",
  end_time: "结束时间",
  duration_minutes: "时长(分钟)",
  weekdays: "星期",
  timezone: "时区",
  scope_discovery: "主动探索",
  scope_inbox: "消息响应",
  session_override: "时段覆盖",
  pipelines: "管道",
  discovery_enabled: "主动探索",
  inbox_enabled: "消息响应",
  quotas: "配额",
  max_per_hour: "每小时上限",
  max_per_day: "每日上限",
  direct_quota_reserve: "直接互动预留",
  scene: "场景",
  oc_variant: "形象版本",
  obs_layout: "画布布局",
  music: "点歌",
  enabled: "开关",
};

function formatWeekdays(obj: Record<string, unknown>): string {
  if (Array.isArray(obj.weekday_labels) && obj.weekday_labels.length > 0) {
    return obj.weekday_labels.map(String).join("、");
  }
  if (Array.isArray(obj.weekdays) && obj.weekdays.length > 0) {
    const names = obj.weekdays
      .map((d) => (typeof d === "number" && d >= 0 && d < 7 ? WEEKDAY_NAMES[d] : String(d)))
      .filter(Boolean);
    if (names.length > 0) return names.join("、");
  }
  return "每天";
}

function formatPlainObject(obj: Record<string, unknown>): string {
  const entries = Object.entries(obj).filter(([, v]) => v !== undefined && v !== null);
  if (entries.length === 0) return "（空）";
  return entries
    .map(([key, val]) => `${FIELD_LABELS[key] || key}: ${formatDiffValue(val)}`)
    .join("；");
}

function formatScheduleSummary(obj: Record<string, unknown>): string {
  const label = typeof obj.label === "string" ? obj.label.trim() : "";
  const kind = typeof obj.kind === "string" ? obj.kind : "";
  const startLocal =
    typeof obj.start_local_display === "string"
      ? obj.start_local_display
      : typeof obj.start_local === "string"
        ? obj.start_local
        : "";
  const endLocal =
    typeof obj.end_local_display === "string"
      ? obj.end_local_display
      : typeof obj.end_local === "string"
        ? obj.end_local
        : "";
  let timeSummary = "";
  if (kind === "daily_window" || (typeof obj.start_time === "string" && typeof obj.end_time === "string")) {
    timeSummary = `${formatWeekdays(obj)} ${String(obj.start_time)}–${String(obj.end_time)}`;
  } else if (startLocal && endLocal) {
    timeSummary = `${startLocal} 至 ${endLocal}`;
  } else if (typeof obj.duration_minutes === "number") {
    timeSummary = `持续 ${obj.duration_minutes} 分钟`;
  }

  let scopeSummary = "";
  if (typeof obj.scope_inbox === "boolean" || typeof obj.scope_discovery === "boolean") {
    const inb = Boolean(obj.scope_inbox);
    const disc = Boolean(obj.scope_discovery);
    if (inb && !disc) scopeSummary = "仅私信";
    else if (!inb && disc) scopeSummary = "仅主动探索";
    else if (inb && disc) scopeSummary = "主动探索 + 私信";
    else scopeSummary = "无活跃管道";
  }

  const overrideObj =
    obj.session_override && typeof obj.session_override === "object" && !Array.isArray(obj.session_override)
      ? (obj.session_override as Record<string, unknown>)
      : null;
  const overrideSummary =
    overrideObj && Object.keys(overrideObj).length > 0 ? `覆盖：${formatPlainObject(overrideObj)}` : "";

  const tzSummary = typeof obj.timezone === "string" && obj.timezone ? obj.timezone : "";
  const endSummary = typeof obj.stop_on_end === "boolean" ? `到期后${scheduleEndLabel(obj.stop_on_end)}` : "";
  const parts = [label, timeSummary, scopeSummary, overrideSummary, endSummary, tzSummary].filter(Boolean);
  return parts.length > 0 ? parts.join(" · ") : "定时排班计划";
}

function formatHealthSummary(obj: Record<string, unknown>): string {
  const model = (obj.model && typeof obj.model === "object" ? obj.model : {}) as Record<string, unknown>;
  const gateway = (obj.gateway && typeof obj.gateway === "object" ? obj.gateway : {}) as Record<string, unknown>;
  const ops = (obj.operations && typeof obj.operations === "object" ? obj.operations : {}) as Record<string, unknown>;
  const quotas = (
    ops.quotas && typeof ops.quotas === "object"
      ? ops.quotas
      : obj.quotas && typeof obj.quotas === "object"
        ? obj.quotas
        : {}
  ) as Record<string, unknown>;
  const parts: string[] = [];
  const chatM = model.chat_model || model.active_model;
  const bgM = model.background_model || model.responses_model;
  if (chatM || bgM) {
    parts.push(`模型 ${String(chatM || "未配置")}/${String(bgM || "未配置")}`);
  }
  const gwText = gateway.connected ? "网关正常" : "网关未连接";
  parts.push(
    typeof gateway.latency_ms === "number" ? `${gwText} (${gateway.latency_ms} ms)` : gwText
  );
  if (quotas.max_per_hour !== undefined || quotas.max_per_day !== undefined) {
    const hrLim = quotas.max_per_hour === 0 ? "不限" : String(quotas.max_per_hour ?? "-");
    const dayLim = quotas.max_per_day === 0 ? "不限" : String(quotas.max_per_day ?? "-");
    parts.push(`配额 ${String(quotas.used_per_hour ?? 0)}/${hrLim} 小时 · ${String(quotas.used_per_day ?? 0)}/${dayLim} 日`);
  }
  return parts.join(" · ") || "系统健康摘要";
}

function formatDiffValue(value: unknown): string {
  if (value === true) return "开启";
  if (value === false) return "关闭";
  if (value === null || value === undefined) return "未设置";
  if (typeof value === "string") return value || "（空）";
  if (typeof value === "number") return String(value);
  if (Array.isArray(value)) {
    return value.length === 0 ? "（空）" : value.map((item) => formatDiffValue(item)).join("、");
  }
  if (typeof value === "object") {
    const obj = value as Record<string, unknown>;
    if (
      "kind" in obj ||
      "start_local" in obj ||
      "start_local_display" in obj ||
      "start_time" in obj ||
      "duration_minutes" in obj
    ) {
      return formatScheduleSummary(obj);
    }
    if ("gateway" in obj && "model" in obj) {
      return formatHealthSummary(obj);
    }
    if ("started" in obj && "state" in obj) {
      return obj.started ? "已开启直播" : String(obj.state || "已更新");
    }
    if ("enabled" in obj && "state" in obj) {
      return obj.enabled ? "已开启" : "已停止";
    }
    if ("status" in obj && ("label" in obj || "id" in obj)) {
      const labelText = typeof obj.label === "string" && obj.label ? `：${obj.label}` : "";
      if (obj.status === "cancelled") return `已取消${labelText}`;
      return `${String(obj.status)}${labelText}`;
    }
    return formatPlainObject(obj);
  }
  return String(value);
}

function readBlockedItems(data: Record<string, unknown>): BlockedT2Item[] {
  const raw = data.blocked_t2 ?? data.blocked_t2_ops;
  return Array.isArray(raw) ? (raw as BlockedT2Item[]) : [];
}

function readDiffItems(
  data: Record<string, unknown>,
  cardType: ControlCardState["type"]
): ControlDiffItem[] {
  const raw = cardType === "control_receipt" ? (data.applied_ops ?? data.diffs) : data.diffs;
  return Array.isArray(raw) ? (raw as ControlDiffItem[]) : [];
}

function extractDomains(
  diffs: ControlDiffItem[],
  blocked: BlockedT2Item[],
  activeOverrides: unknown
): string[] {
  const set = new Set<string>();
  for (const item of diffs) {
    if (item.domain) set.add(item.domain);
  }
  for (const item of blocked) {
    if (item.domain) set.add(item.domain);
  }
  if (activeOverrides && typeof activeOverrides === "object") {
    for (const key of Object.keys(activeOverrides as Record<string, unknown>)) {
      if (key) set.add(key);
    }
  }
  return Array.from(set);
}

function formatConflictNotice(err: unknown): string {
  const base = calmChatMessage(errorMessage(err));
  if (err instanceof ApiError && err.details && Array.isArray(err.details.conflicts)) {
    const targets = err.details.conflicts
      .map((item) =>
        typeof item === "string"
          ? item
          : typeof item === "object" && item !== null
            ? String((item as { target?: unknown; title?: unknown }).title || (item as { target?: unknown }).target || "")
            : ""
      )
      .filter(Boolean);
    if (targets.length > 0) {
      return `${base}（冲突项：${targets.join("、")}）`;
    }
  }
  return base;
}

function BlockedT2Section({ items }: { items: BlockedT2Item[] }) {
  if (items.length === 0) return null;
  return (
    <div
      data-control-blocked-t2
      style={{
        display: "grid",
        gap: "0.35rem",
        padding: "0.55rem 0.75rem",
        borderRadius: "8px",
        border: "1px solid var(--win-border-light, #e2e8f0)",
        background: "var(--surface, #f8fafc)",
      }}
    >
      <strong style={{ fontSize: "0.9em" }}>已拦截受保护项（T2 · 未通过对话执行）</strong>
      <ul style={{ margin: 0, paddingInlineStart: "1.2rem" }}>
        {items.map((item, idx) => {
          const href = safeSettingsHref(item.settings_href);
          return (
            <li key={`${item.op_id || item.target}-${idx}`}>
              <span>{item.title || item.target}</span>
              {item.reason ? ` · ${calmChatMessage(item.reason)}` : ""}
              {" · "}
              <a href={href}>{settingsLinkText(href)}</a>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

export function ControlBatchCard({
  requestId,
  type,
  initial,
  onUpdated,
}: ControlBatchCardProps) {
  const [overrideCard, setOverrideCard] = useState<ControlCardState | null>(null);
  const [selectedScope, setSelectedScope] = useState<ControlScope>(
    (typeof initial.scope === "string" ? initial.scope : "session") as ControlScope
  );
  const [selectedOpIds, setSelectedOpIds] = useState<string[]>(() =>
    readDiffItems(initial, type).map((item) => item.op_id)
  );
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  const [isError, setIsError] = useState(false);
  const [t2StepTwo, setT2StepTwo] = useState(false);
  const [t2AckChecked, setT2AckChecked] = useState(false);

  const initialKey = JSON.stringify([
    requestId,
    type,
    initial.batch_id ?? null,
    initial.optimistic_scope_hash ?? null,
    initial.status ?? null,
    Boolean(initial.undone),
    Array.isArray(initial.diffs) ? initial.diffs.length : 0,
  ]);

  useEffect(() => {
    setOverrideCard(null);
    setSelectedScope(
      (typeof initial.scope === "string" ? initial.scope : "session") as ControlScope
    );
    setSelectedOpIds(readDiffItems(initial, type).map((item) => item.op_id));
    setNote("");
    setIsError(false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [initialKey]);

  const activeCard: ControlCardState = overrideCard ?? { type, data: initial };
  const data = activeCard.data;
  const diffs = useMemo(() => readDiffItems(data, activeCard.type), [data, activeCard.type]);
  const blocked = useMemo(() => readBlockedItems(data), [data]);
  const currentScope = String(data.scope || "session");

  const allowedScopes = useMemo(() => {
    const raw = data.allowed_scopes;
    if (Array.isArray(raw)) {
      return raw.filter((item): item is ControlScope => typeof item === "string");
    }
    return [];
  }, [data.allowed_scopes]);

  const canToggleScope =
    Boolean(data.dual_scope) ||
    (allowedScopes.includes("session") && allowedScopes.includes("persistent"));

  function toggleOp(opId: string) {
    setSelectedOpIds((prev) =>
      prev.includes(opId) ? prev.filter((id) => id !== opId) : [...prev, opId]
    );
  }

  async function handleUndo() {
    const batchId = typeof data.batch_id === "string" ? data.batch_id : "";
    if (busy || !batchId) return;
    setBusy(true);
    setNote("");
    setIsError(false);
    try {
      const res = await apiRequest<Record<string, unknown>>(
        `/api/v1/control/audit/${encodeURIComponent(batchId)}/undo`,
        { method: "POST" }
      );
      if (res?.status === "conflict") {
        setIsError(true);
        setNote("相关配置已被外部修改，无法直接撤销，请刷新状态后核对。");
        return;
      }
      setOverrideCard({
        type: "control_receipt",
        data: {
          ...data,
          status: "undone",
          undone: true,
          undone_at: res?.undone_at ?? Date.now() / 1000,
        },
      });
      setNote("已撤销本次改动。");
      const domains = extractDomains(diffs, blocked, data.active_overrides);
      dispatchControlSync({
        domains: domains.length > 0 ? domains : undefined,
        scope: currentScope,
        batch_id: batchId,
        action: "undone",
        refresh: true,
      });
      dispatchAutomationSync({ refresh: true });
      onUpdated?.();
    } catch (err) {
      setIsError(true);
      setNote(formatConflictNotice(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleConfirm() {
    if (busy || selectedOpIds.length === 0) return;
    setBusy(true);
    setNote("");
    setIsError(false);
    try {
      const res = await apiRequest<Record<string, unknown>>(
        `/api/v1/agent/chat/turns/${encodeURIComponent(requestId)}/control-confirm`,
        {
          method: "POST",
          body: {
            selected_op_ids: selectedOpIds,
            ...(canToggleScope ? { scope_override: selectedScope } : {}),
          },
        }
      );
      const nextCard =
        res?.card && typeof res.card === "object"
          ? (res.card as { type?: string; data?: Record<string, unknown> })
          : null;
      const nextData =
        nextCard?.data && typeof nextCard.data === "object"
          ? nextCard.data
          : res && "batch_id" in res
            ? res
            : null;
      if (nextData) {
        const nextType =
          nextCard?.type === "control_confirmation" || nextCard?.type === "control_t2_blocked"
            ? nextCard.type
            : "control_receipt";
        setOverrideCard({ type: nextType, data: nextData });
        setNote("已确认并执行所选控制项。");
        const domains = extractDomains(
          readDiffItems(nextData, nextType),
          readBlockedItems(nextData),
          nextData.active_overrides
        );
        dispatchControlSync({
          domains: domains.length > 0 ? domains : undefined,
          scope: String(nextData.scope || selectedScope),
          batch_id: typeof nextData.batch_id === "string" ? nextData.batch_id : undefined,
          action: "applied",
          active_overrides:
            typeof nextData.active_overrides === "object" && nextData.active_overrides !== null
              ? (nextData.active_overrides as Record<string, unknown>)
              : undefined,
          refresh: true,
        });
        dispatchAutomationSync({ refresh: true });
      }
      onUpdated?.();
    } catch (err) {
      setIsError(true);
      setNote(formatConflictNotice(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleCancel() {
    if (busy) return;
    setBusy(true);
    setNote("");
    setIsError(false);
    try {
      const res = await apiRequest<Record<string, unknown>>(
        `/api/v1/agent/chat/turns/${encodeURIComponent(requestId)}/control-cancel`,
        { method: "POST" }
      );
      const nextCard =
        res?.card && typeof res.card === "object"
          ? (res.card as { type?: string; data?: Record<string, unknown> })
          : null;
      const nextData =
        nextCard?.data && typeof nextCard.data === "object"
          ? nextCard.data
          : {
              ...data,
              status: "cancelled",
              cancelled: true,
              message: "已取消本次控制调整。",
            };
      const nextType =
        nextCard?.type === "control_receipt" || nextCard?.type === "control_t2_blocked"
          ? nextCard.type
          : "control_confirmation";
      setOverrideCard({ type: nextType, data: nextData });
      setNote(
        typeof nextData.message === "string" && nextData.message
          ? calmChatMessage(nextData.message)
          : "已取消本次控制调整。"
      );
      onUpdated?.();
    } catch (err) {
      setIsError(true);
      setNote(calmChatMessage(errorMessage(err)));
    } finally {
      setBusy(false);
    }
  }

  async function handleRefreshConfirmation() {
    if (busy) return;
    setBusy(true);
    setNote("");
    setIsError(false);
    try {
      let res: Record<string, unknown>;
      try {
        res = await apiRequest<Record<string, unknown>>(
          `/api/v1/agent/chat/turns/${encodeURIComponent(requestId)}/refresh-confirmation`,
          { method: "POST" }
        );
      } catch (err) {
        if (err instanceof ApiError && (err.status === 404 || err.status === 405)) {
          res = await apiRequest<Record<string, unknown>>(
            `/api/v1/agent/chat/turns/${encodeURIComponent(requestId)}`,
            { method: "GET" }
          );
        } else {
          throw err;
        }
      }
      const nextCard =
        res?.card && typeof res.card === "object"
          ? (res.card as { type?: string; data?: Record<string, unknown> })
          : null;
      if (nextCard?.data) {
        const nextType =
          nextCard.type === "control_receipt" || nextCard.type === "control_t2_blocked"
            ? nextCard.type
            : "control_confirmation";
        setOverrideCard({ type: nextType, data: nextCard.data });
        setSelectedOpIds(readDiffItems(nextCard.data, nextType).map((item) => item.op_id));
      }
      setNote("已刷新当前状态。");
    } catch (err) {
      setIsError(true);
      setNote(calmChatMessage(errorMessage(err)));
    } finally {
      setBusy(false);
    }
  }

  const isExpired = data.status === "expired";
  const isCancelled = data.status === "cancelled" || Boolean(data.cancelled);

  if (isExpired || isCancelled) {
    const cancelMessage =
      note ||
      (typeof data.message === "string" && data.message
        ? calmChatMessage(data.message)
        : isExpired
          ? "该次控制确认已过期，请重新发起。"
          : "已取消本次控制调整。");
    return (
      <div data-control-card={activeCard.type} style={{ display: "grid", gap: "0.65rem" }}>
        <div className="chat-card-header">
          <h2>{isExpired ? "控制确认已过期" : "控制调整已取消"}</h2>
          <StatusPill label={isExpired ? "已过期" : "已取消"} tone="neutral" />
        </div>
        {diffs.length > 0 && (
          <ul
            style={{
              listStyle: "none",
              paddingInlineStart: 0,
              margin: 0,
              display: "grid",
              gap: "0.35rem",
              opacity: 0.75,
            }}
          >
            {diffs.map((item, idx) => {
              const beforeText = formatDiffValue(item.before);
              const afterText = formatDiffValue(item.after);
              return (
                <li key={`${item.op_id || item.target}-${idx}`}>
                  <strong>{item.title || item.target}</strong>
                  {" · "}
                  <span>{beforeText === afterText ? `保持 ${afterText}` : `${beforeText} → ${afterText}`}</span>
                </li>
              );
            })}
          </ul>
        )}
        <p className="hint" role={isError ? "alert" : "status"} style={{ margin: 0 }}>
          {cancelMessage}
        </p>
      </div>
    );
  }

  if (activeCard.type === "control_t2_confirmation") {
    const approvalId = typeof data.approval_id === "string" ? data.approval_id : "";
    const status = typeof data.status === "string" ? data.status : "pending";
    const target = typeof data.target === "string" ? data.target : "";
    const title = typeof data.title === "string" && data.title ? data.title : target;
    const beforeVal = Boolean(data.before);
    const afterVal = Boolean(data.after);
    const previewVersion = typeof data.preview_version === "string" ? data.preview_version : "";
    const expiresAt = typeof data.expires_at === "number" && data.expires_at > 0 ? data.expires_at : null;
    const confirmToken = typeof data.second_confirm_token === "string" ? data.second_confirm_token : "";
    const expiryLabel = expiresAt
      ? new Date(expiresAt * 1000).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit" })
      : "";

    async function handleT2Confirm() {
      if (busy || !approvalId || !t2AckChecked) return;
      setBusy(true);
      setNote("");
      setIsError(false);
      try {
        let token = confirmToken;
        if (!token) {
          const challenged = await apiRequest<Record<string, unknown>>(
            `/api/v1/control/t2-approvals/${encodeURIComponent(approvalId)}/challenge`,
            { method: "POST" }
          );
          token = typeof challenged.second_confirm_token === "string" ? challenged.second_confirm_token : "";
        }
        const updated = await apiRequest<Record<string, unknown>>(
          `/api/v1/control/t2-approvals/${encodeURIComponent(approvalId)}/confirm`,
          {
            method: "POST",
            body: {
              preview_version: previewVersion,
              expected_value: afterVal,
              confirm_token: token,
            },
          }
        );
        setOverrideCard({ type: "control_t2_confirmation", data: updated });
        setNote("高风险 T2 变更已完成二次确认并生效。");
        dispatchControlSync({ domains: ["operations"], action: "applied", scope: "persistent" });
        dispatchAutomationSync({ refresh: true });
        onUpdated?.();
      } catch (err) {
        setIsError(true);
        setNote(calmChatMessage(errorMessage(err)));
      } finally {
        setBusy(false);
      }
    }

    async function handleT2Cancel() {
      if (busy || !approvalId) return;
      setBusy(true);
      setNote("");
      setIsError(false);
      try {
        const updated = await apiRequest<Record<string, unknown>>(
          `/api/v1/control/t2-approvals/${encodeURIComponent(approvalId)}/cancel`,
          { method: "POST" }
        );
        setOverrideCard({ type: "control_t2_confirmation", data: updated });
        setNote("已取消本次高风险 T2 变更。");
        dispatchControlSync({ domains: ["operations"], action: "cancelled", scope: "persistent" });
        onUpdated?.();
      } catch (err) {
        setIsError(true);
        setNote(calmChatMessage(errorMessage(err)));
      } finally {
        setBusy(false);
      }
    }

    const statusBadge =
      status === "applied"
        ? "已二次确认生效"
        : status === "cancelled"
          ? "已取消"
          : status === "expired"
            ? "已过期"
            : status === "stale"
              ? "已失效"
              : "待二次确认";

    return (
      <div data-control-card="control_t2_confirmation" style={{ display: "grid", gap: "0.65rem" }}>
        <div className="chat-card-header">
          <h2>高风险开关二次确认</h2>
          <div style={{ display: "flex", flexWrap: "wrap", gap: "0.35rem" }}>
            <StatusPill label="风险 T2 · 永久设置" tone="amber" />
            <StatusPill label={statusBadge} tone={status === "applied" ? "good" : "neutral"} />
          </div>
        </div>
        <p style={{ margin: 0 }}>
          <strong>{title}</strong>（<code>operations.{target}</code>）：
          {beforeVal ? "开启" : "关闭"} → {afterVal ? "开启" : "关闭"}
        </p>
        <p className="hint" style={{ margin: 0 }}>
          {[expiryLabel && `短时效至 ${expiryLabel}`, previewVersion && `预览版本 ${previewVersion.slice(0, 12)}`].filter(Boolean).join(" · ")}
        </p>
        {status === "pending" && (
          <>
            {!t2StepTwo ? (
              <div className="actions">
                <button type="button" className="primary" disabled={busy} onClick={() => setT2StepTwo(true)}>
                  进入高危二次确认
                </button>
                <button type="button" disabled={busy} onClick={() => void handleT2Cancel()}>
                  取消
                </button>
              </div>
            ) : (
              <div style={{ display: "grid", gap: "0.45rem" }}>
                <label style={{ display: "flex", gap: "0.45rem", alignItems: "center" }}>
                  <input
                    type="checkbox"
                    checked={t2AckChecked}
                    disabled={busy}
                    onChange={(event) => setT2AckChecked(event.target.checked)}
                  />
                  <span>我已核对目标与风险，确认一次性执行此 T2 永久变更</span>
                </label>
                <div className="actions">
                  <button
                    type="button"
                    className="primary"
                    disabled={busy || !t2AckChecked}
                    onClick={() => void handleT2Confirm()}
                  >
                    {busy ? "正在执行…" : "确认执行高风险变更"}
                  </button>
                  <button type="button" disabled={busy} onClick={() => void handleT2Cancel()}>
                    取消
                  </button>
                </div>
              </div>
            )}
          </>
        )}
        {note && (
          <p className="hint" role={isError ? "alert" : "status"} style={{ margin: 0 }}>
            {note}
          </p>
        )}
      </div>
    );
  }

  if (activeCard.type === "control_t2_blocked") {
    const reason = typeof data.reason === "string" ? calmChatMessage(data.reason) : "";
    return (
      <div data-control-card="control_t2_blocked" style={{ display: "grid", gap: "0.65rem" }}>
        <div className="chat-card-header">
          <h2>受保护设置未执行</h2>
          <StatusPill label="T2 · 仅限手动操作" tone="amber" />
        </div>
        {reason && <p style={{ margin: 0 }}>{reason}</p>}
        <BlockedT2Section items={blocked} />
      </div>
    );
  }

  if (activeCard.type === "control_receipt") {
    const isUndone = Boolean(data.undone) || data.status === "undone";
    const batchId = typeof data.batch_id === "string" ? data.batch_id : "";
    const undoable = data.undoable !== false && Boolean(batchId);

    return (
      <div data-control-card="control_receipt" style={{ display: "grid", gap: "0.65rem" }}>
        <div className="chat-card-header">
          <h2>{isUndone ? "控制改动已撤销" : "控制执行回执"}</h2>
          <div style={{ display: "flex", flexWrap: "wrap", gap: "0.35rem" }}>
            <StatusPill
              label={scopeLabel(currentScope)}
              tone={currentScope === "persistent" ? "blue" : "good"}
            />
            <StatusPill
              label={isUndone ? "已撤销" : "已执行"}
              tone={isUndone ? "neutral" : "good"}
            />
          </div>
        </div>

        {diffs.length > 0 && (
          <table style={{ width: "100%", borderCollapse: "collapse", fontSize: "0.9em" }}>
            <thead>
              <tr>
                <th style={{ textAlign: "left" }}>项目</th>
                <th style={{ textAlign: "left" }}>变更前</th>
                <th style={{ textAlign: "left" }}>变更后</th>
              </tr>
            </thead>
            <tbody>
              {diffs.map((item, idx) => {
                const beforeText = formatDiffValue(item.before);
                const afterText = formatDiffValue(item.after);
                return (
                  <tr key={`${item.op_id || item.target}-${idx}`}>
                    <td>{item.title || item.target}</td>
                    <td>{beforeText}</td>
                    <td>{beforeText === afterText ? "保持不变" : afterText}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}

        <BlockedT2Section items={blocked} />

        {undoable && (
          <div className="actions" style={{ marginTop: "0.35rem" }}>
            {isUndone ? (
              <StatusPill label="已撤销" tone="neutral" />
            ) : (
              <button
                type="button"
                disabled={busy}
                onClick={() => void handleUndo()}
              >
                {busy ? "正在撤销…" : "撤销本次改动"}
              </button>
            )}
          </div>
        )}

        {note && (
          <p className="hint" role={isError ? "alert" : "status"} style={{ margin: 0 }}>
            {note}
          </p>
        )}
      </div>
    );
  }

  // control_confirmation (T1)
  const warnings = Array.isArray(data.warnings)
    ? data.warnings.filter((w): w is string => typeof w === "string" && w.length > 0)
    : [];
  const riskTier = typeof data.max_risk_tier === "string" && data.max_risk_tier ? data.max_risk_tier : "T1";
  const expiresAt = typeof data.expires_at === "number" && data.expires_at > 0 ? data.expires_at : null;
  const previewVersion = typeof data.preview_version === "string" ? data.preview_version : "";
  const expiryLabel = expiresAt
    ? new Date(expiresAt * 1000).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })
    : "";

  return (
    <div data-control-card="control_confirmation" style={{ display: "grid", gap: "0.65rem" }}>
      <div className="chat-card-header">
        <h2>待确认控制改动</h2>
        <div style={{ display: "flex", flexWrap: "wrap", gap: "0.35rem" }}>
          <StatusPill label={`风险 ${riskTier}`} tone={riskTier === "T2" ? "amber" : "neutral"} />
          <StatusPill
            label={scopeLabel(canToggleScope ? selectedScope : currentScope)}
            tone={(canToggleScope ? selectedScope : currentScope) === "persistent" ? "blue" : "amber"}
          />
        </div>
      </div>

      {(expiryLabel || previewVersion) && (
        <p className="hint" style={{ margin: 0 }}>
          {[expiryLabel && `有效期至 ${expiryLabel}`, previewVersion && `预览版本 ${previewVersion.slice(0, 12)}`].filter(Boolean).join(" · ")}
        </p>
      )}

      {canToggleScope && (
        <div
          role="group"
          aria-label="生效范围"
          style={{ display: "flex", flexWrap: "wrap", gap: "0.5rem", alignItems: "center" }}
        >
          <span className="hint">生效范围：</span>
          <button
            type="button"
            aria-pressed={selectedScope === "session"}
            disabled={busy}
            onClick={() => setSelectedScope("session")}
          >
            仅本次有效
          </button>
          <button
            type="button"
            aria-pressed={selectedScope === "persistent"}
            disabled={busy}
            onClick={() => setSelectedScope("persistent")}
          >
            永久设置
          </button>
        </div>
      )}

      {diffs.length > 0 && (
        <ul style={{ listStyle: "none", paddingInlineStart: 0, margin: 0, display: "grid", gap: "0.4rem" }}>
          {diffs.map((item) => {
            const checked = selectedOpIds.includes(item.op_id);
            const beforeText = formatDiffValue(item.before);
            const afterText = formatDiffValue(item.after);
            return (
              <li key={item.op_id}>
                <label style={{ display: "flex", gap: "0.45rem", alignItems: "flex-start" }}>
                  <input
                    type="checkbox"
                    checked={checked}
                    disabled={busy}
                    onChange={() => toggleOp(item.op_id)}
                  />
                  <span>
                    <strong>{item.title || item.target}</strong>
                    {" · "}
                    <span>
                      {beforeText === afterText ? `保持 ${afterText}` : `${beforeText} → ${afterText}`}
                    </span>
                    {item.risk_tier ? ` (${item.risk_tier})` : ""}
                  </span>
                </label>
              </li>
            );
          })}
        </ul>
      )}

      {warnings.length > 0 && (
        <ul className="hint" style={{ margin: 0, paddingInlineStart: "1.2rem" }}>
          {warnings.map((warning, idx) => (
            <li key={`warn-${idx}`}>{calmChatMessage(warning)}</li>
          ))}
        </ul>
      )}

      <BlockedT2Section items={blocked} />

      <div className="actions" style={{ marginTop: "0.35rem" }}>
        <button
          type="button"
          className="primary"
          disabled={busy || selectedOpIds.length === 0}
          onClick={() => void handleConfirm()}
        >
          {busy ? "正在执行…" : "确认执行所选项"}
        </button>
        <button
          type="button"
          disabled={busy}
          onClick={() => void handleCancel()}
        >
          取消
        </button>
        <button
          type="button"
          disabled={busy}
          onClick={() => void handleRefreshConfirmation()}
        >
          刷新状态
        </button>
      </div>

      {note && (
        <p className="hint" role={isError ? "alert" : "status"} style={{ margin: 0 }}>
          {note}
        </p>
      )}
    </div>
  );
}
