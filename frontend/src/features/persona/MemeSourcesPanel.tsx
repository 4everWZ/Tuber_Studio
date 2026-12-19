import { useCallback, useEffect, useState, type FormEvent } from "react";
import { StatusPill, type StatusPillTone } from "@/shared";
import { apiRequest } from "@/shared/api/client";
import { emitWorkspaceIssue, errorMessage } from "@/shared/lib/errors";
import { SOURCE_KIND_LABELS, safeExternalUrl } from "@/shared/ui/MemePickerModal";
import styles from "./MemeGallery.module.css";
import type { MemeHarvesterConfig, MemeSourcesResponse, MemeSubscription, MemeSubscriptionKind } from "./types";

const DEFAULT_HARVESTER_CONFIG: MemeHarvesterConfig = {
  comment_harvest_enabled: true,
  default_sync_interval_hours: 12,
  meme_inbox_limit_mib: 512,
  meme_inbox_max_items: 200,
};

function formatSyncTime(ts?: number | null): string {
  if (!ts) return "尚未同步";
  const d = new Date(ts * 1000);
  return Number.isNaN(d.getTime()) ? String(ts) : d.toLocaleString("zh-CN", { hour12: false });
}

const SOURCE_TARGET_KIND_LABELS: Record<string, string> = {
  manifest: "标准清单",
  github_dir: "GitHub 目录",
  space_dynamic: "UP 主空间动态",
  article: "专栏文章",
  readlist: "文集",
};

const SOURCE_SYNC_STATUS_LABELS: Record<string, string> = {
  idle: "待同步",
  ok: "已同步",
  synced: "已同步",
  syncing: "同步中",
  running: "同步中",
  error: "同步失败",
  failed: "同步失败",
};

function sourceStatusTone(status?: string): StatusPillTone {
  if (status === "ok" || status === "synced") return "good";
  if (status === "error" || status === "failed") return "bad";
  if (status === "syncing" || status === "running") return "blue";
  return "neutral";
}

