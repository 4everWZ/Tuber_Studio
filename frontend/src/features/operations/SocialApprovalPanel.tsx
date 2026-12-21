import { useCallback, useEffect, useState, type FormEvent } from "react";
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

interface T2AllowedTarget {
  domain: "operations";
  target: string;
  title: string;
  risk_tier: "T2";
  scope: "persistent";
  current: boolean;
}

interface T2ApprovalItem {
  approval_id: string;
  request_id: string;
  status: "pending" | "applied" | "cancelled" | "expired" | "stale";
  domain: "operations";
  target: string;
  title: string;
  risk_tier: "T2";
  scope: "persistent";
  before: boolean;
  after: boolean;
  preview_version: string;
  expires_at: number;
  origin_source: string;
  origin_channel?: string;
  resolved_by?: { channel?: string; method?: string; owner_uid?: string } | null;
  resolution_reason?: string;
  external_dispatches?: ExternalApprovalDispatch[];
}

const STATUS_LABELS: Record<string, string> = {
  pending: "待确认",
  applied: "已执行",
  cancelled: "已取消",
  expired: "已过期",
  stale: "已失效",
};

const SCOPE_LABELS: Record<string, string> = {
  persistent: "永久设置",
  session: "仅本次有效",
  schedule: "排班预设",
};

