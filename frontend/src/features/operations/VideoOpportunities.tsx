import { useState } from "react";
import { formatRelativeTime } from "@/shared/lib/formatters";
import type { VideoOpportunity } from "./videoStudioTypes";

export function VideoOpportunities({ rows, busy, working, onSelect, onAdd, onRemove }: {
  rows: VideoOpportunity[];
  busy: boolean;
  working?: string;
  onSelect: (row: VideoOpportunity) => void;
  onAdd: (topic: string, evidence: string) => Promise<boolean>;
  onRemove: (id: string) => void;
}) {
  const [expanded, setExpanded] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [topic, setTopic] = useState("");
  const [evidence, setEvidence] = useState("");
  return (
    <section className="panel" style={{ marginTop: 12 }} aria-label="自主选题" aria-busy={!!working}>
      <div className="panel-heading">
        <strong>自主选题</strong>
        <div className="actions"><span className="hint">{rows.length} 个候选</span>
          <button type="button" aria-expanded={adding} onClick={() => setAdding(!adding)}>登记公开线索</button>
        </div>
      </div>
      {working && <p className="hint" role="status">{working}</p>}
      {adding && (
        <form style={{ display: "grid", gap: 8, marginBottom: 8 }} onSubmit={async (e) => {
          e.preventDefault();
          if (await onAdd(topic.trim(), evidence.trim())) {
            setTopic(""); setEvidence(""); setAdding(false);
          }
        }}>
          <label>公开兴趣或调查线索
            <input maxLength={160} aria-label="公开兴趣或调查线索" required value={topic}
              onChange={(e) => setTopic(e.target.value)} />
          </label>
          <label>公开依据
            <textarea maxLength={2000} aria-label="公开依据" rows={3} required value={evidence}
              onChange={(e) => setEvidence(e.target.value)} />
          </label>
          <div className="actions">
            <button type="submit" className="primary" disabled={busy || !topic.trim() || !evidence.trim()}>登记</button>
            <button type="button" disabled={busy} onClick={() => setAdding(false)}>收起</button>
          </div>
        </form>
      )}
      {!rows.length && <p className="hint">暂无有依据的自主选题，仍可手动策划。</p>}
      <div style={{ display: "grid", gap: 8 }}>
        {rows.map((row) => (
          <div key={row.id} className="panel" style={{ margin: 0 }}>
            <div className="panel-heading">
              <strong>{row.topic}</strong>
              <span className="hint">{row.source_label}{row.created_at > 0 && ` · ${formatRelativeTime(row.created_at)}`}</span>
            </div>
            <p>{row.reason}</p>
            <div className="actions">
              <button type="button" aria-expanded={expanded === row.id}
                onClick={() => setExpanded(expanded === row.id ? null : row.id)}>
                {expanded === row.id ? "收起选题依据" : "查看选题依据"}
              </button>
              {expanded === row.id && (
                <button type="button" className="primary" disabled={busy}
                  onClick={() => onSelect(row)}>{row.clip_id ? "转制原声工程" : "按此选题策划"}</button>
              )}
              {row.removable && (
                <button type="button" disabled={busy} onClick={() => onRemove(row.id)}>撤回线索</button>
              )}
            </div>
            {expanded === row.id && (
              <p className="quoted-text" style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>
                {row.evidence || "没有可展示的证据摘要"}
              </p>
            )}
          </div>
        ))}
      </div>
    </section>
  );
}
