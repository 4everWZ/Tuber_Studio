import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { apiGet, apiPost, type OperationJsonResponse, type OperationRequestBody } from "@/shared/api/client";
import { useUnsavedGuard } from "@/shared/hooks/useUnsavedGuard";
import { useDisplayTimezone } from "@/shared/lib/displayTimezone";
import { errorMessage, safeMessage } from "@/shared/lib/errors";
import { formatTimestamp, parseEpoch } from "@/shared/lib/formatters";
import { useControlRefresh } from "@/shared/ui/SessionOverrideBanner";
import styles from "./OverviewPage.module.css";
import { formatCacheBytes } from "./types";

const endpoint = "/api/v1/system/backup-rotation";
const previewEndpoint = "/api/v1/system/backup-rotation/preview";
const applyEndpoint = "/api/v1/system/backup-rotation/apply";
type BackupStatus = OperationJsonResponse<typeof endpoint, "get">;
type Policy = BackupStatus["policy"];
type Request = OperationRequestBody<typeof previewEndpoint, "post">;
type Plan = OperationJsonResponse<typeof previewEndpoint, "post">;
type Preview = { plan: Plan; request: Request };
type CountKey = {
  [Key in keyof Policy]: Policy[Key] extends number ? Key : never;
}[keyof Policy];
type PolicyField = BackupStatus["policy_fields"][number] & { key: CountKey };
type Storage = Omit<BackupStatus, "policy_fields"> & { policy_fields: PolicyField[] };
type PolicyDraft = { enabled: boolean } & Record<CountKey, string>;
type PolicyForm = { original: Policy; draft: PolicyDraft };
const actionLabels = {
  keep: "保留",
  verify: "待校验",
  compress: "待压缩",
  remove: "可清理",
  blocked: "暂不可处理",
} as const;
const confirmationLabels = {
  rotate: "确认轮转",
  policy: "确认保存策略",
  pin: "确认保护",
  unpin: "确认取消保护",
} as const;

function draftPolicy(policy: Policy): PolicyForm {
  const { enabled, ...counts } = policy;
  return {
    original: policy,
    draft: {
      enabled,
      ...Object.fromEntries(Object.entries(counts).map(([key, value]) => [key, String(value)])),
    } as PolicyDraft,
  };
}

function samePolicy(a: Policy, b: Policy) {
  return Object.keys(a).length === Object.keys(b).length &&
    Object.entries(a).every(([key, value]) => b[key as keyof Policy] === value);
}

function isDirty(form: PolicyForm | null) {
  if (!form) return false;
  const { enabled, ...counts } = form.draft;
  return form.original.enabled !== enabled ||
    Object.entries(counts).some(([key, value]) => String(form.original[key as CountKey]) !== value);
}

function readPolicyFields(next: BackupStatus): PolicyField[] {
  if (!next.available) return [];
  const countKeys = Object.keys(next.policy).filter((key) => typeof next.policy[key as keyof Policy] === "number");
  const fields = next.policy_fields;
  if (!Array.isArray(fields) || fields.length !== countKeys.length ||
    new Set(fields.map(({ key }) => key)).size !== fields.length ||
    fields.some(({ key, label, minimum, maximum }) => !countKeys.includes(key) || !label ||
      !Number.isInteger(minimum) || !Number.isInteger(maximum) || minimum > maximum)) {
    throw new Error("未收到完整的备份策略字段");
  }
  return fields as PolicyField[];
}

