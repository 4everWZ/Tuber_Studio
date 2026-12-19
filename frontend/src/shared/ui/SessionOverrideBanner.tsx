import { useCallback, useEffect, useMemo, useState } from "react";
import { apiRequest } from "@/shared/api/client";
import { errorMessage } from "@/shared/lib/errors";

export const CONTROL_SYNC_EVENT = "tuber:control-sync";

export interface ControlSyncEventDetail {
  domain?: string;
  domains?: string[];
  scope?: string;
  batch_id?: string | null;
  action?: string;
  active_overrides?: Record<string, unknown>;
  refresh?: boolean;
}

export function dispatchControlSync(detail: ControlSyncEventDetail): void {
  if (typeof window === "undefined") return;
  window.dispatchEvent(
    new CustomEvent<ControlSyncEventDetail>(CONTROL_SYNC_EVENT, { detail })
  );
}

export function useControlRefresh(domain: string, refresh: () => void): void {
  useEffect(() => {
    const sync = (event: Event) => {
      const detail = (event as CustomEvent<ControlSyncEventDetail>).detail;
      const domains = detail?.domains ?? (detail?.domain ? [detail.domain] : []);
      if (!domains.length || domains.includes(domain)) refresh();
    };
    window.addEventListener(CONTROL_SYNC_EVENT, sync);
    return () => window.removeEventListener(CONTROL_SYNC_EVENT, sync);
  }, [domain, refresh]);
}

export interface DomainOverrideState {
  active?: boolean;
  scope?: string | null;
  preset_id?: string | null;
  schedule_id?: string | null;
  overrides?: Record<string, unknown> | null;
  flat_overrides?: Record<string, unknown> | null;
  count?: number;
  updated_at?: number | null;
}

interface OverridesResponse {
  overrides?: Record<string, DomainOverrideState>;
}

export interface SessionOverrideBannerProps {
  domain: string;
  onCleared?: () => void;
  className?: string;
}

export function flattenOverrides(
  value: unknown,
  prefix = "",
  out: Record<string, unknown> = {}
): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    if (prefix) out[prefix] = value;
    return out;
  }
  const entries = Object.entries(value as Record<string, unknown>);
  if (entries.length === 0) return out;
  for (const [key, child] of entries) {
    const nextKey = prefix ? `${prefix}.${key}` : key;
    if (child && typeof child === "object" && !Array.isArray(child)) {
      flattenOverrides(child, nextKey, out);
    } else {
      out[nextKey] = child;
    }
  }
  return out;
}

function formatOverrideValue(value: unknown): string {
  if (value === true) return "开启";
  if (value === false) return "关闭";
  if (value === null || value === undefined) return "默认";
  if (typeof value === "string" || typeof value === "number") return String(value);
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

export function SessionOverrideBanner({
  domain,
  onCleared,
  className,
}: SessionOverrideBannerProps) {
  const [state, setState] = useState<DomainOverrideState | null>(null);
  const [expanded, setExpanded] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    try {
      const res = await apiRequest<OverridesResponse>("/api/v1/control/overrides", {
        method: "GET",
      });
      const entry = res?.overrides?.[domain] ?? null;
      setState(entry);
    } catch {
      // Non-fatal: keep existing or empty state when overrides endpoint is unavailable.
    }
  }, [domain]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    if (typeof window === "undefined") return undefined;
    const onControlSync = (event: Event) => {
      const detail = (event as CustomEvent<ControlSyncEventDetail>).detail;
      const domains = detail?.domains;
      if (
        detail?.domain &&
        detail.domain !== domain &&
        (!Array.isArray(domains) || !domains.includes(domain))
      ) {
        return;
      }
      if (Array.isArray(domains) && domains.length > 0 && !domains.includes(domain)) {
        return;
      }
      if (detail?.active_overrides && domain in detail.active_overrides) {
        const nextEntry = detail.active_overrides[domain] as DomainOverrideState | null;
        setState(nextEntry ?? null);
        return;
      }
      void load();
    };
    window.addEventListener(CONTROL_SYNC_EVENT, onControlSync);
    return () => {
      window.removeEventListener(CONTROL_SYNC_EVENT, onControlSync);
    };
  }, [domain, load]);

  const flatEntries = useMemo(() => {
    if (!state) return [];
    const source =
      state.flat_overrides && typeof state.flat_overrides === "object"
        ? state.flat_overrides
        : flattenOverrides(state.overrides);
    return Object.entries(source);
  }, [state]);

  const count =
    typeof state?.count === "number" ? state.count : flatEntries.length;
  const active = Boolean(state?.active ?? count > 0) && count > 0;

  if (!active) {
    return null;
  }

  async function handleClear() {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const res = await apiRequest<{
        domain?: string;
        cleared?: boolean;
        active_overrides?: Record<string, DomainOverrideState>;
      }>(`/api/v1/control/overrides/${encodeURIComponent(domain)}`, {
        method: "DELETE",
      });
      const next = res?.active_overrides?.[domain] ?? null;
      setState(next);
      setExpanded(false);
      dispatchControlSync({
        domain,
        domains: [domain],
        action: "cleared",
        active_overrides: res?.active_overrides,
        refresh: true,
      });
      if (typeof window !== "undefined") {
        window.dispatchEvent(
          new CustomEvent("aqua:automation-status", { detail: { refresh: true } })
        );
      }
      onCleared?.();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <section
      className={["session-override-banner", className].filter(Boolean).join(" ")}
      data-session-override-banner={domain}
      role="status"
      aria-live="polite"
      style={{
        display: "grid",
        gap: "0.45rem",
        padding: "0.65rem 0.9rem",
        borderRadius: "10px",
        border: "1px solid var(--win-border, #cbd5e1)",
        background: "var(--surface, #f8fafc)",
        marginBottom: "0.75rem",
      }}
    >
      <div
        style={{
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          justifyContent: "space-between",
          gap: "0.5rem",
        }}
      >
        <span>
          当前处于临时覆盖模式（仅本次直播 / 排班有效，不影响默认配置）· 已覆盖 {count} 项
          {state?.preset_id ? ` · 预设 ${state.preset_id}` : ""}
        </span>
        <div style={{ display: "flex", flexWrap: "wrap", gap: "0.45rem", alignItems: "center" }}>
          {flatEntries.length > 0 && (
            <button
              type="button"
              aria-expanded={expanded}
              onClick={() => setExpanded((prev) => !prev)}
            >
              {expanded ? "收起明细" : "查看明细"}
            </button>
          )}
          <button
            type="button"
            disabled={busy}
            onClick={() => void handleClear()}
          >
            {busy ? "正在恢复…" : "恢复默认"}
          </button>
        </div>
      </div>

      {expanded && flatEntries.length > 0 && (
        <ul style={{ margin: 0, paddingInlineStart: "1.25rem", fontSize: "0.9em" }}>
          {flatEntries.map(([key, value]) => (
            <li key={key}>
              <code>{key}</code>: {formatOverrideValue(value)}
            </li>
          ))}
        </ul>
      )}

      {error && (
        <p role="alert" className="hint" style={{ margin: 0 }}>
          {error}
        </p>
      )}
    </section>
  );
}
