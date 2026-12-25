import { useCallback, useEffect, useId, useRef, useState } from "react";
import { apiRequest, studioPath } from "../api/client";
import { errorMessage } from "../lib/errors";

export interface MemeSourceInfo {
  kind?: string | null;
  author?: string | null;
  author_id?: string | null;
  url?: string | null;
  revision?: string | null;
  note?: string | null;
}

export interface MemeLicenseInfo {
  name?: string | null;
  url?: string | null;
  note?: string | null;
}

export type MemeUsageScope = "all_channels" | "interaction_only";

export interface MemeCuration {
  favorite: boolean;
  managed_by: "owner" | "aqua" | "none";
  uses: number;
  last_used_at: number | null;
  reason: string;
  group: string;
}

export interface MemeAccess {
  tier: "owner" | "approved" | "trusted" | "reviewed" | "private" | "legacy";
  status: "active" | "limited" | "disabled" | "blocked" | "revoked";
  reason: string;
  max_scope: MemeUsageScope;
  private: boolean;
  source_id: string;
}

export const MEME_ACCESS_LABELS: Record<MemeAccess["status"], string> = {
  active: "可用",
  limited: "限用",
  disabled: "已停用",
  blocked: "已禁止",
  revoked: "授权已撤回",
};

export const MEME_TIER_LABELS: Record<MemeAccess["tier"], string> = {
  owner: "号主上传",
  approved: "核准图包",
  trusted: "可信来源",
  reviewed: "人工核准",
  private: "私聊来源",
  legacy: "历史资产",
};

export interface MemeAsset {
  asset_id: string;
  sha256?: string;
  title?: string;
  enabled?: boolean;
  missing?: boolean;
  animated?: boolean;
  manifest_owned?: boolean;
  usage_scope?: MemeUsageScope;
  dhash?: string;
  preview_url?: string | null;
  width?: number;
  height?: number;
  frames?: number;
  bytes?: number;
  tags?: string[];
  description?: string | null;
  caption_text?: string;
  usage_triggers?: string[];
  meme_style?: string;
  action_description?: string;
  emotion_progression?: string;
  interaction_direction?: string;
  relationship_context?: string;
  manual_fields?: string[];
  retagged_at?: number | null;
  emotions?: string[];
  source?: MemeSourceInfo | null;
  license?: MemeLicenseInfo | null;
  curation?: MemeCuration;
  access?: MemeAccess;
}

export interface MemeListResponse {
  items?: MemeAsset[];
  character_id?: string;
}

/** The generic picker has no private conversation identity. Scoped thread candidates
 * are supplied by their own authorized service. */
export function memeAvailable(asset: MemeAsset, privateConversation = false): boolean {
  return Boolean(asset.enabled && !asset.missing &&
    (!asset.access || ((!asset.access.private || privateConversation) && ["active", "limited"].includes(asset.access.status))));
}

export interface MemePickerModalProps {
  open: boolean;
  selectedAssetId?: string | null;
  title?: string;
  description?: string;
  emptyText?: string;
  showSources?: boolean;
  resetLabel?: string;
  loadItems?: () => Promise<MemeListResponse>;
  messageDraftId?: number;
  previewUrl?: (asset: MemeAsset) => string;
  accept?: (asset: MemeAsset) => boolean;
  onSelect: (assetId: string | null, asset: MemeAsset | null) => Promise<void> | void;
  onClose: () => void;
}

export const SOURCE_KIND_LABELS: Record<string, string> = {
  existing_user_assets: "已有素材",
  user_upload: "用户导入",
  licensed_pack: "许可素材包",
  generated: "生成图片",
  remote_feed: "远程订阅源",
  bilibili_comment: "B站评论区",
  bilibili_creator: "B站二创追踪",
  local_pack: "本地图包",
  external_channel_ingest: "外部渠道导入",
};

export function usageScopeLabel(scope?: string | null): string {
  return scope === "interaction_only" ? "仅互动" : "全渠道";
}