export function BackupRotationPanel() {
  const timeZone = useDisplayTimezone();
  const [storage, setStorage] = useState<Storage | null>(null);
  const [form, setForm] = useState<PolicyForm | null>(null);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [pending, setPending] = useState("");
  const [readError, setReadError] = useState("");
  const [failure, setFailure] = useState("");
  const [result, setResult] = useState("");
  const inFlight = useRef(false);
  const confirmation = useRef<HTMLDivElement>(null);
  const dirty = isDirty(form);

  useUnsavedGuard("backup-rotation-panel", dirty);

  const acceptStatus = useCallback((next: BackupStatus, resetDraft = false) => {
    if (typeof next?.available !== "boolean" || !Array.isArray(next.items) || typeof next.policy?.enabled !== "boolean" ||
      typeof next.revision !== "string") {
      throw new Error("未收到完整的备份状态");
    }
    setStorage({ ...next, policy_fields: readPolicyFields(next) });
    setForm((current) => next.available && (resetDraft || !current || !isDirty(current))
      ? draftPolicy(next.policy) : current);
    setReadError("");
  }, []);

  const refresh = useCallback(async () => {
    if (inFlight.current) return;
    inFlight.current = true;
    setPending("正在读取备份状态…");
    try {
      acceptStatus(await apiGet(endpoint));
    } catch (error) {
      setReadError(`读取备份状态失败。请刷新重试。${errorMessage(error)}`);
    } finally {
      inFlight.current = false;
      setPending("");
    }
  }, [acceptStatus]);

  useEffect(() => {
    void refresh();
  }, [refresh]);
  useControlRefresh("system", refresh);

  useEffect(() => {
    if (!storage?.busy || pending || readError || preview) return;
    const timer = window.setTimeout(refresh, 2000);
    return () => window.clearTimeout(timer);
  }, [storage, pending, readError, preview, refresh]);

  useEffect(() => {
    if (!preview) return;
    confirmation.current?.focus();
    const timer = window.setTimeout(() => {
      setPreview(null);
      setFailure("预览已过期，请重新核对操作范围。");
    }, Math.max(0, parseEpoch(preview.plan.expires_at) - Date.now()));
    return () => window.clearTimeout(timer);
  }, [preview]);

  useEffect(() => {
    if (preview && storage && (!storage.available || storage.revision !== preview.request.revision)) {
      setPreview(null);
      setFailure("备份状态已变化，请重新预览。");
    }
  }, [preview, storage]);

  const policyChangedElsewhere = Boolean(form && storage && !samePolicy(form.original, storage.policy));
  const locked = Boolean(!storage?.available || storage.busy || pending || readError || preview);

  async function run(request: Request, confirmed?: Plan) {
    if (inFlight.current || !storage?.available || storage.busy || readError) return;
    inFlight.current = true;
    setPreview(null);
    setFailure("");
    setResult("");
    setPending("正在核对备份操作范围…");
    let reload = false;
    try {
      const plan = confirmed ?? await apiPost(previewEndpoint, { body: request });
      if (!plan?.token || !Array.isArray(plan.remove_ids) || parseEpoch(plan.expires_at) <= Date.now()) {
        throw new Error("未取得有效预览，请重新操作。");
      }
      if (!confirmed && request.action !== "pin") {
        setPreview({ plan, request });
        return;
      }
      setPending("正在执行备份操作…");
      const next = await apiPost(applyEndpoint, { body: { token: plan.token, confirm: true } });
      acceptStatus(next, request.action === "policy");
      const messages = {
        policy: "备份策略已保存。",
        pin: "回退点已保护。",
        unpin: "已取消保护。",
        rotate: "轮转已处理，请查看运行回执。",
      };
      setResult(messages[request.action]);
    } catch (error) {
      setFailure(`备份操作未完成。${errorMessage(error)}`);
      reload = true;
    } finally {
      inFlight.current = false;
      setPending("");
      if (reload) await refresh();
    }
  }

  function savePolicy(event: FormEvent) {
    event.preventDefault();
    if (locked || !form || !storage || !dirty || policyChangedElsewhere) return;
    const { draft } = form;
    const policy = { ...form.original, enabled: draft.enabled };
    for (const { key, label, minimum, maximum } of storage.policy_fields) {
      const value = Number(draft[key]);
      if (!draft[key].trim() || !Number.isInteger(value) || value < minimum || value > maximum) {
        setFailure(`请为${label}填写 ${minimum}–${maximum} 范围内的整数。`);
        return;
      }
      policy[key] = value;
    }
    void run({
      action: "policy",
      revision: storage.revision,
      policy,
    });
  }

  return (
    <section className={`win-group-box ${styles.groupSpacer}`} id="backup-rotation-panel" aria-labelledby="backup-rotation-title">
      <div className="panel-heading">
        <h2 id="backup-rotation-title">工作站备份与轮转</h2>
        <button type="button" disabled={Boolean(pending || preview)} onClick={() => {
          setFailure("");
          setResult("");
          void refresh();
        }}>刷新备份</button>
      </div>
      <p className="hint">管理部署前的数据库回退点，按保留策略校验、压缩和清理备份。保护的回退点将额外保留。</p>
      <div role="status" className="hint">
        {storage?.busy && !readError ? "后台正在轮转，完成后自动刷新…" : pending || result}
      </div>
      {readError && <p role="alert" className="error-text">{readError}</p>}
      {failure && <p role="alert" className="error-text">{failure}</p>}
      {storage?.error && <p role="alert" className="error-text">{safeMessage(storage.error)}</p>}
      {storage && !storage.available && <p className="hint">工作站备份目录当前不可用。</p>}
      {storage?.available && form && (
        <>
          <p>
            {storage.name} · {storage.items.length} 份回退点 · 占用 <strong>{formatCacheBytes(storage.total_bytes)}</strong>
            {" · "}{storage.policy.enabled ? "自动轮转已启用" : "自动轮转已关闭"}
          </p>
          <p className="hint">上次轮转 {formatTimestamp(storage.last_run, { timeZone, fallback: "暂无记录" })}</p>
          {storage.report && <p className="hint">{safeMessage(storage.report)}</p>}
          <form className={styles.backupPolicyForm} onSubmit={savePolicy}>
            <fieldset disabled={locked}>
              <legend>自动轮转与回退点保留策略</legend>
              <label className="check-field">
                <input type="checkbox" checked={form.draft.enabled} onChange={(event) => {
                  setForm({ ...form, draft: { ...form.draft, enabled: event.target.checked } });
                }} />启用自动轮转
              </label>
              <div className={styles.backupPolicyFields}>
                {storage.policy_fields.map(({ key, label, minimum, maximum }) => (
                  <label key={key}>
                    {label}
                    <input type="number" required min={minimum} max={maximum} step={1} value={form.draft[key]}
                      onChange={(event) => setForm({ ...form, draft: { ...form.draft, [key]: event.target.value } })} />
                  </label>
                ))}
              </div>
              <p className="hint">按 UTC 自然日、周、月各保留最近一份。填 0 可关闭对应周期的保留。保存策略不会立即清理备份。</p>
              {policyChangedElsewhere && <p role="alert" className="error-text">策略已由其他入口更新。请恢复为当前策略后重新编辑。</p>}
              <div className="actions">
                <button type="submit" disabled={!dirty || policyChangedElsewhere}>预览策略变更</button>
                <button type="button" disabled={!dirty} onClick={() => setForm(draftPolicy(storage.policy))}>恢复当前策略</button>
              </div>
            </fieldset>
          </form>
          <div className="panel-heading">
            <h3 id="backup-items-title">回退点</h3>
            <button type="button" disabled={locked || dirty || !storage.items.length}
              onClick={() => void run({ action: "rotate", revision: storage.revision })}>预览轮转与清理</button>
          </div>
          {dirty && <p className="hint">请先保存或恢复策略，再预览轮转。</p>}
          {storage.items.length === 0 && <p className="hint">暂无托管备份。</p>}
          {storage.items.map((item) => (
            <section key={item.id} data-backup-id={item.id} aria-label={item.id} className={styles.storageRow}>
              <div>
                <h3>{formatTimestamp(item.created_at, { timeZone, includeSeconds: true })} · {item.revision}</h3>
                <p className="hint">
                  {formatCacheBytes(item.size)} · {item.compressed ? "已压缩" : "未压缩"}
                  {" · "}{item.verified ? "校验通过" : "尚未验证"}
                  {item.pinned && " · 已保护"}
                  {" · "}{actionLabels[item.action]}
                </p>
                <p className="hint">{safeMessage(item.reason)}</p>
                {item.problem && <p role="alert" className="error-text">{safeMessage(item.problem)}</p>}
              </div>
              <button type="button" disabled={locked || Boolean(item.problem)}
                onClick={() => void run({ action: item.pinned ? "unpin" : "pin", id: item.id, revision: storage.revision })}>
                {item.pinned ? "取消保护" : "保护回退点"}
              </button>
            </section>
          ))}
          {preview && (
            <div ref={confirmation} tabIndex={-1} className={styles.backupPreview} role="group" aria-label="备份操作确认">
              <strong>{confirmationLabels[preview.request.action]}</strong>
              <p>{safeMessage(preview.plan.description)}</p>
              {preview.request.action === "policy" && preview.request.policy && (
                <>
                  <p>
                    自动轮转 {preview.request.policy.enabled ? "启用" : "关闭"}
                    {storage.policy_fields.map(({ key, label }) => ` · ${label} ${preview.request.policy?.[key]}`)}
                  </p>
                  <p>新策略下当前可清理 {preview.plan.remove_ids.length} 份已验证的备份。保存时不会删除，后续轮转会重新核对。</p>
                </>
              )}
              {preview.request.action === "unpin" &&
                <p>{preview.request.id} 取消保护后，此回退点将按保留策略参与后续轮转。</p>}
              {preview.request.action === "rotate" && (
                <p>预计清理 {preview.plan.remove_ids.length} 份备份，可释放 {formatCacheBytes(preview.plan.reclaimable_bytes)}。</p>
              )}
              {preview.plan.remove_ids.length > 0 && (
                <>
                  <ul className={styles.backupRemovalList}>
                    {preview.plan.remove_ids.map((id) => <li key={id}>{id}</li>)}
                  </ul>
                  {preview.request.action === "rotate" && <p>备份清理后无法撤销。</p>}
                </>
              )}
              <p className="hint">预览有效至 {formatTimestamp(preview.plan.expires_at, { timeZone, includeSeconds: true })}</p>
              <div className="actions">
                <button type="button" onClick={() => setPreview(null)}>取消</button>
                <button type="button" className={preview.plan.remove_ids.length ? "win-btn danger" : "win-btn"}
                  disabled={Boolean(pending || readError || storage.busy)}
                  onClick={() => void run(preview.request, preview.plan)}>{confirmationLabels[preview.request.action]}</button>
              </div>
            </div>
          )}
        </>
      )}
    </section>
  );
}
