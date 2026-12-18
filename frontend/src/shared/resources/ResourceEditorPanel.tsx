import { useCallback, useEffect, useRef, useState } from "react";
import { apiGet, apiPost, type ApiComponents } from "@/shared/api/client";
import { errorMessage } from "@/shared/lib/errors";
import { createRequestId } from "@/shared/lib/requestId";
import { CONTROL_SYNC_EVENT, dispatchControlSync } from "@/shared/ui/SessionOverrideBanner";
import { ResourceChanges, ResourceProposalCard, resourceTime, type ResourceProposal } from "./ResourceProposalCard";
import styles from "./ResourceProposalCard.module.css";

type ResourceState = ApiComponents["schemas"]["ResourceState"];

const origins: Record<string, string> = {
  manual: "手工编辑",
  chat: "Chat 设计",
  workbench: "工作台设计",
  undo: "撤销",
  expired: "临时覆盖到期",
};

export function ResourceEditorPanel({
  pluginId,
  resourceId,
}: {
  pluginId: string;
  resourceId: string;
}) {
  const [state, setState] = useState<ResourceState | null>(null);
  const [open, setOpen] = useState(false);
  const [goal, setGoal] = useState("");
  const [fields, setFields] = useState<string[]>([]);
  const [duration, setDuration] = useState("");
  const [selection, setSelection] = useState("");
  const [proposal, setProposal] = useState<ResourceProposal | null>(null);
  const [busy, setBusy] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState("");
  const sequence = useRef(0);
  const load = useCallback(async () => {
    const request = ++sequence.current;
    setRefreshing(true);
    try {
      const result = await apiGet("/api/v1/control/resources", {});
      if (request !== sequence.current) return;
      if (!Array.isArray(result) || !result.some((capability) => capability.id === pluginId && capability.resource_id === resourceId)) {
        setState(null);
        return;
      }
      const next = await apiGet("/api/v1/control/resources/{plugin_id}/{resource_id}", {
        pathParams: { plugin_id: pluginId, resource_id: resourceId },
      });
      if (request !== sequence.current) return;
      setState(next);
      setError("");
    } finally {
      if (request === sequence.current) setRefreshing(false);
    }
  }, [pluginId, resourceId]);

  useEffect(() => {
    const refresh = () => { void load().catch((err) => setError(errorMessage(err))); };
    refresh();
    window.addEventListener(CONTROL_SYNC_EVENT, refresh);
    window.addEventListener("focus", refresh);
    return () => {
      // Invalidate any currently outstanding read.
      // eslint-disable-next-line react-hooks/exhaustive-deps
      ++sequence.current;
      window.removeEventListener(CONTROL_SYNC_EVENT, refresh);
      window.removeEventListener("focus", refresh);
    };
  }, [load]);

  const expiry = state?.snapshot.expires_at;
  useEffect(() => {
    if (!expiry || expiry * 1000 <= Date.now()) return;
    const timer = setTimeout(() => {
      dispatchControlSync({ refresh: true });
    }, expiry * 1000 - Date.now() + 100);
    return () => clearTimeout(timer);
  }, [expiry]);

  function selectProposal(result: ResourceProposal) {
    setProposal(result);
    setSelection(result.id);
  }

  async function submit(proposalOnly: boolean) {
    if (!state || !goal.trim() || fields.length === 0) return;
    setBusy(true);
    setError("");
    try {
      const next = await apiPost("/api/v1/control/resources/{plugin_id}/{resource_id}/design", {
        pathParams: { plugin_id: pluginId, resource_id: resourceId },
        body: {
          request_id: createRequestId(),
          goal: goal.trim(),
          fields,
          expected_revision: state.snapshot.revision,
          duration_minutes: duration ? Number(duration) : null,
          proposal_only: proposalOnly,
        },
      });
      selectProposal(next);
      await load();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  async function undo(revision: string) {
    if (!state) return;
    setBusy(true);
    setError("");
    try {
      const next = await apiPost("/api/v1/control/resources/{plugin_id}/{resource_id}/undo", {
        pathParams: { plugin_id: pluginId, resource_id: resourceId },
        body: { request_id: createRequestId(), revision, expected_revision: state.snapshot.revision },
      });
      selectProposal(next);
      await load();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  const selected = state?.proposals.find((item) => item.id === selection) ?? proposal ??
    state?.proposals.find((item) => item.status === "pending");
  const validDuration = !duration || (
    Number.isInteger(Number(duration)) && Number(duration) >= 1 && Number(duration) <= 10080
  );
  return (
    <details open={open} onToggle={(event) => setOpen(event.currentTarget.open)} className={styles.editorPanel}>
      <summary>自主设计与修订历史{expiry ? ` · 临时覆盖至 ${resourceTime(expiry)}` : ""}</summary>
      {open && (
        <div className={styles.card}>
          {!state && <p className="hint">当前资源尚不可自主设计，请确认已激活并刷新状态。</p>}
          {state && (
            <>
              {expiry && <p role="status">临时覆盖有效至 {resourceTime(expiry)}</p>}
              <label>设计目标
                <textarea rows={3} maxLength={3000} value={goal} onChange={(event) => setGoal(event.target.value)} />
              </label>
              <fieldset className={styles.fieldset}>
                <legend>允许设计的字段</legend>
                <button type="button" onClick={() => setFields(state.capability.fields.map((field) => field.path))}>选择全部字段</button>
                {state.capability.fields.map((field) => (
                  <label key={field.path}>
                    <input type="checkbox" checked={fields.includes(field.path)} onChange={() => {
                      setFields((prev) => prev.includes(field.path) ? prev.filter((item) => item !== field.path) : [...prev, field.path]);
                    }} />
                    {field.label}
                  </label>
                ))}
              </fieldset>
              <label>临时生效分钟数（留空为永久）
                <input type="number" min={1} max={10080} value={duration} onChange={(event) => setDuration(event.target.value)} />
              </label>
              <div className="actions">
                <button type="button" className="primary" disabled={busy || refreshing || !goal.trim() || !fields.length || !validDuration} onClick={() => void submit(false)}>授权设计并预览</button>
                <button type="button" disabled={busy || refreshing || !goal.trim() || !fields.length || !validDuration} onClick={() => void submit(true)}>仅生成设计建议</button>
                <button type="button" disabled={busy || refreshing} onClick={() => void load().catch((err) => setError(errorMessage(err)))}>刷新记录</button>
              </div>
              {state.proposals.length > 0 && (
                <label>设计提案
                  <select value={selected?.id ?? ""} onChange={(event) => {
                    setSelection(event.target.value);
                    setProposal(null);
                  }}>
                    <option value="">选择提案</option>
                    {state.proposals.map((item) => (
                      <option key={item.id} value={item.id}>{resourceTime(item.created_at)} · {item.goal}</option>
                    ))}
                  </select>
                </label>
              )}
              {selected && <ResourceProposalCard key={selected.id} initial={selected} onUpdated={(result) => {
                selectProposal(result);
                void load().catch((err) => setError(errorMessage(err)));
              }} />}
              <strong>修订历史</strong>
              {state.history.length === 0 ? <p className="hint">暂无修订记录。</p> : (
                <div className={styles.card}>
                  {state.history.map((item) => (
                    <details key={item.revision}>
                      <summary>
                        {resourceTime(item.created_at)} · {origins[item.origin] || item.origin} · {item.changes.length} 项修改
                        {item.revision === state.snapshot.revision ? " · 当前修订" : ""}
                        {item.expires_at ? " · 临时覆盖" : ""}
                      </summary>
                      <ResourceChanges changes={item.changes} />
                      {item.can_undo && <button type="button" disabled={busy || refreshing} onClick={() => void undo(item.revision)}>预览撤销此修订</button>}
                    </details>
                  ))}
                </div>
              )}
            </>
          )}
          {error && <p role="alert">{error}</p>}
        </div>
      )}
    </details>
  );
}
