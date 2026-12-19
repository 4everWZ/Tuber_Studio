import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { apiDelete, apiGet, apiPut, apiRequest } from "@/shared/api/client";
import { emitWorkspaceIssue, errorMessage } from "@/shared/lib/errors";
import { useAppSession } from "@/shared/hooks/useAppSession";
import {
  usageScopeLabel,
  memeAvailable,
  type MemeAsset,
  type MemeListResponse,
  type MemeUsageScope,
} from "@/shared/ui/MemePickerModal";
import { MemeCard, InboxCard, MemeRetryPanel, MEME_EMOTIONS, formatBytesText, makeInboxDraft, type InboxDraft, type CurationAction, type InboxAction } from "./MemeGalleryCards";
import { MemeSourcesPanel } from "./MemeSourcesPanel";
import styles from "./MemeGallery.module.css";
import { INTERACTION_FIELDS, type MemeLabelPatch } from "./MemeLabelEditor";
import type {
  MemeInboxItem,
  MemeInboxResponse,
  MemeUploadPayload,
} from "./types";

const MAX_UPLOAD_BYTES = 8 * 1024 * 1024;

type GalleryTab = "gallery" | "inbox" | "sources";
type UsageScopeFilter = "all" | MemeUsageScope;
type GalleryFilter = "all" | "favorite" | "frequent" | "aqua" | "restricted";
type InboxFilter = "pending" | "history";
type PrivateTarget = { id: string; label: string };
interface BatchItem {
  file: File;
  importId: string;
  done: boolean;
}

interface UploadFailure {
  name: string;
  message: string;
}

function readImageBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error("图片文件读取失败，请重新选择。"));
    reader.onload = () => {
      const result = typeof reader.result === "string" ? reader.result.split(",", 2)[1] : null;
      if (result) resolve(result);
      else reject(new Error("图片文件未能读取为有效内容。"));
    };
    reader.readAsDataURL(file);
  });
}

function parseTags(raw: string): string[] {
  return raw
    .split(/[,，、\n]/u)
    .map((tag) => tag.trim())
    .filter(Boolean);
}

