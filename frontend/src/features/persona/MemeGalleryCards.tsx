import { StatusPill } from "@/shared";
import { studioPath } from "@/shared/api/client";
import {
  MemeMetadataDetails, MemePreviewBox, MEME_ACCESS_LABELS, MEME_TIER_LABELS, SOURCE_KIND_LABELS, safeExternalUrl,
  usageScopeLabel, type MemeAsset, type MemeUsageScope,
} from "@/shared/ui/MemePickerModal";
import styles from "./MemeGallery.module.css";
import { INTERACTION_FIELDS, MemeLabelEditor, type MemeLabelPatch } from "./MemeLabelEditor";
import type { MemeInboxItem, MemeInboxResponse } from "./types";

export type CurationAction = "favorite" | "unfavorite" | "release" | "limit" | "block" | "revoke" | "restore" | "organize";
export type InboxAction = "ignore" | "reject" | "restore";

export function MemeRetryPanel({ retries, pendingVision, busy, onRetry }: {
  retries: NonNullable<MemeInboxResponse["retries"]>;
  pendingVision: number;
  busy: boolean;
  onRetry: () => void;
}) {
  return <section className={styles.subSection} aria-label="自动处理">
    <div className="panel-heading">
      <h3>视觉重标与自动重试</h3>
      <button type="button" disabled={busy} onClick={onRetry}>处理重试队列</button>
    </div>
    <p className="hint">{retries.length ? `${retries.length} 项等待处理 · 视觉待处理 ${pendingVision} 项` : "当前没有等待重试的素材。"}</p>
    {retries.length > 0 && <ul className={styles.retryList}>
      {retries.map((entry) => <li key={entry.queue_id}>
        <strong>{entry.title ? `${entry.title} · ` : ""}{entry.status === "retag" ? "补充互动标签" : "视觉识别"}</strong>
        <span>已尝试 {entry.attempts} 次</span>
        {entry.last_error && <p className="error-text">{entry.last_error}</p>}
      </li>)}
    </ul>}
  </section>;
}

export const MEME_EMOTIONS: ReadonlyArray<[string, string]> = [
  ["idle", "平常"],
  ["cheerful", "开心"],
  ["angry", "生气"],
  ["shy", "害羞"],
  ["confused", "困惑"],
  ["excited", "兴奋"],
];

const MEME_EMOTION_MAP = Object.fromEntries(MEME_EMOTIONS);
type InteractionLabels = Record<(typeof INTERACTION_FIELDS)[number][0], string>;

export interface InboxDraft {
  title: string;
  tagsText: string;
  emotions: string[];
  description: string;
  usage_scope: MemeUsageScope;
  interaction_labels: InteractionLabels;
  license_name: string;
  license_url: string;
  license_note: string;
}

export function formatBytesText(value?: number): string {
  if (typeof value !== "number" || value < 0) return "大小未知";
  if (value >= 1_048_576) return `${(value / 1_048_576).toFixed(1)} MiB`;
  if (value >= 1024) return `${(value / 1024).toFixed(1)} KiB`;
  return `${value} B`;
}

export function makeInboxDraft(item: MemeInboxItem): InboxDraft {
  return {
    title: item.title || "",
    tagsText: (item.tags || []).join("、"),
    emotions: item.emotions && item.emotions.length > 0 ? [...item.emotions] : ["idle"],
    description: item.description || "",
    usage_scope: item.usage_scope || "all_channels",
    interaction_labels: Object.fromEntries(INTERACTION_FIELDS.map(([field]) => [field, item[field] || ""])) as InteractionLabels,
    license_name: "",
    license_url: "",
    license_note: "",
  };
}