export function SocialApprovalPanel({ overview, busy }: { overview: SocialOverview; busy: boolean }) {
  const [approvals, setApprovals] = useState<ApprovalItem[]>([]);
  const [t2Targets, setT2Targets] = useState<T2AllowedTarget[]>([]);
  const [t2Approvals, setT2Approvals] = useState<T2ApprovalItem[]>([]);
  const [selectedT2Target, setSelectedT2Target] = useState("browsing.top_level_auto_publish");
  const [selectedT2Value, setSelectedT2Value] = useState("true");
  const [confirmingT2, setConfirmingT2] = useState<{ approvalId: string; token: string; previewVersion: string; expectedValue: boolean } | null>(null);
  const [t2Ack, setT2Ack] = useState(false);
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
      const [t1Data, t2Data] = await Promise.all([
        apiRequest<{ approvals?: ApprovalItem[] }>("/api/v1/control/approvals", { method: "GET" }),
        apiRequest<{ allowed_targets?: T2AllowedTarget[]; approvals?: T2ApprovalItem[] }>("/api/v1/control/t2-approvals", { method: "GET" }).catch(() => ({ allowed_targets: [], approvals: [] })),
      ]);
      setApprovals(Array.isArray(t1Data?.approvals) ? t1Data.approvals : []);
      const targets = Array.isArray(t2Data?.allowed_targets) ? t2Data.allowed_targets : [];
      setT2Targets(targets);
      if (targets.length > 0 && !targets.some((item) => item.target === selectedT2Target)) {
        setSelectedT2Target(targets[0].target);
      }
      setT2Approvals(Array.isArray(t2Data?.approvals) ? t2Data.approvals : []);
      setError("");
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setLoading(false);
    }
  }, [selectedT2Target]);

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

  async function createT2Preview(event: FormEvent) {
    event.preventDefault();
    setActing(true);
    setError("");
    setNotice("");
    try {
      await apiRequest("/api/v1/control/t2-approvals", {
        method: "POST",
        body: {
          domain: "operations",
          target: selectedT2Target,
          value: selectedT2Value === "true",
          ttl_seconds: 180,
          reason: "工作台高危二次确认",
        },
      });
      setNotice("已生成受限 T2 预览，请在有效期内完成二次确认或派发至获准高危渠道。");
      await refreshApprovals();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setActing(false);
    }
  }

  async function startT2StudioConfirm(item: T2ApprovalItem) {
    setActing(true);
    setError("");
    setNotice("");
    try {
      const challenged = await apiRequest<{ second_confirm_token: string; preview_version: string; after: boolean }>(
        `/api/v1/control/t2-approvals/${encodeURIComponent(item.approval_id)}/challenge`,
        { method: "POST" }
      );
      setConfirmingT2({
        approvalId: item.approval_id,
        token: challenged.second_confirm_token,
        previewVersion: challenged.preview_version,
        expectedValue: challenged.after,
      });
      setT2Ack(false);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setActing(false);
    }
  }

  async function submitT2StudioConfirm() {
    if (!confirmingT2 || !t2Ack) return;
    setActing(true);
    setError("");
    setNotice("");
    try {
      await apiRequest(`/api/v1/control/t2-approvals/${encodeURIComponent(confirmingT2.approvalId)}/confirm`, {
        method: "POST",
        body: {
          preview_version: confirmingT2.previewVersion,
          expected_value: confirmingT2.expectedValue,
          confirm_token: confirmingT2.token,
        },
      });
      setConfirmingT2(null);
      setT2Ack(false);
      setNotice("高风险 T2 变更已完成二次确认并生效");
      dispatchControlSync({ domains: ["operations"], action: "applied", scope: "persistent" });
      await refreshApprovals();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setActing(false);
    }
  }

  async function cancelT2(approvalId: string) {
    setActing(true);
    setError("");
    setNotice("");
    try {
      await apiRequest(`/api/v1/control/t2-approvals/${encodeURIComponent(approvalId)}/cancel`, { method: "POST" });
      if (confirmingT2?.approvalId === approvalId) setConfirmingT2(null);
      setNotice("已取消高风险 T2 审批");
      await refreshApprovals();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setActing(false);
    }
  }

  async function dispatchT2ToChannel(item: T2ApprovalItem) {
    setActing(true);
    setError("");
    setNotice("");
    try {
      const target = item.origin_channel || dispatchChannel || eligibleChannels[0]?.profile.id || "";
      const res = await apiPost("/api/v1/operations/social/t2-approvals/{approval_id}/dispatch", {
        pathParams: { approval_id: item.approval_id },
        body: { channel: target, ttl_seconds: 180 },
      });
      setNotice(`已派发高风险 T2 二次确认到 ${res.channel}（${res.delivery_method === "inline_buttons" ? "按钮确认" : "T2 确认码"}）`);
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
        工坊 Chat 确认胶囊与外部渠道按钮/确认码共享同一预览版本、风险分级与时效。受限 T2 仅允许已注册运营自动发布与私信自动发送开关走二次确认；登录、凭据、换绑、清库及渠道自身授权仍在专页处理。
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

      <h3>常规待批操作（T1）</h3>
      {!approvals.length ? (
        <p className={styles.minor}>{loading ? "正在加载审批列表…" : "暂无待批或近期 T1 控制审批。"}</p>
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

      <h3>受限高危开关二次确认（T2）</h3>
      {t2Targets.length > 0 && (
        <form className={styles.form} onSubmit={(event) => void createT2Preview(event)}>
          <div className={styles.line}>
            <select aria-label="高危运营开关" value={selectedT2Target} disabled={busy || acting} onChange={(event) => setSelectedT2Target(event.target.value)}>
              {t2Targets.map((item) => (
                <option key={item.target} value={item.target}>
                  {item.title}（当前{item.current ? "开启" : "关闭"}）
                </option>
              ))}
            </select>
            <select aria-label="高危开关目标状态" value={selectedT2Value} disabled={busy || acting} onChange={(event) => setSelectedT2Value(event.target.value)}>
              <option value="true">设为开启</option>
              <option value="false">设为关闭</option>
            </select>
            <button type="submit" className="win-btn" disabled={busy || acting}>
              发起 T2 预览
            </button>
          </div>
        </form>
      )}
      {!t2Approvals.length ? (
        <p className={styles.minor}>暂无待批或近期受限 T2 高危确认。</p>
      ) : (
        <div className={styles.form}>
          {t2Approvals.map((item) => (
            <div key={item.approval_id} className={styles.card}>
              <div className={styles.summary}>
                <strong>{item.title}（operations.{item.target}）</strong>
                <span className={styles.badge}>
                  {STATUS_LABELS[item.status] || item.status} · T2 · 永久设置
                </span>
              </div>
              <p className={styles.minor}>
                {item.before ? "开启" : "关闭"} → {item.after ? "开启" : "关闭"} · 版本 {item.preview_version.slice(0, 12)} · 短时效至 {socialTime(item.expires_at)}
                {item.resolved_by?.channel ? ` · 处理入口：${item.resolved_by.channel}` : ""}
              </p>
              {(item.external_dispatches || []).map((d) => (
                <div key={d.grant_id} className={styles.minor}>
                  外部 T2 派发：{d.channel} · {d.delivery_method === "inline_buttons" ? "按钮" : "T2 确认码"} · {d.state}
                </div>
              ))}
              {item.status === "pending" && (
                confirmingT2?.approvalId === item.approval_id ? (
                  <div className={styles.form}>
                    <label className={styles.line} style={{ display: "flex" }}>
                      <input type="checkbox" checked={t2Ack} disabled={busy || acting} onChange={(event) => setT2Ack(event.target.checked)} />
                      我已核对目标与风险，确认一次性执行此 T2 永久变更
                    </label>
                    <div className={styles.actions}>
                      <button type="button" className="win-btn primary" disabled={busy || acting || !t2Ack} onClick={() => void submitT2StudioConfirm()}>
                        确认执行 T2 变更
                      </button>
                      <button type="button" className="win-btn" disabled={busy || acting} onClick={() => setConfirmingT2(null)}>
                        返回
                      </button>
                    </div>
                  </div>
                ) : (
                  <div className={styles.actions}>
                    <button type="button" className="win-btn primary" disabled={busy || acting} onClick={() => void startT2StudioConfirm(item)}>
                      工作台二次确认
                    </button>
                    <button type="button" className="win-btn" disabled={busy || acting} onClick={() => void cancelT2(item.approval_id)}>
                      取消 T2
                    </button>
                    {eligibleChannels.length > 0 && (
                      <button type="button" className="win-btn" disabled={busy || acting} onClick={() => void dispatchT2ToChannel(item)}>
                        派发外部 T2 确认
                      </button>
                    )}
                  </div>
                )
              )}
            </div>
          ))}
        </div>
      )}
    </section>
  );
}
