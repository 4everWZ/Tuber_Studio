import { useCallback, useEffect, useRef, useState } from "react";
import { apiGet, apiPost, type ApiComponents } from "@/shared/api/client";
import { errorMessage } from "@/shared/lib/errors";
import { CONTROL_SYNC_EVENT, dispatchControlSync } from "@/shared/ui/SessionOverrideBanner";
import { StatusPill } from "@/shared/ui/StatusPill";
import styles from "./ResourceProposalCard.module.css";

export type ResourceProposal = ApiComponents["schemas"]["ResourceProposal"];
type ResourceChange = ApiComponents["schemas"]["ResourceChange"];

const labels: Record<string, string> = {
  suggestion: "设计建议",
  pending: "待确认",
  applied: "已执行",
  cancelled: "已取消",
  conflict: "版本冲突",
  expired: "已到期",
};

export function resourceTime(seconds: number) {
  return new Date(seconds * 1000).toLocaleString("zh-CN", { hour12: false });
}

function displayValue(value: unknown): string {
  if (value === null || value === undefined || value === "") return "（空）";
  if (Array.isArray(value)) return value.length ? value.map(displayValue).join("\n") : "（空）";
  if (typeof value === "object") {
    return Object.entries(value).map(([key, item]) => `${key} · ${displayValue(item)}`).join("\n");
  }
  return String(value);
}

export function ResourceChanges({ changes }: { changes: ResourceChange[] }) {
  return (
    <div className={styles.changes}>
      {changes.map((change) => (
        <section key={change.path}>
          <strong>{change.label || change.path}</strong>
          <div className={styles.comparison}>
            <div><small>修改前</small><p>{displayValue(change.before)}</p></div>
            <div><small>修改后</small><p>{displayValue(change.after)}</p></div>
          </div>
        </section>
      ))}
    </div>
  );
}

export function ResourceProposalCard({
  initial,
  onUpdated,
}: {
  initial: ResourceProposal;
  onUpdated?: (proposal: ResourceProposal) => void;
}) {
  const [proposal, setProposal] = useState(initial);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [feedback, setFeedback] = useState("");
  const [available, setAvailable] = useState(true);
  const readSequence = useRef(0);
  useEffect(() => {
    ++readSequence.current;
    setProposal(initial);
  }, [initial]);

  const reload = useCallback(async () => {
    const request = ++readSequence.current;
    const latest = await apiGet("/api/v1/control/resources/proposals/{proposal_id}/detail", {
      pathParams: { proposal_id: initial.id },
    });
    if (request === readSequence.current) {
      setProposal(latest);
      setAvailable(true);
    }
    return latest;
  }, [initial.id]);

  useEffect(() => {
    if (initial.status === "suggestion") return;
    const refresh = () => {
      void reload().catch((err) => {
        setError(errorMessage(err));
        setAvailable(false);
      });
    };
    refresh();
    window.addEventListener(CONTROL_SYNC_EVENT, refresh);
    window.addEventListener("focus", refresh);
    return () => {
      // Invalidate any currently outstanding read.
      // eslint-disable-next-line react-hooks/exhaustive-deps
      ++readSequence.current;
      window.removeEventListener(CONTROL_SYNC_EVENT, refresh);
      window.removeEventListener("focus", refresh);
    };
  }, [reload, initial.status]);

  async function act(action: "confirm" | "cancel" | "feedback") {
    setBusy(true);
    setError("");
    try {
      const options = { pathParams: { proposal_id: proposal.id } };
      const result = action === "confirm"
        ? await apiPost("/api/v1/control/resources/proposals/{proposal_id}/confirm", options)
        : action === "cancel"
          ? await apiPost("/api/v1/control/resources/proposals/{proposal_id}/cancel", options)
          : await apiPost("/api/v1/control/resources/proposals/{proposal_id}/feedback", {
              ...options, body: { text: feedback.trim() },
            });
      ++readSequence.current;
      setProposal(result);
      setFeedback("");
      dispatchControlSync({ refresh: true });
      onUpdated?.(result);
    } catch (err) {
      setError(errorMessage(err));
      await reload().catch(() => {});
    } finally {
      setBusy(false);
    }
  }

  const pending = proposal.status === "pending";
  return (
    <section className={styles.card} aria-label="资源设计提案" data-resource-proposal={proposal.id}>
      <div className="panel-heading">
        <strong>{proposal.title}</strong>
        <StatusPill
          label={labels[proposal.status] ?? proposal.status}
          tone={proposal.status === "applied" ? "good" : pending ? "amber" : "neutral"}
        />
      </div>
      <p><strong>修改目标</strong> · {proposal.goal}</p>
      {proposal.rationale && <p>{proposal.rationale}</p>}
      <small className="hint">
        {proposal.duration_minutes ? `临时生效 ${proposal.duration_minutes} 分钟` : "永久设置"}
        {proposal.expires_at && pending && ` · 确认有效至 ${resourceTime(proposal.expires_at)}`}
        {proposal.expires_at && proposal.status === "applied" && ` · 临时覆盖至 ${resourceTime(proposal.expires_at)}`}
      </small>
      <ResourceChanges changes={proposal.changes ?? []} />
      {!!proposal.impacts?.length && (
        <div><strong>影响范围</strong><ul>{proposal.impacts.map((item) => <li key={item}>{item}</li>)}</ul></div>
      )}
      {pending && (
        <div className="actions">
          <button className="primary" type="button" disabled={busy || !available} onClick={() => void act("confirm")}>确认执行修改</button>
          <button type="button" disabled={busy || !available} onClick={() => void act("cancel")}>取消修改</button>
          <button type="button" disabled={busy} onClick={() => {
            setError("");
            void reload().catch((err) => setError(errorMessage(err)));
          }}>刷新状态</button>
        </div>
      )}
      {proposal.status === "conflict" && (
        <p className="hint" role="status">资源已发生变化，请根据最新版本重新设计。</p>
      )}
      {proposal.feedback && <p><strong>号主反馈</strong> · {proposal.feedback}</p>}
      {proposal.status === "applied" && (
        <div>
          <label>效果反馈
            <textarea rows={2} maxLength={1500} value={feedback} onChange={(event) => setFeedback(event.target.value)} />
          </label>
          <button type="button" disabled={busy || !available || !feedback.trim()} onClick={() => void act("feedback")}>记录反馈</button>
        </div>
      )}
      {error && <p role="alert">{error}</p>}
    </section>
  );
}