export function MemeCard({
  asset,
  busy,
  onSaveLabels,
  onRetag,
  onToggleEnabled,
  onToggleUsageScope,
  onDelete,
  onCurate,
}: {
  asset: MemeAsset;
  busy: boolean;
  onSaveLabels: (asset: MemeAsset, patch: MemeLabelPatch) => Promise<void>;
  onRetag: (asset: MemeAsset) => Promise<void>;
  onToggleEnabled: (asset: MemeAsset) => Promise<void>;
  onToggleUsageScope: (asset: MemeAsset) => Promise<void>;
  onDelete: (asset: MemeAsset) => Promise<void>;
  onCurate: (asset: MemeAsset, action: CurationAction, group?: string) => Promise<void>;
}) {
  const effectiveScope: MemeUsageScope = asset.usage_scope || "all_channels";
  const statusLine = `${asset.missing ? "文件缺失" : asset.enabled ? "已启用" : "已禁用"} · ${(asset.emotions || [])
    .map((item) => MEME_EMOTION_MAP[item] || item)
    .join(" / ")}`;
  const sizeLine = `${asset.width ?? "—"} × ${asset.height ?? "—"} · ${
    asset.animated ? `${asset.frames ?? 0} 帧动图` : "静态图"
  } · ${formatBytesText(asset.bytes)}`;
  const access = asset.access;
  const curation = asset.curation;
  const restricted = access?.status === "revoked" || access?.status === "blocked";

  return (
    <article className="meme-card" data-gallery-asset={asset.asset_id}>
      <MemePreviewBox asset={asset} />
      <h3 className={styles.cardTitle}>{asset.title}</h3>
      <div className={styles.badgeRow}>
        {access && <StatusPill tone={restricted ? "bad" : access.status === "limited" ? "amber" : "neutral"}
          label={MEME_ACCESS_LABELS[access.status]} />}
        {curation?.favorite && <StatusPill tone="good" label="已收藏" />}
        <StatusPill
          tone={effectiveScope === "interaction_only" ? "amber" : "blue"}
          label={access?.private ? "限原会话" : usageScopeLabel(effectiveScope)}
          data-state={effectiveScope}
        />
        {asset.source?.kind && (
          <StatusPill
            tone="neutral"
            label={SOURCE_KIND_LABELS[asset.source.kind] || asset.source.kind}
          />
        )}
      </div>
      <p className={`hint ${styles.cardText}`}>{statusLine}</p>
      <p className={`hint ${styles.cardText}`}>{sizeLine}</p>
      {access && <div className={styles.curationInfo}>
        <span>入库依据 · {MEME_TIER_LABELS[access.tier]}</span>
        {access.reason && <p>{access.reason}</p>}
      </div>}
      {curation && <div className={styles.curationInfo}>
        <span>{curation.managed_by === "aqua" ? "Aqua 自主整理" : curation.managed_by === "owner" ? "号主管理收藏" : "尚未整理"} · 已送达 {curation.uses} 次</span>
        {curation.group && <span>分类 · {curation.group}</span>}
        {curation.reason && <p>{curation.reason}</p>}
        <div className="actions">
          <button type="button" aria-pressed={curation.favorite}
            disabled={busy || restricted} onClick={() => void onCurate(asset, curation.favorite ? "unfavorite" : "favorite")}>
            {curation.favorite ? "取消收藏" : "收藏"}
          </button>
          {curation.managed_by === "owner" && <button type="button" disabled={busy}
            onClick={() => void onCurate(asset, "release")}>交还自主整理</button>}
        </div>
      </div>}
      <MemeMetadataDetails asset={asset} />
      {asset.tags && asset.tags.length > 0 && <p className={styles.cardTags}>{asset.tags.join(" · ")}</p>}
      {asset.description && <p className={styles.cardText}>{asset.description}</p>}
      <MemeLabelEditor asset={asset} busy={busy}
        onSave={(patch) => onSaveLabels(asset, patch)} onRetag={() => onRetag(asset)} />
      <div className={`actions ${styles.cardActions}`}>
        <button
          type="button"
          aria-pressed={Boolean(asset.enabled)}
          data-unavailable={String(Boolean(asset.missing))}
          disabled={busy || Boolean(asset.missing) || restricted}
          onClick={() => void onToggleEnabled(asset)}
        >
          {asset.enabled ? "禁用" : "启用"}
        </button>
        <button
          type="button"
          data-toggle-usage-scope=""
          disabled={busy || restricted || Boolean(access?.private) || (effectiveScope === "interaction_only" && access?.max_scope === "interaction_only")}
          onClick={() => void (access && effectiveScope !== "interaction_only" ? onCurate(asset, "limit") : onToggleUsageScope(asset))}
        >
          {effectiveScope === "interaction_only" ? "切换为全渠道" : "切换为仅互动"}
        </button>
        <button
          type="button"
          className="danger"
          data-unavailable={String(Boolean(asset.enabled))}
          title={asset.enabled ? "请先禁用再删除" : "草稿正在引用的图片由服务保护，无法删除"}
          disabled={busy || Boolean(asset.enabled)}
          onClick={() => {
            if (window.confirm(`删除「${asset.title}」？正在被草稿引用的图片无法删除。`)) {
              void onDelete(asset);
            }
          }}
        >
          删除
        </button>
      </div>
      {access && <details className={styles.metadataForm}>
        <summary>整理与使用授权</summary>
        <p className="hint">已核准范围 · {access.private ? "限原会话" : usageScopeLabel(access.max_scope)}。渠道提交仍需核验账号权限。</p>
        {curation && <form key={curation.group} onSubmit={(event) => {
          event.preventDefault();
          const value = String(new FormData(event.currentTarget).get("group") || "").trim();
          void onCurate(asset, "organize", value);
        }}>
          <label>分类<input name="group" defaultValue={curation.group} maxLength={60} disabled={busy} /></label>
          <button type="submit" disabled={busy}>保存分类</button>
        </form>}
        <div className={`actions ${styles.cardActions}`}>
          {restricted ? <button type="button" disabled={busy || Boolean(asset.missing)}
            onClick={() => void onCurate(asset, "restore")}>恢复原许可范围</button> : <>
            <button type="button" disabled={busy} onClick={() => void onCurate(asset, "revoke")}>撤回使用授权</button>
            <button type="button" className="danger" disabled={busy} onClick={() => {
              if (window.confirm(`禁止使用「${asset.title}」，并防止再次采集？`)) void onCurate(asset, "block");
            }}>禁止并阻止再采集</button>
          </>}
        </div>
      </details>}
    </article>
  );
}