export function MemeGallery({ onChange }: { onChange?: () => void }) {
  const [activeTab, setActiveTab] = useState<GalleryTab>("gallery");
  const { status } = useAppSession();
  const currentCharacterId = status?.character?.id;
  const [characterId, setCharacterId] = useState("");

  // Formal gallery state
  const [items, setItems] = useState<MemeAsset[]>([]);
  const [loading, setLoading] = useState(true);
  const [loaded, setLoaded] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [pending, setPending] = useState(false);
  const [stateText, setStateText] = useState("正在读取图库…");
  const [feedback, setFeedback] = useState<{ text: string; error: boolean }>({ text: "", error: false });
  const [failures, setFailures] = useState<UploadFailure[]>([]);
  const [filterText, setFilterText] = useState("");
  const [activeTagFilter, setActiveTagFilter] = useState("");
  const [usageScopeFilter, setUsageScopeFilter] = useState<UsageScopeFilter>("all");
  const [galleryFilter, setGalleryFilter] = useState<GalleryFilter>("all");

  // Upload form state
  const [batch, setBatch] = useState<BatchItem[]>([]);
  const [uploadTitle, setUploadTitle] = useState("");
  const [uploadTags, setUploadTags] = useState("");
  const [uploadDescription, setUploadDescription] = useState("");
  const [uploadUsageScope, setUploadUsageScope] = useState<MemeUsageScope>("all_channels");
  const [privateTarget, setPrivateTarget] = useState("");
  const [privateTargets, setPrivateTargets] = useState<PrivateTarget[]>([]);
  const [privateTargetsError, setPrivateTargetsError] = useState("");
  const [emotions, setEmotions] = useState<string[]>(["idle"]);
  const [author, setAuthor] = useState("");
  const [licenseName, setLicenseName] = useState("");
  const [sourceUrl, setSourceUrl] = useState("");
  const [licenseUrl, setLicenseUrl] = useState("");
  const [sourceRevision, setSourceRevision] = useState("");
  const [sourceNote, setSourceNote] = useState("");
  const [licenseNote, setLicenseNote] = useState("");

  // Inbox state
  const [inboxItems, setInboxItems] = useState<MemeInboxItem[]>([]);
  const [inboxCache, setInboxCache] = useState<MemeInboxResponse["cache"] | null>(null);
  const [inboxPendingVisionCount, setInboxPendingVisionCount] = useState(0);
  const [retries, setRetries] = useState<NonNullable<MemeInboxResponse["retries"]>>([]);
  const [inboxFilter, setInboxFilter] = useState<InboxFilter>("pending");
  const [inboxDrafts, setInboxDrafts] = useState<Record<string, InboxDraft>>({});
  const [selectedInboxIds, setSelectedInboxIds] = useState<string[]>([]);
  const [inboxLoading, setInboxLoading] = useState(false);

  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const sequenceRef = useRef(0);

  const refresh = useCallback(async () => {
    const seq = ++sequenceRef.current;
    setLoading(true);
    setLoadError("");
    setStateText("正在读取图库…");
    try {
      const result = await apiGet<"/api/v1/persona/memes", MemeListResponse>("/api/v1/persona/memes", {
        query: { character: currentCharacterId },
      });
      if (seq !== sequenceRef.current) return;
      const listItems = Array.isArray(result.items) ? result.items : [];
      setItems(listItems);
      setCharacterId(result.character_id || currentCharacterId || "");
      setStateText(
        `${listItems.length} 张图片 · ${listItems.filter((item) => memeAvailable(item)).length} 张可用`
      );
    } catch (error) {
      if (seq !== sequenceRef.current) return;
      const msg = errorMessage(error);
      emitWorkspaceIssue(msg, "#assets");
      setLoadError(msg);
      setStateText(`图库读取失败：${msg}`);
      setItems([]);
    } finally {
      if (seq === sequenceRef.current) {
        setLoading(false);
        setLoaded(true);
      }
    }
  }, [currentCharacterId]);

  const refreshInbox = useCallback(async (silent = false) => {
    if (!silent) setInboxLoading(true);
    try {
      const res = await apiRequest<MemeInboxResponse>("/api/v1/persona/memes/inbox?status=all");
      const list = Array.isArray(res?.items) ? res.items : [];
      setInboxItems(list);
      setInboxCache(res?.cache ?? null);
      setInboxPendingVisionCount(typeof res?.pending_vision_count === "number" ? res.pending_vision_count : 0);
      setRetries(res.retries ?? []);
      setInboxDrafts((prev) => {
        const next: Record<string, InboxDraft> = {};
        for (const item of list) {
          next[item.item_id] = prev[item.item_id] ?? makeInboxDraft(item);
        }
        return next;
      });
      setSelectedInboxIds((prev) => prev.filter((id) => list.some((item) => item.item_id === id &&
        item.status !== "ignored" && item.status !== "rejected")));
    } catch (error) {
      if (!silent) {
        const msg = errorMessage(error);
        emitWorkspaceIssue(msg, "#assets");
        setFeedback({ text: `待审收件箱读取失败：${msg}`, error: true });
      }
    } finally {
      if (!silent) setInboxLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
    void refreshInbox(true);
  }, [refresh, refreshInbox]);

  useEffect(() => {
    if (activeTab === "inbox") {
      void refreshInbox(false);
    }
  }, [activeTab, refreshInbox]);

  useEffect(() => {
    let mounted = true;
    setPrivateTargets([]);
    setPrivateTarget("");
    setPrivateTargetsError("");
    void apiRequest<{ items?: PrivateTarget[] }>("/api/v1/persona/memes/private-targets")
      .then((result) => { if (mounted) setPrivateTargets(result.items || []); })
      .catch((error) => { if (mounted) setPrivateTargetsError(errorMessage(error)); });
    return () => { mounted = false; };
  }, [currentCharacterId, status?.account_id]);

  async function runAction(work: () => Promise<void>) {
    if (pending) return;
    setPending(true);
    try {
      await work();
      onChange?.();
    } catch (error) {
      const msg = errorMessage(error);
      emitWorkspaceIssue(msg, "#assets");
      setFeedback({ text: msg, error: true });
    } finally {
      setPending(false);
    }
  }

  async function retagGallery(assetIds?: string[]) {
    await runAction(async () => {
      setFeedback({ text: "正在按真实帧重新分析表情…", error: false });
      const result = await apiRequest<{ updated: number; failed: number; remaining: number; errors?: { error: string }[] }>(
        "/api/v1/persona/memes/retag-batch", {
          method: "POST", body: { only_missing: !assetIds, limit: assetIds?.length || 20, ...(assetIds ? { asset_ids: assetIds } : {}) },
        },
      );
      await refresh();
      await refreshInbox(true);
      setFeedback({ text: `重标 ${result.updated} 张，失败 ${result.failed} 张，剩余 ${result.remaining} 张。${result.errors?.[0]?.error || ""}`,
        error: result.failed > 0 });
    });
  }

  async function importPack(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    data.set("auto_approve", data.has("auto_approve") ? "true" : "false");
    await runAction(async () => {
      const result = await apiRequest<{ accepted: number; skipped: number; auto_approved?: number; added_inbox?: number; pending_vision?: number }>("/api/v1/persona/memes/import-pack", {
        method: "POST", body: data,
      });
      await Promise.all([refresh(), refreshInbox()]);
      setFeedback({ text: `图包已处理：自动入库 ${result.auto_approved ?? 0} 张，待审 ${result.added_inbox ?? 0} 张，等待视觉处理 ${result.pending_vision ?? 0} 张，跳过 ${result.skipped} 张。`, error: false });
      form.reset();
    });
  }

  function resetUploadForm() {
    setBatch([]);
    setUploadTitle("");
    setUploadTags("");
    setUploadDescription("");
    setUploadUsageScope("all_channels");
    setPrivateTarget("");
    setEmotions(["idle"]);
    setAuthor("");
    setLicenseName("");
    setSourceUrl("");
    setLicenseUrl("");
    setSourceRevision("");
    setSourceNote("");
    setLicenseNote("");
    if (fileInputRef.current) fileInputRef.current.value = "";
  }

  async function handleUploadSubmit(event: FormEvent) {
    event.preventDefault();
    if (!batch.some((item) => !item.done)) return;
    if (emotions.length === 0) {
      setFeedback({ text: "请至少选择一种情绪。", error: true });
      return;
    }

    const common = {
      tags: parseTags(uploadTags),
      description: uploadDescription.trim(),
      action_description: "",
      emotion_progression: "",
      interaction_direction: "",
      relationship_context: "",
      usage_scope: privateTarget ? "interaction_only" as const : uploadUsageScope,
      ...(privateTarget ? { private_target: privateTarget } : {}),
      emotions,
      source: {
        kind: "user_upload" as const,
        author: author.trim(),
        author_id: "",
        url: sourceUrl.trim(),
        revision: sourceRevision.trim(),
        note: sourceNote.trim(),
      },
      license: {
        name: licenseName.trim(),
        url: licenseUrl.trim(),
        note: licenseNote.trim(),
      },
    };

    await runAction(async () => {
      const nextFailures: UploadFailure[] = [];
      setFailures([]);

      for (const [index, item] of batch.entries()) {
        if (item.done) continue;
        const { file } = item;
        setFeedback({ text: `正在导入第 ${index + 1}／${batch.length} 张`, error: false });
        try {
          if (file.size > MAX_UPLOAD_BYTES) throw new Error("图片超过 8 MiB。");
          const title =
            (batch.length === 1 && uploadTitle.trim()) ||
            file.name.replace(/\.[^.]+$/u, "").trim().slice(0, 120) ||
            "未命名图片";
          const content_base64 = await readImageBase64(file);
          await apiRequest<MemeAsset, MemeUploadPayload>("/api/v1/persona/memes", {
            method: "POST",
            body: {
              ...common,
              title,
              import_id: item.importId,
              content_base64,
            },
          });
          item.done = true;
        } catch (error) {
          const msg = errorMessage(error);
          emitWorkspaceIssue(msg, "#assets");
          nextFailures.push({ name: file.name, message: msg });
        }
      }

      if (batch.some((item) => item.done)) {
        await Promise.all([refresh(), refreshInbox(true)]);
      }
      if (nextFailures.length === 0) {
        const count = batch.length;
        resetUploadForm();
        setFeedback({ text: `已导入 ${count} 张图片。`, error: false });
      } else if (batch.length === 1) {
        setFeedback({ text: nextFailures[0].message, error: true });
      } else {
        setFeedback({
          text: `已导入 ${batch.length - nextFailures.length} 张，${nextFailures.length} 张失败。再次上传时只重试失败项。`,
          error: true,
        });
        setFailures(nextFailures);
      }
    });
  }

  async function handleApproveInboxItem(item: MemeInboxItem, draft: InboxDraft) {
    await runAction(async () => {
      await apiRequest(`/api/v1/persona/memes/inbox/${encodeURIComponent(item.item_id)}/approve`, {
        method: "POST",
        body: {
          title: draft.title.trim() || item.title,
          tags: parseTags(draft.tagsText).slice(0, 12),
          emotions: draft.emotions.length > 0 ? draft.emotions : ["idle"],
          description: draft.description.trim(),
          interaction_labels: draft.interaction_labels,
          usage_scope: draft.usage_scope,
          ...(draft.license_name.trim() ? { license_name: draft.license_name.trim(), license_url: draft.license_url.trim(), license_note: draft.license_note.trim() } : {}),
        },
      });
      await Promise.all([refreshInbox(true), refresh()]);
      setFeedback({ text: `已批准「${draft.title.trim() || item.title}」进入正式图库。`, error: false });
    });
  }

  async function handleInboxAction(item: MemeInboxItem, action: InboxAction) {
    await runAction(async () => {
      await apiRequest(`/api/v1/persona/memes/inbox/${encodeURIComponent(item.item_id)}/${action}`, {
        method: "POST",
        body: {},
      });
      await refreshInbox(true);
      const label = { ignore: "已忽略本次", reject: "已禁止再次采集", restore: "已撤销处理，请重新核准" }[action];
      setFeedback({ text: `${label}「${item.title || item.item_id}」。`, error: false });
    });
  }

  async function handleBatchInbox(action: "approve" | "ignore" | "reject") {
    if (selectedInboxIds.length === 0) return;
    await runAction(async () => {
      const edits = Object.fromEntries(selectedInboxIds.flatMap((id) => {
        const draft = inboxDrafts[id];
        return draft ? [[id, {
          title: draft.title.trim(), tags: parseTags(draft.tagsText), emotions: draft.emotions,
          description: draft.description.trim(), interaction_labels: draft.interaction_labels, usage_scope: draft.usage_scope,
          ...(draft.license_name.trim() ? { license_name: draft.license_name.trim(), license_url: draft.license_url.trim(), license_note: draft.license_note.trim() } : {}),
        }]] : [];
      }));
      const result = await apiRequest<{ succeeded: string[]; failed: { item_id: string; error: string }[] }>("/api/v1/persona/memes/inbox/batch", {
        method: "POST",
        body: {
          action,
          item_ids: selectedInboxIds,
          ...(action === "approve" ? { edits } : {}),
        },
      });
      const count = result.succeeded?.length ?? selectedInboxIds.length;
      const failures = result.failed || [];
      setSelectedInboxIds(failures.map((item) => item.item_id));
      await Promise.all([refreshInbox(true), action === "approve" ? refresh() : Promise.resolve()]);
      setFeedback({
        text: ({ approve: `已批量批准 ${count} 条入库。`, ignore: `已忽略本次 ${count} 条候选。`, reject: `已禁止再次采集 ${count} 条候选。` }[action])
          + (failures.length ? `失败 ${failures.length} 条：${failures[0].error}` : ""),
        error: failures.length > 0,
      });
    });
  }

  async function curate(asset: MemeAsset, action: CurationAction, group?: string) {
    await runAction(async () => {
      if (!characterId || (currentCharacterId && characterId !== currentCharacterId)) throw new Error("角色尚未就绪，请刷新图库后重试。");
      await apiRequest(`/api/v1/persona/memes/${encodeURIComponent(asset.asset_id)}/curation`, {
        method: "POST", body: { character_id: characterId, action, ...(group !== undefined ? { group } : {}) },
      });
      await refresh();
      setFeedback({ text: `「${asset.title}」已更新。`, error: false });
    });
  }

  const allTagCounts = useMemo(() => {
    const counts = new Map<string, number>();
    for (const item of items) {
      for (const tag of item.tags || []) {
        if (!tag) continue;
        counts.set(tag, (counts.get(tag) || 0) + 1);
      }
    }
    return Array.from(counts.entries())
      .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0], "zh-CN"))
      .slice(0, 12);
  }, [items]);

  const normalizedQuery = filterText.trim().normalize("NFKC").toLocaleLowerCase();
  const visibleItems = items.filter((asset) => {
    const scope = asset.usage_scope || "all_channels";
    if (usageScopeFilter !== "all" && scope !== usageScopeFilter) return false;
    if (activeTagFilter && !(asset.tags || []).includes(activeTagFilter)) return false;
    if (galleryFilter === "favorite" && !asset.curation?.favorite) return false;
    if (galleryFilter === "frequent" && !(asset.curation?.uses ?? 0)) return false;
    if (galleryFilter === "aqua" && asset.curation?.managed_by !== "aqua") return false;
    if (galleryFilter === "restricted" && (!asset.access || (asset.access.status === "active" && !asset.access.private))) return false;
    if (!normalizedQuery) return true;
    return [asset.title, asset.description, asset.caption_text, ...(asset.tags || []), ...(asset.usage_triggers || []),
      ...INTERACTION_FIELDS.map(([field]) => asset[field])].some((value) =>
      value?.normalize("NFKC").toLocaleLowerCase().includes(normalizedQuery)
    );
  }).sort((a, b) => galleryFilter === "frequent" ? (b.curation?.uses ?? 0) - (a.curation?.uses ?? 0) : 0);

  const inboxPendingItems = inboxItems.filter((item) => item.status !== "ignored" && item.status !== "rejected");
  const inboxHistoryItems = inboxItems.filter((item) => item.status === "ignored" || item.status === "rejected");
  const visibleInboxItems = inboxFilter === "pending" ? inboxPendingItems : inboxHistoryItems;
  const allInboxSelected = inboxPendingItems.length > 0 && selectedInboxIds.length === inboxPendingItems.length;

  return (
    <article className="panel meme-library">
      <div className="panel-heading">
        <h2>采集与整理</h2>
        {activeTab !== "sources" && <button
          data-meme-refresh=""
          type="button"
          disabled={pending || loading || inboxLoading}
          onClick={() => {
            if (activeTab === "gallery") void Promise.all([refresh(), refreshInbox(true)]);
            else if (activeTab === "inbox") void refreshInbox(false);
          }}
        >
          {activeTab === "gallery" ? "刷新图库" : "刷新收件箱"}
        </button>}
      </div>

      <div className={styles.tabBar} role="tablist" aria-label="图库管理分页">
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "gallery"}
          className={`${styles.tabBtn} ${activeTab === "gallery" ? styles.tabBtnActive : ""}`.trim()}
          onClick={() => setActiveTab("gallery")}
        >
          图库与收藏
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "inbox"}
          className={`${styles.tabBtn} ${activeTab === "inbox" ? styles.tabBtnActive : ""}`.trim()}
          onClick={() => setActiveTab("inbox")}
        >
          <span>待审与处理</span>
          <span className="badge amber" data-inbox-badge="">
            {inboxPendingItems.length}
          </span>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "sources"}
          className={`${styles.tabBtn} ${activeTab === "sources" ? styles.tabBtnActive : ""}`.trim()}
          onClick={() => setActiveTab("sources")}
        >
          来源与自动入库
        </button>
      </div>

      <p data-meme-feedback="" className={feedback.error ? "hint error-text" : "hint"} role="status">
        {feedback.text}
      </p>

      {activeTab === "gallery" && (
        <div role="tabpanel" aria-label="图库与收藏">
          <div className={styles.galleryOverview}>
            <div>
              <strong>当前角色 · {status?.character?.display_name || status?.character?.name || characterId || "读取中"}</strong>
              <p className="hint">所有角色共用素材原件，收藏和使用记录随角色保留。</p>
            </div>
            <div className={styles.overviewCounts}>
              <span>收藏 <strong>{items.filter((item) => item.curation?.favorite).length}</strong></span>
              <span>自主整理 <strong>{items.filter((item) => item.curation?.managed_by === "aqua").length}</strong></span>
              <span>待重标/重试 <strong>{retries.length}</strong></span>
            </div>
          </div>
          <div className="actions">
            <button type="button" disabled={pending || loading} onClick={() => void retagGallery()}>
              批量重标缺少互动标签的图片（每批20张）
            </button>
          </div>
          <details className={`meme-upload ${styles.uploadDetails}`}>
            <summary>导入 ZIP 图包</summary>
            <form onSubmit={(event) => void importPack(event)}>
              <fieldset className={styles.fields} disabled={pending}>
                <label>ZIP 图包<input name="file" type="file" accept=".zip,application/zip" required /></label>
                <label>打标方式<select name="tag_mode" defaultValue="vlm_overwrite">
                  <option value="vlm_overwrite">视觉按多帧重新打标</option>
                  <option value="vlm_enrich">参考来源标签并补充</option>
                  <option value="trust_manifest">采用已核验的清单标签</option>
                </select></label>
                <label className="check-field">
                  <input type="checkbox" name="auto_approve" defaultChecked />
                  号主已核准此图包的来源，允许在许可范围内自动入库
                </label>
                <label>图包许可（逐图清单未提供时填写）<input name="license_name" maxLength={120} /></label>
                <p className="hint">逐图来源与许可会保留。缺少许可或需要确认用途的素材进入待审；视觉失败进入重试。外发仍须通过发送渠道的权限核验。</p>
                <button type="submit" disabled={pending}>导入图包</button>
              </fieldset>
            </form>
          </details>
          <details className={`meme-upload ${styles.uploadDetails}`}>
            <summary>导入图片</summary>
            <form data-meme-upload="" onSubmit={(event) => void handleUploadSubmit(event)}>
              <fieldset data-meme-upload-fields="" className={styles.fields} disabled={pending}>
                <label>素材保存范围
                  <select value={privateTarget} onChange={(event) => setPrivateTarget(event.target.value)}>
                    <option value="">共享图库</option>
                    {privateTargets.map((target) => <option key={target.id} value={target.id}>限原会话 · {target.label}</option>)}
                  </select>
                </label>
                {privateTargetsError && <p className="hint error-text">会话范围读取失败：{privateTargetsError}</p>}
                {privateTarget && <p className="hint">原会话素材只在该会话内选用，其他渠道与公开候选不可见。</p>}
                <div className="form-grid">
                  <label>
                    图片文件
                    <input
                      ref={fileInputRef}
                      name="file"
                      type="file"
                      multiple
                      accept="image/png,image/jpeg,image/gif,image/webp,.png,.jpg,.jpeg,.gif,.webp"
                      required
                      onChange={(event) => {
                        const selected = Array.from(event.target.files || [], (file) => ({
                          file,
                          importId: crypto.randomUUID(),
                          done: false,
                        }));
                        setBatch(selected);
                        setFailures([]);
                        setFeedback({ text: "", error: false });
                      }}
                    />
                  </label>
                  <label>
                    名称（单张选填）
                    <input
                      name="title"
                      maxLength={120}
                      disabled={batch.length !== 1}
                      value={uploadTitle}
                      onChange={(event) => setUploadTitle(event.target.value)}
                    />
                  </label>
                </div>
                <p className="hint">
                  可多选 PNG、JPEG、GIF 或 WebP，每张最多 8 MiB、4096 像素宽高和 300 帧。批量导入采用文件名，以下标签、作者与许可应用于这批图片。
                </p>
                <div className="form-grid">
                  <label>
                    题材标签
                    <input
                      name="tags"
                      placeholder="例如 雨天、撑伞、Q版"
                      value={uploadTags}
                      onChange={(event) => setUploadTags(event.target.value)}
                    />
                  </label>
                  <label>
                    适用范围
                    <select
                      name="usage_scope"
                      disabled={Boolean(privateTarget)}
                      value={privateTarget ? "interaction_only" : uploadUsageScope}
                      onChange={(event) => setUploadUsageScope(event.target.value as MemeUsageScope)}
                    >
                      <option value="all_channels">全渠道（含动态与视频）</option>
                      <option value="interaction_only">仅评论与私信互动</option>
                    </select>
                  </label>
                </div>
                <label>
                  画面描述
                  <textarea
                    name="description"
                    maxLength={400}
                    rows={2}
                    value={uploadDescription}
                    onChange={(event) => setUploadDescription(event.target.value)}
                  />
                </label>
                <fieldset className={styles.emotions}>
                  <legend>情绪（至少一项）</legend>
                  {MEME_EMOTIONS.map(([key, labelText]) => {
                    const checked = emotions.includes(key);
                    return (
                      <label key={key}>
                        <input
                          type="checkbox"
                          name="emotion"
                          value={key}
                          checked={checked}
                          onChange={(event) => {
                            const isChecked = event.target.checked;
                            setEmotions((prev) =>
                              isChecked ? [...new Set([...prev, key])] : prev.filter((item) => item !== key)
                            );
                          }}
                        />
                        {labelText}
                      </label>
                    );
                  })}
                </fieldset>
                <div className="form-grid">
                  <label>
                    来源作者
                    <input
                      name="author"
                      maxLength={300}
                      required
                      placeholder="实际作者或权利人"
                      value={author}
                      onChange={(event) => setAuthor(event.target.value)}
                    />
                  </label>
                  <label>
                    许可名称
                    <input
                      name="license_name"
                      maxLength={300}
                      required
                      placeholder="实际许可或授权名称"
                      value={licenseName}
                      onChange={(event) => setLicenseName(event.target.value)}
                    />
                  </label>
                </div>
                <div className="form-grid">
                  <label>
                    来源链接（可选）
                    <input
                      name="source_url"
                      type="url"
                      value={sourceUrl}
                      onChange={(event) => setSourceUrl(event.target.value)}
                    />
                  </label>
                  <label>
                    许可链接（可选）
                    <input
                      name="license_url"
                      type="url"
                      value={licenseUrl}
                      onChange={(event) => setLicenseUrl(event.target.value)}
                    />
                  </label>
                </div>
                <label>
                  来源版本（可选）
                  <input
                    name="source_revision"
                    maxLength={160}
                    placeholder="提交 SHA 或素材包版本"
                    value={sourceRevision}
                    onChange={(event) => setSourceRevision(event.target.value)}
                  />
                </label>
                <label>
                  来源备注（可选）
                  <textarea
                    name="source_note"
                    rows={2}
                    maxLength={2000}
                    value={sourceNote}
                    onChange={(event) => setSourceNote(event.target.value)}
                  />
                </label>
                <label>
                  许可备注（可选）
                  <textarea
                    name="license_note"
                    rows={2}
                    maxLength={2000}
                    value={licenseNote}
                    onChange={(event) => setLicenseNote(event.target.value)}
                  />
                </label>
                <div className="actions" style={{ marginTop: 10 }}>
                  <button type="submit" className="primary">
                    上传到图库
                  </button>
                </div>
              </fieldset>
            </form>
          </details>

          <ul data-meme-failures="" className={styles.failuresList} hidden={failures.length === 0}>
            {failures.map((item, idx) => (
              <li key={`${item.name}-${idx}`}>{`${item.name} · ${item.message}`}</li>
            ))}
          </ul>

          <div className={styles.filterBar}>
            <div className={styles.tagPills} role="group" aria-label="收藏与整理筛选">
              {([
                ["all", "全部素材"], ["favorite", "收藏"], ["frequent", "常用"], ["aqua", "Aqua 自主整理"], ["restricted", "限用与撤回"],
              ] as const).map(([key, label]) => <button key={key} type="button"
                className={`${styles.pillBtn} ${galleryFilter === key ? styles.pillBtnActive : ""}`}
                aria-pressed={galleryFilter === key} onClick={() => setGalleryFilter(key)}>{label}</button>)}
            </div>
            <div className={styles.filterRow}>
              <label style={{ marginTop: 0 }}>
                搜索图库
                <input
                  type="search"
                  data-meme-filter=""
                  className={styles.filterInput}
                  placeholder="名称、标签或画面描述"
                  value={filterText}
                  onChange={(event) => setFilterText(event.target.value)}
                />
              </label>
              <label style={{ marginTop: 0 }}>
                适用范围筛选
                <select
                  aria-label="适用范围筛选"
                  data-usage-scope-filter=""
                  value={usageScopeFilter}
                  onChange={(event) => setUsageScopeFilter(event.target.value as UsageScopeFilter)}
                >
                  <option value="all">全部范围</option>
                  <option value="all_channels">全渠道</option>
                  <option value="interaction_only">仅互动</option>
                </select>
              </label>
            </div>

            {allTagCounts.length > 0 && (
              <div className={styles.tagPills} role="group" aria-label="快捷标签筛选">
                <span className="hint">快捷标签：</span>
                {activeTagFilter && (
                  <button
                    type="button"
                    className={styles.pillBtn}
                    onClick={() => setActiveTagFilter("")}
                  >
                    全部标签
                  </button>
                )}
                {allTagCounts.map(([tag, count]) => {
                  const selected = activeTagFilter === tag;
                  return (
                    <button
                      key={tag}
                      type="button"
                      aria-pressed={selected}
                      className={`${styles.pillBtn} ${selected ? styles.pillBtnActive : ""}`.trim()}
                      onClick={() => setActiveTagFilter(selected ? "" : tag)}
                    >
                      {tag} ({count})
                    </button>
                  );
                })}
              </div>
            )}
          </div>

          <p data-meme-state="" className="hint" role="status">
            {!loaded ? "正在读取图库…" : stateText}
          </p>

          {loaded && !loadError && (
            <div data-meme-grid="" className="meme-grid">
              {visibleItems.length === 0 ? (
                <p className="hint">
                  {normalizedQuery || activeTagFilter || usageScopeFilter !== "all" || galleryFilter !== "all"
                    ? "没有匹配的图片。"
                    : "图库还没有图片。"}
                </p>
              ) : (
              visibleItems.map((asset) => (
                <MemeCard
                  key={asset.asset_id}
                  asset={asset}
                  busy={pending || loading || Boolean(currentCharacterId && currentCharacterId !== characterId)}
                  onCurate={curate}
                  onSaveLabels={async (target, patch) => {
                    await runAction(async () => {
                      await apiRequest<MemeAsset, MemeLabelPatch>(
                        `/api/v1/persona/memes/${encodeURIComponent(target.asset_id)}/labels`,
                        { method: "PUT", body: patch }
                      );
                      await refresh();
                      setFeedback({ text: `已保存「${target.title}」的标签与描述。`, error: false });
                    });
                  }}
                  onRetag={async (target) => retagGallery([target.asset_id])}
                  onToggleEnabled={async (target) => {
                    await runAction(async () => {
                      await apiPut<"/api/v1/persona/memes/{asset_id}", MemeAsset, { enabled: boolean }>(
                        "/api/v1/persona/memes/{asset_id}",
                        {
                          pathParams: { asset_id: target.asset_id },
                          body: { enabled: !target.enabled },
                        }
                      );
                      await refresh();
                      setFeedback({
                        text: target.enabled ? "已禁用此表情包。" : "已启用此表情包。",
                        error: false,
                      });
                    });
                  }}
                  onToggleUsageScope={async (target) => {
                    const nextScope: MemeUsageScope =
                      (target.usage_scope || "all_channels") === "interaction_only"
                        ? "all_channels"
                        : "interaction_only";
                    await runAction(async () => {
                      await apiRequest<MemeAsset>(`/api/v1/persona/memes/${encodeURIComponent(target.asset_id)}`, {
                        method: "PUT",
                        body: { usage_scope: nextScope },
                      });
                      await refresh();
                      setFeedback({
                        text: `已将「${target.title}」设为${usageScopeLabel(nextScope)}。`,
                        error: false,
                      });
                    });
                  }}
                  onDelete={async (target) => {
                    await runAction(async () => {
                      await apiDelete("/api/v1/persona/memes/{asset_id}", {
                        pathParams: { asset_id: target.asset_id },
                      });
                      await refresh();
                      setFeedback({ text: "图片已从图库删除。", error: false });
                    });
                  }}
                />
              ))
              )}
            </div>
          )}
        </div>
      )}

      {activeTab === "inbox" && (
        <div role="tabpanel" aria-label="待审与处理">
          <MemeRetryPanel retries={retries} pendingVision={inboxPendingVisionCount} busy={pending || inboxLoading}
            onRetry={() => void runAction(async () => {
              await apiRequest("/api/v1/persona/memes/sources/sync", { method: "POST", body: {} });
              await Promise.all([refreshInbox(), refresh()]);
              setFeedback({ text: "自动处理队列已刷新。", error: false });
            })} />
          <div className={styles.tabBar} role="group" aria-label="待审筛选">
            <button type="button" aria-pressed={inboxFilter === "pending"} onClick={() => {
              setInboxFilter("pending"); setSelectedInboxIds([]);
            }}>需号主判断 ({inboxPendingItems.length})</button>
            <button type="button" aria-pressed={inboxFilter === "history"} onClick={() => {
              setInboxFilter("history"); setSelectedInboxIds([]);
            }}>忽略与禁止记录 ({inboxHistoryItems.length})</button>
          </div>
          <p className="hint" data-inbox-summary="">
            收件箱占用：{formatBytesText(inboxCache?.bytes ?? 0)} /{" "}
            {inboxCache?.unlimited || inboxCache?.limit_bytes === 0
              ? "不限"
              : typeof inboxCache?.limit_bytes === "number"
                ? formatBytesText(inboxCache.limit_bytes)
                : "默认上限"}{" "}
            · 待审条数：{inboxPendingItems.length} /{" "}
            {inboxCache?.max_items === 0
              ? "不限"
              : typeof inboxCache?.max_items === "number"
                ? `${inboxCache.max_items} 条`
                : "默认上限"}
            {inboxPendingVisionCount > 0 ? ` · 等待视觉打标 ${inboxPendingVisionCount} 条` : ""}
          </p>

          {inboxFilter === "pending" && inboxPendingItems.length > 0 && (
            <div className={styles.batchToolbar} data-inbox-batch-bar="">
              <button
                type="button"
                disabled={pending || inboxLoading}
                onClick={() =>
                  setSelectedInboxIds(allInboxSelected ? [] : inboxPendingItems.map((item) => item.item_id))
                }
              >
                {allInboxSelected ? "取消全选" : "全选"}
              </button>
              <span className="hint">已选 {selectedInboxIds.length} 项</span>
              {selectedInboxIds.length > 0 && (
                <>
                  <button
                    type="button"
                    className="primary"
                    disabled={pending || inboxLoading || inboxPendingItems.some((item) =>
                      selectedInboxIds.includes(item.item_id) && item.license_required && !inboxDrafts[item.item_id]?.license_name.trim())}
                    onClick={() => void handleBatchInbox("approve")}
                  >
                    批量批准
                  </button>
                  <button
                    type="button"
                    disabled={pending || inboxLoading}
                    onClick={() => void handleBatchInbox("ignore")}
                  >
                    批量忽略
                  </button>
                  <button type="button" className="danger" disabled={pending || inboxLoading}
                    onClick={() => {
                      if (window.confirm(`禁止选中的 ${selectedInboxIds.length} 项，并阻止再次采集？`)) void handleBatchInbox("reject");
                    }}>
                    批量禁止
                  </button>
                </>
              )}
            </div>
          )}

          {inboxLoading && visibleInboxItems.length === 0 ? (
            <p className="hint">正在读取待审收件箱…</p>
          ) : visibleInboxItems.length === 0 ? (
            <p className="hint">{inboxFilter === "pending" ? "暂无需要号主判断的素材。" : "没有忽略或禁止记录。"}</p>
          ) : (
            <div className={styles.inboxGrid} data-inbox-grid="">
              {visibleInboxItems.map((item) => {
                const draft = inboxDrafts[item.item_id] ?? makeInboxDraft(item);
                return (
                  <InboxCard
                    key={item.item_id}
                    item={item}
                    draft={draft}
                    selected={selectedInboxIds.includes(item.item_id)}
                    busy={pending || inboxLoading}
                    onToggleSelect={(id, checked) =>
                      setSelectedInboxIds((prev) =>
                        checked ? [...new Set([...prev, id])] : prev.filter((existing) => existing !== id)
                      )
                    }
                    onChangeDraft={(id, patch) =>
                      setInboxDrafts((prev) => ({
                        ...prev,
                        [id]: { ...(prev[id] ?? makeInboxDraft(item)), ...patch },
                      }))
                    }
                    onApprove={handleApproveInboxItem}
                    onAction={handleInboxAction}
                  />
                );
              })}
            </div>
          )}
        </div>
      )}

      {activeTab === "sources" && (
        <MemeSourcesPanel pending={pending} runAction={runAction} setFeedback={setFeedback}
          onSync={async () => { await Promise.all([refreshInbox(true), refresh()]); }} />
      )}
    </article>
  );
}
