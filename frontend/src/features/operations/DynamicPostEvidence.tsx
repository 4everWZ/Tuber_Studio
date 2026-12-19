import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { MentionLinksAndEditor, StatusPill, type MemeAsset, type MentionSaveItem } from "@/shared";
import { apiRequest, studioPath } from "@/shared/api/client";
import { useAppSession } from "@/shared/hooks/useAppSession";
import { illustrationStatus, illustrationUrl } from "@/shared/lib/operationImage";
import { defaultMemePreviewUrl } from "@/shared/ui/MemePickerModal";
import { collectDeduplicatedCardLinks, extractBvid, formatDateTime, safeHttpsUrl, SourceItemsList } from "./DynamicSources";
import type { DynamicPost } from "./types";
import styles from "./operations.module.css";

const MEME_CACHE_TTL_MS = 30_000;
interface MemeCacheEntry {
  fetchedAt: number;
  assets: Map<string, MemeAsset>;
}

export interface DynamicReviewInput {
  action: "edit" | "approve" | "reject" | "reselect_image";
  text?: string;
  meme_id?: string | null;
  review_key?: string;
  mentions?: MentionSaveItem[];
}

export function DynamicPostEvidence({
  activePost, activeDraftText, isSelectedEditable, busy, setMemePickerOpen, submitPostReview,
}: {
  activePost: DynamicPost;
  activeDraftText: string;
  isSelectedEditable: boolean;
  busy: boolean;
  setMemePickerOpen: (open: boolean) => void;
  submitPostReview: (post: DynamicPost, payload: DynamicReviewInput, message: string) => Promise<void>;
}) {
  const { status: sysStatus } = useAppSession();
  const [memeAssets, setMemeAssets] = useState<Map<string, MemeAsset>>(() => new Map());
  const [failedCardPages, setFailedCardPages] = useState<Set<string>>(() => new Set());
  const memeCacheRef = useRef<Map<string, MemeCacheEntry>>(new Map());
  const loadMemeMetadata = useCallback(async (characterId: string | undefined) => {
    const key = characterId || "_default";
    const cached = memeCacheRef.current.get(key);
    if (cached && Date.now() - cached.fetchedAt < MEME_CACHE_TTL_MS) {
      setMemeAssets(cached.assets);
      return;
    }
    try {
      const res = await apiRequest<{ items?: MemeAsset[]; assets?: MemeAsset[] } | MemeAsset[]>(
        `/api/v1/persona/memes?picker=true${characterId ? `&character=${encodeURIComponent(characterId)}` : ""}`
      );
      const list = Array.isArray(res) ? res : res.items || res.assets || [];
      const map = new Map<string, MemeAsset>();
      for (const item of list) {
        map.set(item.asset_id, item);
      }
      memeCacheRef.current.set(key, { fetchedAt: Date.now(), assets: map });
      setMemeAssets(map);
    } catch {
      // Meme metadata lookup failure shouldn't block dynamic review
    }
  }, []);
  // Fetch meme metadata when selected post changes
  useEffect(() => {
    if (activePost?.meme_id) {
      void loadMemeMetadata(activePost.character_id || sysStatus?.character?.id || undefined);
    }
  }, [activePost?.id, activePost?.meme_id, activePost?.character_id, sysStatus?.character?.id, loadMemeMetadata]);
  const awaitingChoice = activePost?.illustration_choice === "awaiting_choice";
  const cardData = activePost
    ? activePost.comment_card || activePost.source_comment_card || null
    : null;
  const { links: cardLinks, linkedBvids } = useMemo(
    () => collectDeduplicatedCardLinks(cardData),
    [cardData]
  );
  // Preserve the server's footer order, including historic submissions with
  // multiple anchors on one video. Only deduplicate the supporting previews.
  const outgoing = (activePost.outgoing_links || []).map(safeHttpsUrl).filter((url): url is string => !!url);
  const sourceExclusions = new Set(linkedBvids);
  for (const url of outgoing) {
    const bvid = extractBvid(url);
    if (bvid) sourceExclusions.add(bvid);
  }

  const selectedMemeAsset =
    activePost?.meme_id ? memeAssets.get(activePost.meme_id) ?? null : null;
  const activeIllustrationState = illustrationStatus(activePost?.illustration);
  const activeIllustrationHref = activePost
    ? illustrationUrl("dynamics", activePost.id, activePost.illustration)
    : "";
  const activeMemePreviewHref =
    activeIllustrationHref ||
    (activePost?.meme_id
      ? defaultMemePreviewUrl({ asset_id: activePost.meme_id })
      : "");

  const cardPageCount = useMemo(() => {
    if (!cardData) return 0;
    if (typeof cardData.page_count === "number" && cardData.page_count > 0) {
      return cardData.page_count;
    }
    if (cardData.comments && cardData.comments.length > 0) return 1;
    return 0;
  }, [cardData]);

  return (
    <>
      <div style={{ marginTop: 12 }} data-dynamic-mentions="">
        <h3>真实提及</h3>
        {activePost.presentation?.mention_review && (
          <p className="hint err" role="alert">{activePost.presentation.mention_review}</p>
        )}
        {!activePost.mentions?.length && (
          <p className="hint">尚未绑定提及账号。引用原评论不会自动通知作者。</p>
        )}
        {activePost.presentation?.invitations?.map((item) => (
          <p key={item.uid} className="hint">{item.label} · {item.reason}</p>
        ))}
        <MentionLinksAndEditor
          mentions={activePost.mentions}
          pending={activePost.pending_mentions}
          editable={isSelectedEditable && !busy}
          onSave={async (items) => {
            await submitPostReview(
              activePost,
              { action: "edit", mentions: items, text: activeDraftText, review_key: activePost.review_key },
              "动态 @ 提及已保存。"
            );
          }}
        />
      </div>

      {/* Meme / Illustration Preview */}
      <div className={styles.memeAttachmentPreview} data-dynamic-illustration="">
        <div className={styles.recordMeta}>
          <strong>配图 / 表情</strong>
          {activePost.meme_id && (
            <span className="hint">
              ID: {activePost.meme_id}
              {selectedMemeAsset
                ? selectedMemeAsset.enabled === false
                  ? "（已禁用）"
                  : "（可用）"
                : memeAssets.size > 0
                  ? "（图库中未找到该配图）"
                  : ""}
            </span>
          )}
          {activePost.illustration_choice && (
            <span className="hint" data-dynamic-meme-name="">
              {activePost.illustration_choice === "awaiting_choice"
                ? "等待重新选图"
                : activePost.illustration_choice === "text_only"
                  ? "纯文字"
                  : `选择：${activePost.illustration_choice}`}
            </span>
          )}
          {activeIllustrationState && (
            <StatusPill
              label={activeIllustrationState}
              tone={activePost.illustration?.error ? "amber" : "neutral"}
            />
          )}
        </div>

        {activeMemePreviewHref && (
          <img
            src={activeMemePreviewHref}
            alt={selectedMemeAsset?.title || activePost.meme_id || "动态配图"}
          />
        )}

        {isSelectedEditable && (
          <div className="row-actions" style={{ marginTop: 6 }}>
            <button
              type="button"
              data-dynamic-pick-meme=""
              disabled={busy}
              onClick={() => setMemePickerOpen(true)}
            >
              更换配图
            </button>
            <button
              type="button"
              data-dynamic-reselect-image=""
              disabled={busy}
              onClick={() =>
                void submitPostReview(
                  activePost,
                  { action: "reselect_image" },
                  "已重选或跳过动态配图。"
                )
              }
            >
              重选或跳过配图
            </button>
            {(activePost.meme_id || activeMemePreviewHref || awaitingChoice) && (
              <button
                type="button"
                data-dynamic-clear-meme=""
                disabled={busy}
                onClick={() =>
                  void submitPostReview(
                    activePost,
                    { action: "edit", meme_id: null },
                    "已清除动态配图。"
                  )
                }
              >
                清除配图
              </button>
            )}
          </div>
        )}
      </div>

      {/* Comment Card Attachment */}
      {cardData && (
        <div className={styles.memeAttachmentPreview} data-dynamic-comment-card="">
          <strong>附带评论卡片</strong>
          {cardData.comments && cardData.comments.length > 0 && (
            <ol data-comment-card-participants="" style={{ margin: "6px 0" }}>
              {cardData.comments.map((c, idx) => {
                const safeCommentUrl = safeHttpsUrl(c.url);
                return (
                  <li key={`${idx}-${c.author || "u"}`}>
                    <strong>{c.author || "匿名用户"}</strong>
                    {c.uid != null && <span className="hint"> (UID:{c.uid})</span>}
                    {c.reply_to
                      ? ` 回复 ${c.reply_to}`
                      : c.parent_comment_id != null
                        ? ` 回复 #${c.parent_comment_id}`
                        : ""}
                    {" · "}
                    <span className="hint">
                      {c.time_label || formatDateTime(c.created_at)}
                    </span>
                    {c.quote && <p style={{ margin: "2px 0" }}>{c.quote}</p>}
                    {safeCommentUrl && (
                      <a
                        href={safeCommentUrl}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        查看原评论
                      </a>
                    )}
                  </li>
                );
              })}
            </ol>
          )}

          {typeof cardData.omitted === "number" && cardData.omitted > 0 && (
            <p className="hint">已略去 {cardData.omitted} 条未展示评论。</p>
          )}
          {typeof cardData.missing === "number" && cardData.missing > 0 && (
            <p className="hint">另有 {cardData.missing} 条关联评论已缺失或不可读。</p>
          )}

          {cardLinks.length > 0 && (
            <div className="row-actions" data-comment-card-links="">
              {cardLinks.map((lnk) => (
                <a
                  key={lnk.url}
                  href={lnk.url}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  {lnk.bvid ? `打开原评论 · ${lnk.bvid}` : "打开原评论"}
                </a>
              ))}
            </div>
          )}

          {Array.from({ length: cardPageCount }, (_, idx) => idx + 1).map((page) => {
            const errKey = `${activePost.id}:${page}`;
            if (failedCardPages.has(errKey)) {
              return (
                <p key={page} className="hint err" data-comment-card-error="">
                  评论引用图第 {page} 页加载失败，请点击上方原评论链接查看。
                </p>
              );
            }
            return (
              <img
                key={page}
                className={styles.commentCardImage}
                src={studioPath(
                  `/api/v1/operations/dynamics/posts/${activePost.id}/comment-card?page=${page}`
                )}
                alt={`动态 #${activePost.id} 评论卡片第 ${page} 页`}
                onError={() => {
                  setFailedCardPages((prev) => {
                    const next = new Set(prev);
                    next.add(errKey);
                    return next;
                  });
                }}
              />
            );
          })}
        </div>
      )}

      {/* Sources & Outgoing Links */}
      {(activePost.sources?.length || activePost.outgoing_links?.length) ? (
        <div style={{ marginTop: 12 }} data-dynamic-sources="">
          <h3>引用来源与外链</h3>
          <SourceItemsList
            sources={activePost.sources || []}
            excludedBvids={sourceExclusions}
          />
          {outgoing.length > 0 && (
            <div data-dynamic-footer="">
              <strong>文末链接</strong>
              {outgoing.map((url, index) => (
                <p key={index} style={{ margin: "4px 0" }}>
                  <a href={url} target="_blank" rel="noopener noreferrer">{url}</a>
                </p>
              ))}
            </div>
          )}
        </div>
      ) : null}
    </>
  );
}
