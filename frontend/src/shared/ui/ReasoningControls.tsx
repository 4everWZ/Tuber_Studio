import { useCallback, useEffect, useRef, useState } from "react";
import { apiGet, apiPatch, type ApiComponents } from "@/shared/api/client";
import { errorMessage } from "@/shared/lib/errors";
import { dispatchControlSync, useControlRefresh } from "./SessionOverrideBanner";
import styles from "./ReasoningControls.module.css";

type ReasoningState = ApiComponents["schemas"]["ReasoningStatus"];
type EffortField = keyof ApiComponents["schemas"]["ReasoningPatch"];

const ENDPOINT = "/api/v1/control/reasoning";
const EFFORT_LABELS: Record<string, string> = {
  none: "关闭",
  minimal: "极低",
  low: "低",
  medium: "中",
  high: "高",
  xhigh: "极高",
};

function effortLabel(effort: string) {
  return EFFORT_LABELS[effort] ?? effort;
}

function readState(value: ReasoningState): ReasoningState {
  if (!value || typeof value.available !== "boolean" || !Array.isArray(value.efforts) ||
      typeof value.chat_effort !== "string" || typeof value.subagent_effort !== "string") {
    throw new Error("服务未返回推理强度设置");
  }
  return value;
}

export function ReasoningControls({ compact = false, onSavingChange }: {
  compact?: boolean;
  onSavingChange?: (saving: boolean) => void;
}) {
  const [state, setState] = useState<ReasoningState | null>(null);
  const [loadError, setLoadError] = useState("");
  const [saveError, setSaveError] = useState("");
  const [saving, setSaving] = useState(false);
  const mounted = useRef(false);
  const sequence = useRef(0);
  const pending = useRef(false);
  const refreshQueued = useRef(false);
  const detailsRef = useRef<HTMLDetailsElement | null>(null);

  const refresh = useCallback(async () => {
    if (pending.current) {
      refreshQueued.current = true;
      return;
    }
    const id = ++sequence.current;
    try {
      const next = readState(await apiGet(ENDPOINT));
      if (mounted.current && id === sequence.current) {
        setState(next);
        setLoadError("");
      }
    } catch (error) {
      if (mounted.current && id === sequence.current) setLoadError(errorMessage(error));
    }
  }, []);

  useEffect(() => {
    mounted.current = true;
    void refresh();
    return () => {
      mounted.current = false;
    };
  }, [refresh]);
  useControlRefresh("system", refresh);

  useEffect(() => {
    if (!compact) return;
    function closeOutside(event: PointerEvent) {
      const details = detailsRef.current;
      if (details?.open && !details.contains(event.target as Node)) details.open = false;
    }
    document.addEventListener("pointerdown", closeOutside);
    return () => document.removeEventListener("pointerdown", closeOutside);
  }, [compact]);

  async function save(field: EffortField, value: string) {
    const effort = state?.efforts.find((candidate) => candidate === value);
    if (pending.current || !state?.available || !effort) return;
    pending.current = true;
    sequence.current++;
    setSaveError("");
    setSaving(true);
    onSavingChange?.(true);
    try {
      const next = readState(await apiPatch(ENDPOINT, { body: { [field]: effort } }));
      if (mounted.current) setState(next);
      dispatchControlSync({ domain: "system", refresh: true });
    } catch (error) {
      if (mounted.current) setSaveError(errorMessage(error));
      refreshQueued.current = true;
    } finally {
      pending.current = false;
      if (mounted.current) {
        setSaving(false);
        onSavingChange?.(false);
        if (refreshQueued.current) void refresh();
      }
      refreshQueued.current = false;
    }
  }

  function select(field: EffortField, label: string) {
    const current = state?.[field];
    return (
      <label className={styles.field}>
        {label}
        <select
          value={current ?? ""}
          disabled={saving || Boolean(loadError) || !state?.available || !state.efforts.length}
          onChange={(event) => void save(field, event.target.value)}
        >
          {(!current || !state?.efforts.includes(current)) && (
            <option value={current ?? ""} disabled>{current ? effortLabel(current) : "—"}</option>
          )}
          {state?.efforts.map((effort) => (
            <option key={effort} value={effort}>{effortLabel(effort)}</option>
          ))}
        </select>
      </label>
    );
  }

  const content = (
    <>
      <div className={styles.fields}>
        {select("chat_effort", "前台 Chat")}
        {select("subagent_effort", "子代理 Subagents")}
      </div>
      <p className="hint">修改自动保存，下次调用生效。</p>
      {saving && <p className="hint" role="status">正在保存…</p>}
      {!state && !loadError && <p className="hint" role="status">正在读取…</p>}
      {state && !state.available && !loadError && <p className="hint" role="status">当前模型卡未提供推理强度。</p>}
      {(loadError || saveError) && (
        <p className="hint error-text" role="status">
          {loadError ? `读取失败：${loadError}` : `保存失败：${saveError}`}
          {" "}<button type="button" onClick={() => { setSaveError(""); void refresh(); }}>重新读取</button>
        </p>
      )}
    </>
  );

  if (!compact) return (
    <fieldset className="win-group-box">
      <legend>推理强度</legend>
      {content}
    </fieldset>
  );

  return (
    <details
      className={styles.compact}
      ref={detailsRef}
      onKeyDown={(event) => {
        if (event.key === "Escape" && detailsRef.current?.open) {
          event.preventDefault();
          detailsRef.current.open = false;
          detailsRef.current.querySelector("summary")?.focus();
        }
      }}
    >
      <summary
        title={loadError || saveError || (state ? `前台 Chat：${effortLabel(state.chat_effort)} · 子代理：${effortLabel(state.subagent_effort)}` : "推理强度")}
        aria-label="推理强度" aria-busy={saving}
      >
        推理 <span aria-hidden="true" className={loadError || saveError ? "error-text" : undefined}>
          {saving ? "…" : loadError || saveError ? "!" : "▾"}
        </span>
      </summary>
      <div className={styles.popup}>{content}</div>
    </details>
  );
}