export function MemeSourcesPanel({ pending, runAction, setFeedback, onSync }: {
  pending: boolean;
  runAction: (action: () => Promise<void>) => Promise<void>;
  setFeedback: (feedback: { text: string; error: boolean }) => void;
  onSync: () => Promise<void>;
}) {
  // Sources & Harvester config state
  const [sources, setSources] = useState<MemeSubscription[]>([]);
  const [harvesterConfig, setHarvesterConfig] = useState<MemeHarvesterConfig>(DEFAULT_HARVESTER_CONFIG);
  const [sourcesLoading, setSourcesLoading] = useState(false);
  const [newSourceKind, setNewSourceKind] = useState<MemeSubscriptionKind>("remote_feed");
  const [newSourceTargetKind, setNewSourceTargetKind] = useState("manifest");
  const [newSourceName, setNewSourceName] = useState("");
  const [newSourceUrl, setNewSourceUrl] = useState("");
  const [newSourceInterval, setNewSourceInterval] = useState(12);
  const [newSourceAutoApprove, setNewSourceAutoApprove] = useState(false);
  const [newSourceLicenseName, setNewSourceLicenseName] = useState("");
  const [newSourceLicenseUrl, setNewSourceLicenseUrl] = useState("");
  const [newSourceLicenseNote, setNewSourceLicenseNote] = useState("");

  const refreshSources = useCallback(async () => {
    setSourcesLoading(true);
    try {
      const [sourcesRes, configRes] = await Promise.all([
        apiRequest<MemeSourcesResponse>("/api/v1/persona/memes/sources"),
        apiRequest<Partial<MemeHarvesterConfig>>("/api/v1/persona/memes/harvester/config").catch(() => null),
      ]);
      const list = Array.isArray(sourcesRes?.items)
        ? sourcesRes.items
        : Array.isArray(sourcesRes?.sources)
          ? sourcesRes.sources
          : [];
      setSources(list);
      const mergedConfig = {
        ...DEFAULT_HARVESTER_CONFIG,
        ...(sourcesRes?.config || {}),
        ...(configRes || {}),
      };
      setHarvesterConfig(mergedConfig);
    } catch (error) {
      const msg = errorMessage(error);
      emitWorkspaceIssue(msg, "#assets");
      setFeedback({ text: `订阅源读取失败：${msg}`, error: true });
    } finally {
      setSourcesLoading(false);
    }
  }, [setFeedback]);

  useEffect(() => { void refreshSources(); }, [refreshSources]);

  async function handleSaveHarvesterConfig(event: FormEvent) {
    event.preventDefault();
    await runAction(async () => {
      const updated = await apiRequest<MemeHarvesterConfig>("/api/v1/persona/memes/harvester/config", {
        method: "PUT",
        body: harvesterConfig,
      });
      setHarvesterConfig((prev) => ({ ...prev, ...updated }));
      setFeedback({ text: "采集与收件箱全局设置已保存。", error: false });
    });
  }

  async function handleSyncSources(sourceId?: string) {
    await runAction(async () => {
      const result = await apiRequest<{
        status?: string; error?: string; auto_approved?: number; added_inbox?: number; pending_vision?: number;
        sources?: { status?: string }[];
      }>("/api/v1/persona/memes/sources/sync", {
        method: "POST",
        body: sourceId ? { source_id: sourceId } : {},
      });
      await Promise.all([refreshSources(), onSync()]);
      const failed = result.status === "error" || Boolean(result.sources?.some((source) => source.status === "error"));
      setFeedback({
        text: failed ? `同步存在失败：${result.error || "请查看各来源错误记录"}` : `同步完成。自动入库 ${result.auto_approved ?? 0} 项，待审 ${result.added_inbox ?? 0} 项。`,
        error: failed,
      });
    });
  }

  async function handleAddSource(event: FormEvent) {
    event.preventDefault();
    if (!newSourceName.trim() || !newSourceUrl.trim()) {
      setFeedback({ text: "请填写订阅源名称与地址 / ID。", error: true });
      return;
    }
    await runAction(async () => {
      const body = {
              kind: newSourceKind,
              target_kind: newSourceTargetKind,
              name: newSourceName.trim(),
              url: newSourceUrl.trim(),
              sync_interval_hours: newSourceInterval,
              auto_approve: newSourceAutoApprove,
              license_name: newSourceLicenseName.trim(),
              license_url: newSourceLicenseUrl.trim(),
              license_note: newSourceLicenseNote.trim(),
            };
      await apiRequest("/api/v1/persona/memes/sources", {
        method: "POST",
        body,
      });
      setNewSourceName("");
      setNewSourceUrl("");
      setNewSourceAutoApprove(false);
      setNewSourceLicenseName("");
      setNewSourceLicenseUrl("");
      setNewSourceLicenseNote("");
      await refreshSources();
      setFeedback({ text: "已添加新的表情包订阅源。", error: false });
    });
  }

  return (
    <div role="tabpanel" aria-label="订阅源管理" className={styles.sourcesSection}>
          <section className={styles.subSection}>
            <div className="panel-heading">
              <h3>全局采集与收件箱策略</h3>
              <div className="actions">
                <button type="button" disabled={pending || sourcesLoading} onClick={() => void refreshSources()}>刷新订阅源</button>
                <button
                type="button"
                disabled={pending || sourcesLoading}
                onClick={() => void handleSyncSources()}
              >
                立即全部同步
                </button>
              </div>
            </div>
            <form onSubmit={(event) => void handleSaveHarvesterConfig(event)}>
              <label className="check-field">
                <input
                  type="checkbox"
                  name="comment_harvest_enabled"
                  checked={harvesterConfig.comment_harvest_enabled}
                  disabled={pending}
                  onChange={(event) =>
                    setHarvesterConfig((prev) => ({
                      ...prev,
                      comment_harvest_enabled: event.target.checked,
                    }))
                  }
                />
                <span>B 站评论区顺手捡图（仅复用已读取评论，零额外爬取）</span>
              </label>
              <div className="form-grid" style={{ marginTop: 10 }}>
                <label>
                  默认同步间隔（小时）
                  <input
                    type="number"
                    name="default_sync_interval_hours"
                    min={1}
                    max={168}
                    value={harvesterConfig.default_sync_interval_hours}
                    disabled={pending}
                    onChange={(event) =>
                      setHarvesterConfig((prev) => ({
                        ...prev,
                        default_sync_interval_hours: Math.max(1, Number(event.target.value) || 12),
                      }))
                    }
                  />
                </label>
                <label>
                  收件箱最大缓存（MiB，0 表示不限）
                  <input
                    type="number"
                    name="meme_inbox_limit_mib"
                    min={0}
                    max={8192}
                    value={harvesterConfig.meme_inbox_limit_mib}
                    disabled={pending}
                    onChange={(event) =>
                      setHarvesterConfig((prev) => ({
                        ...prev,
                        meme_inbox_limit_mib: Math.max(0, Number(event.target.value) || 0),
                      }))
                    }
                  />
                </label>
                <label>
                  收件箱最大条数（0 表示不限）
                  <input
                    type="number"
                    name="meme_inbox_max_items"
                    min={0}
                    max={10000}
                    value={harvesterConfig.meme_inbox_max_items}
                    disabled={pending}
                    onChange={(event) =>
                      setHarvesterConfig((prev) => ({
                        ...prev,
                        meme_inbox_max_items: Math.max(0, Number(event.target.value) || 0),
                      }))
                    }
                  />
                </label>
              </div>
              <div className="actions" style={{ marginTop: 10 }}>
                <button type="submit" className="primary" disabled={pending}>
                  保存设置
                </button>
              </div>
            </form>
          </section>

          <section className={styles.subSection}>
            <h3>添加订阅源</h3>
            <form onSubmit={(event) => void handleAddSource(event)} data-add-source-form="">
              <div className="form-grid">
                <label>
                  订阅源类型
                  <select
                    name="source_kind"
                    value={newSourceKind}
                    disabled={pending}
                    onChange={(event) => {
                      const nextKind = event.target.value as MemeSubscriptionKind;
                      setNewSourceKind(nextKind);
                      setNewSourceTargetKind(nextKind === "remote_feed" ? "manifest" : "space_dynamic");
                      setNewSourceAutoApprove(false);
                    }}
                  >
                    <option value="remote_feed">远程订阅源（GitHub / 远程清单）</option>
                    <option value="bilibili_creator">B 站二创追踪</option>
                  </select>
                </label>
                <label>
                  目标形态
                  <select
                    name="target_kind"
                    value={newSourceTargetKind}
                    disabled={pending}
                    onChange={(event) => setNewSourceTargetKind(event.target.value)}
                  >
                    {newSourceKind === "remote_feed" ? (
                      <>
                        <option value="manifest">标准清单 (manifest)</option>
                        <option value="github_dir">GitHub 目录 (github_dir)</option>
                      </>
                    ) : (
                      <>
                        <option value="space_dynamic">UP 主空间动态 (space_dynamic)</option>
                        <option value="article">专栏文章 (article)</option>
                        <option value="readlist">文集 (readlist)</option>
                      </>
                    )}
                  </select>
                </label>
              </div>
              <div className="form-grid">
                <label>
                  订阅源名称
                  <input
                    type="text"
                    name="source_name"
                    required
                    placeholder="例如 Aqua 二创图包"
                    value={newSourceName}
                    disabled={pending}
                    onChange={(event) => setNewSourceName(event.target.value)}
                  />
                </label>
                <label>
                  {newSourceKind === "remote_feed" ? "清单或 GitHub 目录 URL" : "UP 主链接 / UID / cv / rl"}
                  <input
                    type="text"
                    name="source_url"
                    required
                    placeholder={
                      newSourceKind === "remote_feed"
                        ? "https://github.com/owner/repo/tree/main/memes"
                        : "https://space.bilibili.com/12345 或 cv12345 / rl12345"
                    }
                    value={newSourceUrl}
                    disabled={pending}
                    onChange={(event) => setNewSourceUrl(event.target.value)}
                  />
                </label>
              </div>
              <div className="form-grid">
                <label>
                  同步间隔（小时）
                  <input
                    type="number"
                    name="sync_interval_hours"
                    min={1}
                    max={168}
                    value={newSourceInterval}
                    disabled={pending}
                    onChange={(event) => setNewSourceInterval(Math.max(1, Number(event.target.value) || 12))}
                  />
                </label>
                  <label>
                    许可名称（可选）
                    <input
                      type="text"
                      name="source_license_name"
                      placeholder="例如 CC-BY-4.0"
                      value={newSourceLicenseName}
                      disabled={pending}
                      onChange={(event) => setNewSourceLicenseName(event.target.value)}
                    />
                  </label>
              </div>
                <>
                  <div className="form-grid">
                    <label>
                      许可链接（可选）
                      <input
                        type="url"
                        name="source_license_url"
                        value={newSourceLicenseUrl}
                        disabled={pending}
                        onChange={(event) => setNewSourceLicenseUrl(event.target.value)}
                      />
                    </label>
                    <label>
                      许可备注（可选）
                      <input
                        type="text"
                        name="source_license_note"
                        value={newSourceLicenseNote}
                        disabled={pending}
                        onChange={(event) => setNewSourceLicenseNote(event.target.value)}
                      />
                    </label>
                  </div>
                  <label className="check-field" style={{ marginTop: 8 }}>
                    <input
                      type="checkbox"
                      name="auto_approve"
                      checked={newSourceAutoApprove}
                      disabled={pending}
                      onChange={(event) => setNewSourceAutoApprove(event.target.checked)}
                    />
                    <span>信任该来源，在保留逐图出处和许可后自动入库</span>
                  </label>
                  <p className="hint">来源信任仅用于入库。缺少许可或用途依据时转入待审；无法识别自动重试。外发许可仍逐图核验。</p>
                </>
              <div className="actions" style={{ marginTop: 10 }}>
                <button type="submit" className="primary" disabled={pending}>
                  添加订阅源
                </button>
              </div>
            </form>
          </section>

          <section className={styles.subSection}>
            <h3>已配置订阅源 ({sources.length})</h3>
            {sourcesLoading && sources.length === 0 ? (
              <p className="hint">正在读取订阅源…</p>
            ) : sources.length === 0 ? (
              <p className="hint">暂未配置远程订阅源或二创追踪。</p>
            ) : (
              <div className={styles.sourceList} data-sources-list="">
                {sources.map((src) => {
                  const safeUrl = safeExternalUrl(src.url);
                  return (
                    <article key={src.source_id} className={styles.sourceCard} data-source-id={src.source_id}>
                      <div className={styles.sourceCardHeader}>
                        <div className={styles.badgeRow} style={{ margin: 0 }}>
                          <strong>{src.name}</strong>
                          <StatusPill
                            tone="blue"
                            label={SOURCE_KIND_LABELS[src.kind] || src.kind}
                          />
                          <StatusPill
                            tone="neutral"
                            label={SOURCE_TARGET_KIND_LABELS[src.target_kind] || src.target_kind}
                          />
                          <StatusPill tone={src.auto_approve ? "good" : "amber"} label={src.auto_approve ? "可信来源 · 自动入库" : "待核准来源"} />
                          <StatusPill
                            tone={sourceStatusTone(src.last_status)}
                            label={
                              SOURCE_SYNC_STATUS_LABELS[src.last_status || "idle"] ||
                              src.last_status ||
                              "待同步"
                            }
                          />
                          {!src.enabled && <StatusPill tone="neutral" label="已停用" />}
                        </div>
                        <div className="actions">
                          <button type="button" disabled={pending} onClick={() => void runAction(async () => {
                            await apiRequest(`/api/v1/persona/memes/sources/${encodeURIComponent(src.source_id)}`,
                              { method: "PATCH", body: { auto_approve: !src.auto_approve } });
                            await Promise.all([refreshSources(), onSync()]);
                            setFeedback({ text: "来源信任策略已更新。", error: false });
                          })}>{src.auto_approve ? "取消来源信任" : "设为可信来源"}</button>
                          <button
                            type="button"
                            disabled={pending}
                            onClick={() =>
                              void runAction(async () => {
                                await apiRequest(
                                  `/api/v1/persona/memes/sources/${encodeURIComponent(src.source_id)}`,
                                  {
                                    method: "PATCH",
                                    body: { enabled: !src.enabled },
                                  }
                                );
                                await Promise.all([refreshSources(), onSync()]);
                                setFeedback({
                                  text: src.enabled ? `已禁用订阅源「${src.name}」。` : `已启用订阅源「${src.name}」。`,
                                  error: false,
                                });
                              })
                            }
                          >
                            {src.enabled ? "禁用" : "启用"}
                          </button>
                          <button
                            type="button"
                            disabled={pending || !src.enabled}
                            onClick={() => void handleSyncSources(src.source_id)}
                          >
                            立即同步
                          </button>
                          <button
                            type="button"
                            className="danger"
                            disabled={pending}
                            onClick={() => {
                              if (window.confirm(`确认删除订阅源「${src.name}」？`)) {
                                void runAction(async () => {
                                  await apiRequest(
                                    `/api/v1/persona/memes/sources/${encodeURIComponent(src.source_id)}`,
                                    { method: "DELETE" }
                                  );
                                  await Promise.all([refreshSources(), onSync()]);
                                  setFeedback({ text: `已删除订阅源「${src.name}」。`, error: false });
                                });
                              }
                            }}
                          >
                            删除
                          </button>
                        </div>
                      </div>
                      <p className="hint" style={{ margin: 0 }}>
                        {safeUrl ? (
                          <a href={safeUrl} target="_blank" rel="noopener noreferrer">
                            {src.url}
                          </a>
                        ) : (
                          <span>{src.url}</span>
                        )}
                        {" · "}间隔 {src.sync_interval_hours}h · 上次同步：{formatSyncTime(src.last_synced_at)}
                      </p>
                      <p className="hint">停用来源、解除信任或更新许可后，既有素材须重新核准使用范围。</p>
                      {src.last_error && (
                        <p className="hint error-text" style={{ margin: 0 }}>
                          同步错误：{src.last_error}
                        </p>
                      )}
                      <details>
                        <summary>来源许可与备注</summary>
                        <form key={JSON.stringify([src.license_name, src.license_url, src.license_note])}
                          onSubmit={(event) => {
                            event.preventDefault();
                            const form = new FormData(event.currentTarget);
                            void runAction(async () => {
                              await apiRequest(`/api/v1/persona/memes/sources/${encodeURIComponent(src.source_id)}`, {
                                method: "PATCH", body: Object.fromEntries(form),
                              });
                              await Promise.all([refreshSources(), onSync()]);
                              setFeedback({ text: "来源许可记录已保存。", error: false });
                            });
                          }}>
                          <div className="form-grid">
                            <label>许可名称<input name="license_name" defaultValue={src.license_name || ""} disabled={pending} /></label>
                            <label>许可链接<input name="license_url" type="url" defaultValue={src.license_url || ""} disabled={pending} /></label>
                          </div>
                          <label>许可备注<textarea name="license_note" rows={2} defaultValue={src.license_note || ""} disabled={pending} /></label>
                          <button type="submit" disabled={pending}>更新来源许可</button>
                        </form>
                      </details>
                    </article>
                  );
                })}
              </div>
            )}
          </section>
        </div>
  );
}
