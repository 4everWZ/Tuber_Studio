import { useCallback, useEffect, useState } from "react";
import { apiPost, apiRequest } from "@/shared/api/client";
import { errorMessage } from "@/shared/lib/errors";
import { dispatchControlSync } from "@/shared/ui/SessionOverrideBanner";
import { socialTime, type ExternalApprovalDispatch, type SocialOverview } from "./socialModel";
import styles from "./SocialPage.module.css";

interface ApprovalDiff {
  op_id: string;
  domain: string;
  target: string;
  title?: string;
  before?: unknown;
  after?: unknown;
  risk_tier?: string;
}

interface ApprovalItem {
  request_id: string;
  status: "pending" | "applied" | "cancelled" | "expired";
  scope: "persistent" | "session" | "schedule";
  max_risk_tier: string;
  preview_version: string;
  expires_at?: number | null;
  diffs: ApprovalDiff[];
  executable_op_ids: string[];
  resolved_by?: { channel?: string; method?: string; owner_uid?: string } | null;
  external_dispatches?: ExternalApprovalDispatch[];
}

const STATUS_LABELS: Record<string, string> = {
  pending: "待确认",
  applied: "已执行",
  cancelled: "已取消",
  expired: "已过期",
};

const SCOPE_LABELS: Record<string, string> = {
  persistent: "永久设置",
  session: "仅本次有效",
  schedule: "排班预设",
};

export function SocialApprovalPanel({ overview, busy }: { overview: SocialOverview; busy: boolean }) {
  const [approvals, setApprovals] = useState<ApprovalItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [acting, setActing] = useState(false);
  const [dispatchChannel, setDispatchChannel] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const eligibleChannels = (overview.channels || []).filter((ch) => {
    const eff = overview.effective_policy?.channels?.[ch.profile.id] || overview.policy.channels?.[ch.profile.id];
    return Boolean(
      ch.state === "connected"
      && ch.enabled
      && ch.owner_uid
      && eff?.approval_confirmations
      && eff?.capabilities?.includes("direct")
      && eff?.capabilities?.includes("proactive_direct")
    );
  });

  const refreshApprovals = useCallback(async () => {
    setLoading(true);
    try {
      const data = await apiRequest<{ approvals?: ApprovalItem[] }>("/api/v1/control/approvals", { method: "GET" });
      setApprovals(Array.isArray(data?.approvals) ? data.approvals : []);
      setError("");
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refreshApprovals();
    const onSync = () => { void refreshApprovals(); };
    window.addEventListener("tuber:control-sync", onSync);
    return () => window.removeEventListener("tuber:control-sync", onSync);
  }, [refreshApprovals]);

  async function dispatchToChannel(requestId: string) {
    setActing(true);
    setError("");
    setNotice("");
    try {
      const target = dispatchChannel || eligibleChannels[0]?.profile.id || "";
      const res = await apiPost("/api/v1/operations/social/approvals/{request_id}/dispatch", {
        pathParams: { request_id: requestId },
        body: { channel: target, ttl_seconds: 600 },
      });
      setNotice(`已派发到 ${res.channel}（${res.delivery_method === "inline_buttons" ? "按钮确认" : "确认码回复"}）`);
      await refreshApprovals();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setActing(false);
    }
  }

  async function resolveInWorkbench(item: ApprovalItem, action: "confirm" | "cancel") {
    setActing(true);
    setError("");
    setNotice("");
    try {
      if (action === "confirm") {
        await apiRequest(`/api/v1/control/previews/${encodeURIComponent(item.request_id)}/confirm`, {
          method: "POST",
          body: { selected_op_ids: item.executable_op_ids },
        });
        setNotice("已在工作台确认执行");
      } else {
        await apiRequest(`/api/v1/control/previews/${encodeURIComponent(item.request_id)}/cancel`, {
          method: "POST",
        });
        setNotice("已取消该审批请求");
      }
      dispatchControlSync({ domains: ["system"], action: action === "confirm" ? "applied" : "cancelled" });
      await refreshApprovals();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setActing(false);
    }
  }

  return (
    <section className={styles.card} aria-label="统一控制审批">
      <div className={styles.summary}>
        <h2>统一控制审批</h2>
        <button type="button" className="win-btn" disabled={busy || loading || acting} onClick={() => void refreshApprovals()}>
          刷新审批
        </button>
      </div>
      <p className={styles.minor}>
        工坊 Chat 确认胶囊与外部渠道按钮/确认码共享同一预览版本、风险分级与时效。高风险 T2 项仅限工作台手动操作。
      </p>
      {eligibleChannels.length > 0 && (
        <label>
          外部派发渠道
          <select
            value={dispatchChannel || eligibleChannels[0].profile.id}
            disabled={busy || acting}
            onChange={(event) => setDispatchChannel(event.target.value)}
          >
            {eligibleChannels.map((ch) => (
              <option key={ch.profile.id} value={ch.profile.id}>
                {ch.profile.name}（{ch.capabilities.includes("inline_buttons") ? "交互按钮" : "确认码"}）
              </option>
            ))}
          </select>
        </label>
      )}
      {error && <p className={styles.error} role="alert">{error}</p>}
      {notice && <p className={styles.minor} role="status">{notice}</p>}
      {!approvals.length ? (
        <p className={styles.minor}>{loading ? "正在加载审批列表…" : "暂无待批或近期控制审批。"}</p>
      ) : (
        <div className={styles.form}>
          {approvals.map((item) => (
            <div key={item.request_id} className={styles.card}>
              <div className={styles.summary}>
                <strong>{item.diffs.map((d) => d.title || d.target).join("、") || item.request_id}</strong>
                <span className={styles.badge}>
                  {STATUS_LABELS[item.status] || item.status} · {item.max_risk_tier} · {SCOPE_LABELS[item.scope] || item.scope}
                </span>
              </div>
              <p className={styles.minor}>
                版本 {item.preview_version.slice(0, 12)} · 有效期至 {socialTime(item.expires_at ?? undefined)}
                {item.resolved_by?.channel ? ` · 处理入口：${item.resolved_by.channel}` : ""}
              </p>
              {item.diffs.map((diff) => (
                <div key={diff.op_id} className={styles.minor}>
                  {diff.domain}.{diff.target}: {String(diff.before)} → {String(diff.after)}
                </div>
              ))}
              {(item.external_dispatches || []).map((d) => (
                <div key={d.grant_id} className={styles.minor}>
                  外部派发：{d.channel} · {d.delivery_method === "inline_buttons" ? "按钮" : "确认码"} · {d.state}
                </div>
              ))}
              {item.status === "pending" && (
                <div className={styles.actions}>
                  <button type="button" className="win-btn primary" disabled={busy || acting} onClick={() => void resolveInWorkbench(item, "confirm")}>
                    工作台确认
                  </button>
                  <button type="button" className="win-btn" disabled={busy || acting} onClick={() => void resolveInWorkbench(item, "cancel")}>
                    取消
                  </button>
                  {eligibleChannels.length > 0 && (
                    <button type="button" className="win-btn" disabled={busy || acting} onClick={() => void dispatchToChannel(item.request_id)}>
                      派发外部确认
                    </button>
                  )}
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </section>
  );
}