export function safeExternalUrl(value: string | null | undefined): string | null {
  if (!value) return null;
  try {
    const parsed = new URL(value);
    return parsed.protocol === "https:" || parsed.protocol === "http:" ? parsed.href : null;
  } catch {
    return null;
  }
}

const DEFAULT_ACCEPT = () => true;

export function defaultMemePreviewUrl(asset: MemeAsset): string {
  return studioPath(`/api/v1/persona/memes/${encodeURIComponent(asset.asset_id)}/preview`);
}

export function MemeMetadataDetails({ asset }: { asset: MemeAsset }) {
  const source = asset.source || {};
  const license = asset.license || {};
  const sourceKind = (source.kind && SOURCE_KIND_LABELS[source.kind]) || source.kind;
  const sourceUrl = safeExternalUrl(source.url);
  const licenseUrl = safeExternalUrl(license.url);

  return (
    <details className="meme-metadata">
      <summary>来源与许可</summary>
      <p>
        适用范围：{usageScopeLabel(asset.usage_scope)}
      </p>
      {asset.access && <>
        <p>入库依据：{MEME_TIER_LABELS[asset.access.tier]}</p>
        <p>使用状态：{MEME_ACCESS_LABELS[asset.access.status]} · {asset.access.private ? "限原会话" : usageScopeLabel(asset.access.max_scope)}</p>
        {asset.access.reason && <p>{asset.access.reason}</p>}
      </>}
      <p>
        来源：{source.author || "未提供"}
        {source.author_id ? ` (${source.author_id})` : ""}
        {sourceKind ? ` · ${sourceKind}` : ""}
        {sourceUrl && (
          <>
            {" · "}
            <a href={sourceUrl} target="_blank" rel="noopener noreferrer">
              查看来源
            </a>
          </>
        )}
      </p>
      <p>
        许可：{license.name || "未提供"}
        {licenseUrl && (
          <>
            {" · "}
            <a href={licenseUrl} target="_blank" rel="noopener noreferrer">
              许可说明
            </a>
          </>
        )}
      </p>
      {source.note && <p>来源说明：{source.note}</p>}
      {source.revision && <p>修订：{source.revision}</p>}
      {license.note && <p>许可备注：{license.note}</p>}
    </details>
  );
}

export function MemePreviewBox({
  asset,
  url,
}: {
  asset: MemeAsset;
  url?: string;
}) {
  const [failed, setFailed] = useState(false);
  const resolved = studioPath(url || defaultMemePreviewUrl(asset));

  if (asset.missing || failed || !resolved) {
    return (
      <div className="meme-preview">
        <span className="hint">{asset.missing ? "图片文件缺失" : "图片预览不可用"}</span>
      </div>
    );
  }

  return (
    <div className="meme-preview">
      <img
        loading="lazy"
        alt={asset.title || "表情包"}
        src={resolved}
        onError={() => setFailed(true)}
      />
    </div>
  );
}