export function InboxCard({
  item,
  draft,
  selected,
  busy,
  onToggleSelect,
  onChangeDraft,
  onApprove,
  onAction,
}: {
  item: MemeInboxItem;
  draft: InboxDraft;
  selected: boolean;
  busy: boolean;
  onToggleSelect: (itemId: string, checked: boolean) => void;
  onChangeDraft: (itemId: string, patch: Partial<InboxDraft>) => void;
  onApprove: (item: MemeInboxItem, draft: InboxDraft) => Promise<void>;
  onAction: (item: MemeInboxItem, action: InboxAction) => Promise<void>;
}) {
  const source = item.source || {};
  const sourceKindLabel = (source.kind && SOURCE_KIND_LABELS[source.kind]) || source.kind || "未知来源";
  const sourceUrl = safeExternalUrl(source.url);
  const info = item.image_info || {};
  const width = item.width ?? info.width;
  const height = item.height ?? info.height;
  const animated = item.animated ?? info.animated;
  const frames = item.frames ?? info.frames;
  const previewSrc = studioPath(
    item.preview_url || `/api/v1/persona/memes/inbox/${encodeURIComponent(item.item_id)}/preview`
  );
  const handled = item.status === "ignored" || item.status === "rejected";

  return (
    <article className={`meme-card ${styles.inboxCard}`} data-inbox-item={item.item_id}>
      <div className={styles.inboxCardHeader}>
        {!handled && <label className={styles.inboxCheckboxLabel}>
          <input
            type="checkbox"
            checked={selected}
            disabled={busy}
            aria-label={`选择待审图片 ${draft.title || item.item_id}`}
            onChange={(event) => onToggleSelect(item.item_id, event.target.checked)}
          />
          <span>批量勾选</span>
        </label>}
        <StatusPill
          tone={handled ? "neutral" : "amber"}
          label={
            handled ? (item.status === "ignored" ? "已忽略" : "已禁止")
              : item.status === "pending_vision"
              ? "等待视觉打标"
              : item.ai_tagged === false || item.ai_tagged === 0
                ? "来源标签"
                : typeof item.confidence === "number"
                  ? `AI 置信度 ${Math.round(item.confidence * 100)}%`
                  : "AI 已打标"
          }
        />
      </div>

      {item.review_reason && <p className={styles.reviewReason}>{item.review_reason}</p>}

      <div className="meme-preview">
        <img loading="lazy" src={previewSrc} alt={draft.title || "待审表情包"} />
      </div>

      <div className={styles.badgeRow}>
        <StatusPill tone="blue" label={sourceKindLabel} />
        <StatusPill
          tone={draft.usage_scope === "interaction_only" ? "amber" : "neutral"}
          label={usageScopeLabel(draft.usage_scope)}
        />
      </div>

      <p className={`hint ${styles.cardText}`}>
        作者：{source.author || "未提供"}
        {source.author_id ? ` (${source.author_id})` : ""}
        {sourceUrl && (
          <>
            {" · "}
            <a href={sourceUrl} target="_blank" rel="noopener noreferrer">
              查看来源
            </a>
          </>
        )}
      </p>
      <p className={`hint ${styles.cardText}`}>
        {width ?? "—"} × {height ?? "—"} · {animated ? `${frames ?? 0} 帧动图` : "静态图"} ·{" "}
        {formatBytesText(item.bytes)}
      </p>

      {!handled && <div className={styles.inboxFormFields}>
        <label>
          标题
          <input
            type="text"
            name="inbox_title"
            maxLength={120}
            value={draft.title}
            disabled={busy}
            onChange={(event) => onChangeDraft(item.item_id, { title: event.target.value })}
          />
        </label>
        <label>
          题材标签
          <input
            type="text"
            name="inbox_tags"
            placeholder="逗号或顿号分隔"
            value={draft.tagsText}
            disabled={busy}
            onChange={(event) => onChangeDraft(item.item_id, { tagsText: event.target.value })}
          />
        </label>
        <fieldset className={styles.emotions} style={{ margin: "4px 0" }}>
          <legend>情绪</legend>
          {MEME_EMOTIONS.map(([key, labelText]) => (
            <label key={key}>
              <input
                type="checkbox"
                checked={draft.emotions.includes(key)}
                disabled={busy}
                onChange={(event) => {
                  const checked = event.target.checked;
                  const nextEmotions = checked
                    ? [...new Set([...draft.emotions, key])]
                    : draft.emotions.filter((e) => e !== key);
                  onChangeDraft(item.item_id, { emotions: nextEmotions });
                }}
              />
              {labelText}
            </label>
          ))}
        </fieldset>
        <label>
          画面描述
          <textarea
            rows={2}
            maxLength={400}
            name="inbox_description"
            value={draft.description}
            disabled={busy}
            onChange={(event) => onChangeDraft(item.item_id, { description: event.target.value })}
          />
        </label>
        <label>
          许可与来源说明
          <span className="hint">{item.license?.name || "未提供"} {item.license?.note || ""}</span>
        </label>
        {item.license_required && <>
          <label>补充许可名称<input value={draft.license_name} required maxLength={300} disabled={busy}
            onChange={(event) => onChangeDraft(item.item_id, { license_name: event.target.value })} /></label>
          <label>许可链接<input type="url" value={draft.license_url} maxLength={2048} disabled={busy}
            onChange={(event) => onChangeDraft(item.item_id, { license_url: event.target.value })} /></label>
          <label>许可依据<textarea value={draft.license_note} rows={2} maxLength={3000} disabled={busy}
            onChange={(event) => onChangeDraft(item.item_id, { license_note: event.target.value })} /></label>
        </>}
        {INTERACTION_FIELDS.map(([field, label]) => (
          <label key={field}>
            {label}
            <textarea rows={2} maxLength={200} value={draft.interaction_labels[field]} disabled={busy}
              onChange={(event) => onChangeDraft(item.item_id, {
                interaction_labels: { ...draft.interaction_labels, [field]: event.target.value },
              })} />
          </label>
        ))}
        <label>
          适用范围
          <select
            name="inbox_usage_scope"
            value={draft.usage_scope}
            disabled={busy}
            onChange={(event) =>
              onChangeDraft(item.item_id, { usage_scope: event.target.value as MemeUsageScope })
            }
          >
            <option value="all_channels">全渠道（含动态与视频）</option>
            <option value="interaction_only">仅评论与私信互动</option>
          </select>
        </label>
      </div>}

      <div className={`actions ${styles.cardActions}`}>
        {handled ? <button type="button" disabled={busy} onClick={() => void onAction(item, "restore")}>撤销处理</button> : <>
        <button
          type="button"
          className="primary"
          disabled={busy || !draft.title.trim() || draft.emotions.length === 0 || Boolean(item.license_required && !draft.license_name.trim())}
          onClick={() => void onApprove(item, draft)}
        >
          批准入库
        </button>
        <button
          type="button"
          disabled={busy}
          onClick={() => void onAction(item, "ignore")}
        >
          忽略本次
        </button>
        <button type="button" className="danger" disabled={busy} onClick={() => {
          if (window.confirm(`禁止「${draft.title || item.item_id}」，并阻止再次采集？`)) void onAction(item, "reject");
        }}>禁止再采集</button>
        </>}
      </div>
    </article>
  );
}
