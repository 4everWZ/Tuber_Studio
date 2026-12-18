import { useEffect, useMemo, useState } from "react";
import { apiPost } from "@/shared/api/client";
import { emitNotice, errorMessage } from "@/shared/lib/errors";
import { collectDeduplicatedCardLinks } from "./DynamicSources";
import type { DynamicEditResult, DynamicPost } from "./types";
import styles from "./operations.module.css";

export function DynamicPublishedActions({
  activePost, onEdit, onRedraft, onRefresh,
}: {
  activePost: DynamicPost;
  onEdit: (result: DynamicEditResult) => void;
  onRedraft: (post: DynamicPost) => void;
  onRefresh: () => Promise<void>;
}) {
  const [publishedEditText, setPublishedEditText] = useState("");
  const [publishedIncludeLinks, setPublishedIncludeLinks] = useState(true);
  const [publishedIncludeCard, setPublishedIncludeCard] = useState(false);
  const [publishedActionBusy, setPublishedActionBusy] = useState(false);
  const [publishedActionError, setPublishedActionError] = useState("");
  const [publishedActionNote, setPublishedActionNote] = useState("");

  async function handleEditPublishedPost(post: DynamicPost) {
    if (publishedActionBusy || !publishedEditText.trim()) return;
    setPublishedActionBusy(true);
    setPublishedActionError("");
    setPublishedActionNote("");
    try {
      const res = await apiPost<
        "/api/v1/operations/dynamics/posts/{post_id}/edit",
        DynamicEditResult,
        {
          caption: string;
          include_source_links: boolean;
          include_comment_card: boolean;
          apply: boolean;
        }
      >("/api/v1/operations/dynamics/posts/{post_id}/edit", {
        pathParams: { post_id: post.id },
        body: {
          caption: publishedEditText,
          include_source_links: publishedIncludeLinks,
          include_comment_card: Boolean(cardData && publishedIncludeCard),
          apply: true,
        },
      });
      onEdit(res);
      if (res.status === "applied") {
        const msg = "已修改 B 站原动态并同步保存。";
        setPublishedActionNote(msg);
        emitNotice(msg);
      } else if (res.status === "pending_verification") {
        const msg = "已提交修改请求，结果待核对，可在上方点击「核对编辑结果」确认。";
        setPublishedActionNote(msg);
        emitNotice(msg);
      }
      await onRefresh();
    } catch (err) {
      const msg = errorMessage(err, "原地修改已发动态失败。");
      setPublishedActionError(msg);
      emitNotice(msg, true);
    } finally {
      setPublishedActionBusy(false);
    }
  }

  async function handleRedraftPost(post: DynamicPost, textOverride?: string) {
    if (publishedActionBusy) return;
    setPublishedActionBusy(true);
    setPublishedActionError("");
    setPublishedActionNote("");
    try {
      const created = await apiPost<
        "/api/v1/operations/dynamics/posts/{post_id}/redraft",
        DynamicPost,
        { text?: string; include_source_links: boolean }
      >("/api/v1/operations/dynamics/posts/{post_id}/redraft", {
        pathParams: { post_id: post.id },
        body: {
          text: textOverride ?? post.content ?? "",
          include_source_links: publishedIncludeLinks,
        },
      });
      onRedraft(created);
      emitNotice(`已生成新草稿 #${created.id}，可审核后重新发布。`);
      await onRefresh();
    } catch (err) {
      const msg = errorMessage(err, "复制为新草稿失败。");
      setPublishedActionError(msg);
      emitNotice(msg, true);
    } finally {
      setPublishedActionBusy(false);
    }
  }

  const cardData = activePost
    ? activePost.comment_card || activePost.source_comment_card || null
    : null;
  const { links: cardLinks } = useMemo(
    () => collectDeduplicatedCardLinks(cardData),
    [cardData]
  );

  const hasSourceLinkCandidates = Boolean(
    activePost?.sources?.some((s) => Boolean(s.source_url)) || cardLinks.length > 0
  );
  const hasUnattachedCard = Boolean(cardData && !activePost?.comment_card);
  useEffect(() => {
    setPublishedEditText(activePost?.content ?? "");
    setPublishedIncludeLinks(hasSourceLinkCandidates);
    setPublishedIncludeCard(hasUnattachedCard);
    setPublishedActionError("");
    setPublishedActionNote("");
  }, [activePost?.id, activePost?.content, activePost?.status, hasSourceLinkCandidates, hasUnattachedCard]);

  return (
    <>
      {activePost.status === "published" && (
        <div className={styles.memeAttachmentPreview} data-published-edit-box="">
          <strong>原地编辑已发动态 / 复制重发</strong>
          <p className="hint" style={{ margin: "4px 0 8px" }}>
            可直接在 B 站修改这条已发动态的正文并补回来源链接，或复制一份为新草稿重新发布。
          </p>
          <label>
            修改后的正文
            <textarea
              rows={4}
              data-published-edit-textarea=""
              value={publishedEditText}
              disabled={publishedActionBusy}
              onChange={(e) => setPublishedEditText(e.target.value)}
            />
          </label>
          <label className="check-field" style={{ marginTop: 8 }}>
            <input
              type="checkbox"
              data-published-include-links=""
              checked={publishedIncludeLinks}
              disabled={publishedActionBusy}
              onChange={(e) => setPublishedIncludeLinks(e.target.checked)}
            />{" "}
            附带原来源链接
          </label>
          {cardData && (
            <label className="check-field" style={{ marginTop: 4 }}>
              <input
                type="checkbox"
                data-published-include-card=""
                checked={publishedIncludeCard}
                disabled={publishedActionBusy}
                onChange={(e) => setPublishedIncludeCard(e.target.checked)}
              />{" "}
              附带原评论卡片图
            </label>
          )}
          <div className="row-actions" style={{ marginTop: 8 }}>
            <button
              type="button"
              data-submit-published-edit=""
              disabled={publishedActionBusy || !publishedEditText.trim()}
              onClick={() => void handleEditPublishedPost(activePost)}
            >
              {publishedActionBusy ? "提交中…" : "修改 B 站原动态"}
            </button>
            <button
              type="button"
              data-redraft-dynamic=""
              disabled={publishedActionBusy}
              onClick={() => void handleRedraftPost(activePost, publishedEditText)}
            >
              复制为新草稿重新发布
            </button>
          </div>
          {publishedActionNote && (
            <p className="hint" role="status" style={{ marginTop: 6 }}>
              {publishedActionNote}
            </p>
          )}
          {publishedActionError && (
            <p className="hint err" role="alert" style={{ marginTop: 6 }}>
              {publishedActionError}
            </p>
          )}
        </div>
      )}

      {(activePost.status === "rejected" || activePost.status === "invalidated") && (
          <div className="row-actions" style={{ marginTop: 8 }}>
            <button
              type="button"
              data-redraft-dynamic=""
              disabled={publishedActionBusy}
              onClick={() => void handleRedraftPost(activePost)}
            >
              复制为新草稿
            </button>
          </div>
        )}
    </>
  );
}
