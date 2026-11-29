import { useEffect, useMemo, useState } from "react";
import { ApiError, apiRequest } from "@/shared/api/client";
import { errorMessage } from "@/shared/lib/errors";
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
  type: "control_receipt" | "control_confirmation" | "control_t2_blocked";
  data: Record<string, unknown>;
}

export interface ControlBatchCardProps {
  requestId: string;
  type: "control_receipt" | "control_confirmation" | "control_t2_blocked";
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

function formatDiffValue(value: unknown): string {
  if (value === true) return "开启";
  if (value === false) return "关闭";
  if (value === null || value === undefined) return "未设置";
  if (typeof value === "string") return value || "（空）";
  if (typeof value === "number") return String(value);
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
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

  if (activeCard.type === "control_t2_blocked") {
    const reason = typeof data.reason === "string" ? calmChatMessage(data.reason) : "";
    return (
      <div data-control-card="control_t2_blocked">
        <div className="chat-card-header">
          <h2>受保护设置未执行</h2>
          <StatusPill label="T2 · 仅限手动操作" tone="amber" />
        </div>
        {reason && <p>{reason}</p>}
        <BlockedT2Section items={blocked} />
      </div>
    );
  }

  if (activeCard.type === "control_receipt") {
    const isUndone = Boolean(data.undone) || data.status === "undone";
    const batchId = typeof data.batch_id === "string" ? data.batch_id : "";
    const undoable = data.undoable !== false && Boolean(batchId);

    return (
      <div data-control-card="control_receipt">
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
              {diffs.map((item, idx) => (
                <tr key={`${item.op_id || item.target}-${idx}`}>
                  <td>{item.title || item.target}</td>
                  <td>{formatDiffValue(item.before)}</td>
                  <td>{formatDiffValue(item.after)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}

        <BlockedT2Section items={blocked} />

        {undoable && (
          <div className="actions">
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
          <p className="hint" role={isError ? "alert" : "status"}>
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

  return (
    <div data-control-card="control_confirmation">
      <div className="chat-card-header">
        <h2>待确认控制改动</h2>
        <StatusPill
          label={scopeLabel(canToggleScope ? selectedScope : currentScope)}
          tone={(canToggleScope ? selectedScope : currentScope) === "persistent" ? "blue" : "amber"}
        />
      </div>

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
                      {formatDiffValue(item.before)} → {formatDiffValue(item.after)}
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

      <div className="actions">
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
          onClick={() => void handleRefreshConfirmation()}
        >
          刷新状态
        </button>
      </div>

      {note && (
        <p className="hint" role={isError ? "alert" : "status"}>
          {note}
        </p>
      )}
    </div>
  );
}
