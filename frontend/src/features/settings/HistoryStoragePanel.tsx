import { useCallback, useEffect, useRef, useState } from "react";
import { apiGet, apiPost, type OperationJsonResponse, type OperationRequestBody } from "@/shared/api/client";
import { useDisplayTimezone } from "@/shared/lib/displayTimezone";
import { errorMessage, safeMessage } from "@/shared/lib/errors";
import { formatTimestamp, parseEpoch } from "@/shared/lib/formatters";
import styles from "./OverviewPage.module.css";
import { formatCacheBytes } from "./types";
import { DraftDispositionsPanel } from "./DraftDispositionsPanel";

const endpoint = "/api/v1/system/history-storage";
const previewEndpoint = "/api/v1/system/history-storage/preview";
type Storage = OperationJsonResponse<typeof endpoint, "get">;
type Domain = Storage["items"][number];
type Action = OperationRequestBody<typeof previewEndpoint, "post">["action"];
type Plan = OperationJsonResponse<typeof previewEndpoint, "post">;
type Preview = Plan & { domain: string; action: Action };
const labels = { archive: "归档", restore: "恢复", prune: "清理", enable_prune: "启用自动清理", disable_prune: "停止自动清理" } as const;

export function HistoryStoragePanel() {
  const timeZone = useDisplayTimezone();
  const [storage, setStorage] = useState<Storage | null>(null);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [pending, setPending] = useState("");
  const [readError, setReadError] = useState("");
  const [failure, setFailure] = useState("");
  const [result, setResult] = useState("");
  const [retention, setRetention] = useState<Record<string, number>>({});
  const inFlight = useRef(false);

  const refresh = useCallback(async () => {
    if (inFlight.current) return;
    inFlight.current = true;
    setPending("正在读取存储状态…");
    try {
      const next = await apiGet(endpoint);
      if (!Array.isArray(next?.items)) throw new Error("未收到完整的存储概览");
      setStorage(next);
      setReadError("");
    } catch (error) {
      setReadError(`读取失败，请刷新重试。${errorMessage(error)}`);
    } finally {
      inFlight.current = false;
      setPending("");
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  useEffect(() => {
    if (!storage?.busy || pending || readError) return;
    const timer = window.setTimeout(refresh, 2000);
    return () => window.clearTimeout(timer);
  }, [storage, pending, readError, refresh]);

  useEffect(() => {
    if (!preview) return;
    const timer = window.setTimeout(() => {
      setPreview(null);
      setFailure("预览已过期，请重新预览清理范围。");
    }, Math.max(0, parseEpoch(preview.expires_at) - Date.now()));
    return () => window.clearTimeout(timer);
  }, [preview]);

  async function run(item: Domain, action: Action, confirmed?: Preview) {
    if (inFlight.current || storage?.busy || readError || (confirmed && confirmed.domain !== item.id)) return;
    inFlight.current = true;
    setPreview(null);
    setFailure("");
    setResult("");
    setPending(`正在核对${item.name}的${labels[action]}范围…`);
    let reload = true;
    try {
      const plan: Plan = confirmed ?? await apiPost(previewEndpoint, { body: {
        domain: item.id, action,
        ...(action === "enable_prune" ? { retention_days: retention[item.id] ?? item.retention_days ?? 7 } : {}),
      } });
      if (!plan?.token || !Number.isInteger(plan.count)) throw new Error("未收到完整的操作预览");
      if (plan.count <= 0) {
        setResult(`${item.name}暂无可${labels[action]}的记录。`);
        return;
      }
      if (parseEpoch(plan.expires_at) <= Date.now()) {
        throw new Error("预览已过期，请重新操作。");
      }
      if ((action === "prune" || action === "enable_prune") && !confirmed) {
        setPreview({ ...plan, domain: item.id, action });
        reload = false;
        return;
      }
      setPending(`正在${labels[action]}${item.name}…`);
      const { processed } = await apiPost("/api/v1/system/history-storage/apply", {
        body: { token: plan.token, confirm: true },
      });
      if (!Number.isInteger(processed) || processed < 0) throw new Error("请刷新并核对处理结果");
      setResult(`${item.name}本次${labels[action]}已处理 ${processed} 条。`);
    } catch (error) {
      setFailure(`${item.name}${labels[action]}未完成。${errorMessage(error)}`);
    } finally {
      inFlight.current = false;
      setPending("");
      if (reload) await refresh();
    }
  }

  const locked = Boolean(pending || storage?.busy || readError || preview);
  return (
    <section className={`win-group-box ${styles.groupSpacer}`} id="history-storage-panel"
      aria-labelledby="history-storage-title">
      <div className="panel-heading">
        <h2 id="history-storage-title">Agent 历史存储</h2>
        <button type="button" disabled={Boolean(pending || preview)} onClick={() => {
          setFailure("");
          setResult("");
          void refresh();
        }}>
          刷新存储
        </button>
      </div>
      {storage && (
        <>
          <p className="hint">
            最近 {storage.hot_days} 天的记录保留在原处。
            {storage.automatic ? "符合条件的旧记录自动无损归档。未启用自动清理的记录不自动删除。" : "自动归档已关闭。"}
            归档保留来源和回执，查看时按需还原。
            {storage.automatic && `手动恢复后，该类记录暂停自动归档 ${storage.hot_days} 天。`}
          </p>
          <p>
            数据库文件 <strong>{formatCacheBytes(storage.database_bytes)}</strong>
            {" · "}其中可复用 <strong>{formatCacheBytes(storage.reusable_bytes)}</strong>
            {" · "}写入日志 {formatCacheBytes(storage.wal_bytes)}
            {Object.keys(storage.allocated_pages ?? {}).length > 0 && (
              <span className="hint"><br />库内已用页（已计入库文件）{" "}
                {Object.entries(storage.allocated_pages ?? {}).map(([label, bytes]) =>
                  label + " " + formatCacheBytes(bytes)).join(" · ")}
              </span>
            )}
          </p>
          <p className="hint">
            后续写入可使用这些空闲空间，归档后文件大小不一定立即减小。
            {storage.last_run != null && ` 上次处理 ${formatTimestamp(storage.last_run, { timeZone })}`}
          </p>
        </>
      )}
      <div role="status" className="hint">
        {storage?.busy && !readError ? "后台正在处理，完成后自动刷新…" : pending || result}
      </div>
      {readError && <p role="alert" className="error-text">{readError}</p>}
      {failure && <p role="alert" className="error-text">{failure}</p>}
      {storage?.error && <p role="alert" className="error-text">{safeMessage(storage.error)}</p>}
      {storage?.items.length === 0 && <p className="hint">当前没有可管理的历史记录。</p>}
      {storage?.items.map((item) => (
        <section key={item.id} aria-label={item.name} className={styles.storageRow} data-domain={item.id}>
          <div>
            <h3>{item.name}</h3>
            <p className="hint">
              可归档 {item.eligible} 条 · 已归档 {item.archived} 条 · 可清理 {item.prunable} 条
            </p>
            {item.archived > 0 && (
              <p className="hint">归档前 {formatCacheBytes(item.original_bytes)} · 归档后 {formatCacheBytes(item.stored_bytes)}</p>
            )}
            {item.error && <p role="alert" className="error-text">{safeMessage(item.error)}</p>}
          </div>
          <div className="actions">
            <button type="button" disabled={locked || !!item.error || !item.eligible} onClick={() => void run(item, "archive")}>归档</button>
            <button type="button" disabled={locked || !!item.error || !item.archived} onClick={() => void run(item, "restore")}>恢复</button>
            <button type="button" disabled={locked || !!item.error || !item.prunable} onClick={() => void run(item, "prune")}>预览清理</button>
            {item.supports_automatic_prune && (
              <>
                <label>保留天数 <input type="number" min={1} max={365} step={1} disabled={locked || !!item.error}
                  value={retention[item.id] ?? item.retention_days ?? 7}
                  onChange={(event) => setRetention((previous) => ({ ...previous, [item.id]: event.target.valueAsNumber }))} /></label>
                <button type="button" disabled={locked || !!item.error || !Number.isInteger(retention[item.id] ?? item.retention_days ?? 7) || (retention[item.id] ?? item.retention_days ?? 7) < 1 || (retention[item.id] ?? item.retention_days ?? 7) > 365}
                  onClick={() => void run(item, "enable_prune")}>
                  {item.automatic_prune ? "调整自动清理" : "启用自动清理"}
                </button>
                {item.automatic_prune && <button type="button" disabled={locked || !!item.error} onClick={() => void run(item, "disable_prune")}>停止自动清理</button>}
              </>
            )}
          </div>
          {item.supports_automatic_prune && <p className="hint">已淘汰的自主草稿可立即压缩，淘汰满 {item.retention_days ?? 7} 天后才可清理。自动清理{item.automatic_prune ? "已启用" : "未启用"}。</p>}
          {preview?.domain === item.id && (
            <div className={styles.prunePreview} role="group" aria-label="清理确认">
              <strong>{preview.action === "prune" ? `将清理${item.name}中的 ${preview.count} 条冗余记录` : `将启用${item.name}的自动到期清理`}</strong>
              <p>{preview.description}</p>
              <p className="hint">清理后无法撤销。预览有效至 {formatTimestamp(preview.expires_at, { timeZone, includeSeconds: true })}</p>
              <div className="actions">
                <button type="button" onClick={() => setPreview(null)}>取消</button>
                <button type="button" className="win-btn danger" onClick={() => void run(item, preview.action, preview)}>{preview.action === "prune" ? "确认清理" : "确认启用自动清理"}</button>
              </div>
            </div>
          )}
        </section>
      ))}
      {storage?.items.some((item) => item.id === "retired_drafts") && <DraftDispositionsPanel />}
    </section>
  );
}
