import { useState } from "react";
import { apiPost } from "@/shared/api/client";
import { errorMessage } from "@/shared/lib/errors";

interface Campaign {
  id: string;
  title: string;
  status: string;
  reason?: string;
  draft_id?: number;
}

const labels: Record<string, string> = {
  available: "等待判断",
  blocked: "未参与",
  declined: "决定不参加",
  failed: "未能参与",
  confirmed: "已参与",
  rejected: "平台拒绝",
  uncertain: "待核对",
};

export function CampaignsPanel({ items, refresh }: { items: Campaign[]; refresh: () => Promise<void> }) {
  const [pending, setPending] = useState("");
  const [error, setError] = useState("");
  if (!items.length) return null;

  async function reconcile(id: string) {
    setPending(id);
    setError("");
    try {
      await apiPost("/api/v1/agent/observations/campaigns/{identity}/reconcile", {
        pathParams: { identity: id },
      });
      await refresh();
    } catch (err) {
      setError(errorMessage(err, "活动核对失败"));
    } finally {
      setPending("");
    }
  }

  return (
    <section className="win-group-box" aria-label="平台活动">
      <h2 className="win-group-title">平台活动</h2>
      {items.map((item) => (
        <div key={item.id} className="actions">
          <strong>{item.title}</strong>
          <span>{labels[item.status] ?? item.status}</span>
          {item.reason && <span className="hint">{item.reason}</span>}
          {item.draft_id && <a href="#dynamics">查看感想草稿 #{item.draft_id}</a>}
          {item.status === "uncertain" && (
            <button type="button" disabled={!!pending} onClick={() => void reconcile(item.id)}>
              {pending === item.id ? "核对中…" : "核对原回执"}
            </button>
          )}
        </div>
      ))}
      {error && <p role="alert">{error}</p>}
    </section>
  );
}