export function MemePickerModal({
  open,
  selectedAssetId,
  title = "选择私信表情包",
  description = "显示图库中已启用的图片。选图后仍需审核，最终仅发送这一张图片。",
  emptyText = "图库没有可用表情包，请先在图库启用或导入图片。",
  showSources = false,
  resetLabel,
  loadItems,
  messageDraftId,
  previewUrl = defaultMemePreviewUrl,
  accept = DEFAULT_ACCEPT,
  onSelect,
  onClose,
}: MemePickerModalProps) {
  const headingId = useId();
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const requestSeqRef = useRef(0);
  const [items, setItems] = useState<MemeAsset[]>([]);
  const [loading, setLoading] = useState(false);
  const [pending, setPending] = useState(false);
  const [statusText, setStatusText] = useState("");

  const fetchItems = useCallback(async () => {
    const seq = ++requestSeqRef.current;
    setLoading(true);
    setStatusText("正在读取可用图片…");
    setItems([]);
    try {
      const result = loadItems
        ? await loadItems()
        : await apiRequest<MemeListResponse>(messageDraftId === undefined
          ? "/api/v1/persona/memes?picker=true"
          : `/api/v1/persona/memes?message_draft_id=${messageDraftId}`);
      if (seq !== requestSeqRef.current) return;
      const available = (result.items || []).filter((item) => memeAvailable(item, messageDraftId !== undefined && !loadItems) && accept(item))
        .sort((a, b) => Number(Boolean(b.curation?.favorite)) - Number(Boolean(a.curation?.favorite))
          || (b.curation?.uses ?? 0) - (a.curation?.uses ?? 0));
      setItems(available);
      setStatusText(available.length ? `${available.length} 张可用图片` : emptyText);
    } catch (error) {
      if (seq === requestSeqRef.current) {
        setStatusText(`图库读取失败：${errorMessage(error)}`);
      }
    } finally {
      if (seq === requestSeqRef.current) {
        setLoading(false);
      }
    }
  }, [accept, emptyText, loadItems, messageDraftId]);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;

    if (open) {
      if (!dialog.open) {
        if (typeof dialog.showModal === "function") {
          dialog.showModal();
        } else {
          dialog.setAttribute("open", "");
        }
      }
      void fetchItems();
    } else {
      requestSeqRef.current += 1;
      if (dialog.open) {
        if (typeof dialog.close === "function") {
          dialog.close();
        } else {
          dialog.removeAttribute("open");
        }
      }
    }
  }, [open, fetchItems]);

  async function choose(asset: MemeAsset | null) {
    if (pending) return;
    setPending(true);
    try {
      await onSelect(asset?.asset_id ?? null, asset);
      requestSeqRef.current += 1;
      onClose();
    } catch (error) {
      setStatusText(`选图未保存：${errorMessage(error)}`);
    } finally {
      setPending(false);
    }
  }

  return (
    <dialog
      ref={dialogRef}
      className="meme-picker"
      aria-labelledby={headingId}
      onCancel={(event) => {
        if (pending) {
          event.preventDefault();
          return;
        }
        requestSeqRef.current += 1;
        onClose();
      }}
    >
      <div className="panel-heading">
        <h2 id={headingId} data-picker-title="">
          {title}
        </h2>
        <button
          type="button"
          data-picker-close=""
          aria-label="关闭选图"
          disabled={pending}
          onClick={() => {
            if (!pending) onClose();
          }}
        >
          关闭
        </button>
      </div>
      <p className="hint" data-picker-help="">
        {description}
      </p>
      <p data-picker-state="" role="status">
        {statusText}
      </p>
      <div data-picker-grid="" className="meme-grid">
        {items.map((asset) => {
          const choice = (
            <button
              key={asset.asset_id}
              type="button"
              className="meme-choice"
              aria-pressed={asset.asset_id === selectedAssetId}
              aria-label={`选用${asset.title || asset.asset_id}`}
              disabled={pending}
              onClick={() => void choose(asset)}
            >
              <MemePreviewBox asset={asset} url={previewUrl(asset)} />
              <strong>{asset.title || asset.asset_id}</strong>
              {asset.curation?.favorite && <span className="badge">已收藏</span>}
              <span
                className={asset.usage_scope === "interaction_only" ? "badge amber" : "badge"}
                data-usage-scope={asset.usage_scope || "all_channels"}
              >
                {asset.access?.private ? "限原会话" : usageScopeLabel(asset.usage_scope)}
              </span>
              <small>{asset.license?.name || "许可未提供"}</small>
            </button>
          );
          if (showSources) {
            return (
              <article key={asset.asset_id} className="meme-card">
                {choice}
                <MemeMetadataDetails asset={asset} />
              </article>
            );
          }
          return choice;
        })}
      </div>
      <div className="actions">
        <a
          href="#assets"
          data-picker-manage=""
          aria-disabled={pending}
          onClick={(event) => {
            if (pending) {
              event.preventDefault();
              return;
            }
            onClose();
          }}
        >
          表情包采集与整理 →
        </a>
        <button
          type="button"
          data-picker-refresh=""
          disabled={pending || loading}
          onClick={() => void fetchItems()}
        >
          重新读取
        </button>
        {resetLabel && (
          <button type="button" disabled={pending} onClick={() => void choose(null)}>
            {resetLabel}
          </button>
        )}
      </div>
    </dialog>
  );
}
