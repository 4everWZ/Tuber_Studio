import { useState, type Dispatch, type SetStateAction } from "react";
import { MemePickerModal, OperationContinuationCard, type MemeAsset } from "@/shared";
import { apiPost } from "@/shared/api/client";
import { emitNotice } from "@/shared/lib/errors";
import { illustrationStatus, illustrationUrl } from "@/shared/lib/operationImage";
import { contactLabel, contactReason, contactStatus, originLabel } from "./messageLabels";
import styles from "./operations.module.css";
import type { MessageDraft, MessagesListResponse } from "./types";

const DRAFT_STATUS_LABELS: Record<string, string> = {
  queued: "等待生成",
  generating: "生成中",
  pending_review: "待审核",
  approved: "已审核",
  rejected: "已退回",
  copied: "已复制",
  published: "已发送",
  publishing: "发送中",
  publish_uncertain: "发送结果待核对",
  failed: "生成失败",
  closed: "自然收尾",
  cancelled: "已取消",
  waiting: "等待约定或对方回应",
  not_initiated: "未发起私信",
};

const HISTORY_STATUSES = new Set(["published", "rejected", "copied", "closed", "cancelled", "not_initiated"]);
const ACCEPT_ALL_MEMES = () => true;
function sendFailed(row?: MessageDraft | null) {
  return row?.status === "failed" && row.failure_stage === "send";
}

export function messageDraftState(row: MessageDraft | null | undefined): {
  history: boolean;
  progress: boolean;
  waiting: boolean;
  continueAgreement: boolean;
  label: string;
} {
  const status = row?.status || "";
  const unverified = row?.reply_eligible === false && !["publishing", "publish_uncertain"].includes(status);
  const history = HISTORY_STATUSES.has(status) || sendFailed(row) || unverified;
  const delivery = row?.delivery_fault;
  const issue = delivery && status === "pending_review"
    ? { waiting: "发送前中断，等待恢复", blocked: "发送受阻", rejected: "平台拒绝", uncertain: "待核对回执",
        resolved: "", closed: "" }[delivery.state]
    : "";
  const label = issue || (sendFailed(row) ? "发送失败" : contactStatus(row) || DRAFT_STATUS_LABELS[status] || status);
  return {
    history,
    progress: status === "queued" || status === "generating",
    waiting: status === "waiting",
    continueAgreement: status === "waiting" && row?.contact_state === "awaiting_completion",
    label: unverified && !HISTORY_STATUSES.has(status) && !sendFailed(row)
      ? "暂停回复 · " + originLabel(row?.inbound_kind)
      : label,
  };
}

interface ParsedTriggerSource {
  kind?: string;
  bvid?: string;
  root?: string | number;
  comment_id?: string | number;
  ids?: number[];
  message_id?: string;
}

export function parseTriggerSource(raw: MessageDraft["trigger_source"]): ParsedTriggerSource | null {
  if (!raw) return null;
  if (typeof raw === "string") {
    try {
      const parsed = JSON.parse(raw);
      return typeof parsed === "object" && parsed ? (parsed as ParsedTriggerSource) : null;
    } catch {
      return null;
    }
  }
  return raw as ParsedTriggerSource;
}

export function TriggerProvenanceDetails({ draft }: { draft: MessageDraft | null | undefined }) {
  if (!draft) return null;
  const source = parseTriggerSource(draft.trigger_source);
  const check = draft.outreach_check;
  const assessment = check?.assessment;

  const commentHref =
    source?.kind === "comment" &&
    source.bvid &&
    /^BV[0-9A-Za-z]{10}$/.test(source.bvid) &&
    source.comment_id &&
    /^[1-9][0-9]*$/.test(String(source.comment_id))
      ? `https://www.bilibili.com/video/${source.bvid}#reply${source.comment_id}`
      : null;

  return (
    <details data-trigger="" style={{ marginBlock: 8 }}>
      <summary style={{ cursor: "pointer", fontWeight: 600 }}>触发来源与联系目的</summary>
      <div>
        <p>
          {contactLabel(draft)} · {draft.purpose || "未记录联系目的"}
        </p>
        {source?.kind === "comment" ? (
          commentHref ? (
            <a href={commentHref} target="_blank" rel="noopener noreferrer">
              公开评论 {source.bvid || ""} · 楼 {source.root || "未知"} · 评论{" "}
              {source.comment_id || "未知"}
            </a>
          ) : (
            <p>
              公开评论 {source.bvid || ""} · 楼 {source.root || "未知"} · 评论{" "}
              {source.comment_id || "未知"}
            </p>
          )
        ) : source?.kind === "message" ? (
          <p>
            对方来信 · 本地编号 {(source.ids || [draft.source_id]).join("、")} · 平台消息{" "}
            {source.message_id || "未记录"}
          </p>
        ) : (
          <p className="hint">旧记录未保存结构化触发来源，以上方原来源为准。</p>
        )}
        {assessment?.reason && <p>联系判断：{assessment.reason}</p>}
        {assessment?.invitation_quote && <p>邀请或约定原话：{assessment.invitation_quote}</p>}
        {check?.previous_draft_id && <p>关联先前私信 #{check.previous_draft_id}</p>}
      </div>
    </details>
  );
}

interface EditorProps {
  value: MessagesListResponse | null;
  selectedDraft: MessageDraft | null;
  draftView: "pending" | "history";
  busy: boolean;
  currentEditKey: string;
  isSelectedDirty: boolean;
  editorText: string;
  setEdits: Dispatch<SetStateAction<Map<string, string>>>;
  runAction: (work: () => Promise<void>) => Promise<void>;
  applyDraftResult: (result: {status?: string}, id: number) => void;
  refreshMessages: () => Promise<void>;
}

export function MessageDraftEditor({
  value, selectedDraft, draftView, busy, currentEditKey, isSelectedDirty, editorText,
  setEdits, runAction, applyDraftResult, refreshMessages,
}: EditorProps) {
  const [memePickerMode, setMemePickerMode] = useState<{
    attach: boolean;
    draftId: number;
    account: string;
    character?: string;
    updatedAt?: number;
    selectedAssetId?: string | null;
  } | null>(null);
  const [memeCache, setMemeCache] = useState<Map<string, MemeAsset>>(() => new Map());
  const [imagePreviewError, setImagePreviewError] = useState(false);
  const draftState = messageDraftState(selectedDraft);
  const terminalInPending = draftView !== "history" && draftState.history;
  const editable = Boolean(
    selectedDraft &&
      !terminalInPending && selectedDraft.reply_eligible !== false &&
      ["pending_review", "approved", "rejected", "copied"].includes(selectedDraft.status)
  );
  const hideEditor = !isSelectedDirty && (draftState.progress || draftState.waiting || selectedDraft?.status === "closed");
  const ref = selectedDraft?.illustration;
  const legacyImage = selectedDraft?.message_kind === "image";
  const hasImage = legacyImage || Boolean(ref);
  const asset =
    selectedDraft?.meme ||
    (selectedDraft?.character_id && selectedDraft?.meme_id
      ? memeCache.get(`${selectedDraft.character_id}:${selectedDraft.meme_id}`)
      : undefined);
  const assetUnavailable = Boolean(hasImage && asset && (!asset.enabled || asset.missing));
  const awaitingChoice = selectedDraft?.illustration_choice === "awaiting_choice";
  const textOnly = selectedDraft?.illustration_choice === "text_only";
  const needsImagePreview =
    awaitingChoice || (isSelectedDirty && Boolean(selectedDraft?.image_ref?.job_id));
  const canContinueOrRetry =
    draftState.continueAgreement ||
    Boolean(selectedDraft && !draftState.history && ["failed", "cancelled"].includes(selectedDraft.status));
  const hideRetryForGeneration =
    !draftState.continueAgreement && selectedDraft?.continuation?.phase === "generation";

  const previewUrl = ref
    ? illustrationUrl("messages", selectedDraft!.id, ref)
    : legacyImage && selectedDraft?.meme_id
      ? illustrationUrl("messages", selectedDraft.id, { asset_id: selectedDraft.meme_id })
      : "";

  const policy = value?.policy;
  const singleAllowed = value?.image_permissions?.image_only !== false;
  const mixedAllowed = value?.image_permissions?.image_with_text !== false;
  const blocked = legacyImage ? !singleAllowed : hasImage && !mixedAllowed;
  const missingText = !legacyImage && !editorText.trim();
  return (
    <>
      <p data-source="" className="quoted-text">
        {selectedDraft
          ? `${contactLabel(selectedDraft)} · ${selectedDraft.display_name || selectedDraft.platform_user_id} · UID ${selectedDraft.platform_user_id} · ${selectedDraft.source_kind === "comment" ? "评论转入" : selectedDraft.source_kind === "message" ? originLabel(selectedDraft.inbound_kind) : "来源记录"} #${selectedDraft.source_id} · ${contactReason(selectedDraft.reason)} · ${selectedDraft.character_id}`
          : "选择草稿查看来源和回复。"}
      </p>

      {selectedDraft?.reply_eligible === false && (
        <p className="hint">原来信或合并来源无法确认为用户私信。保留原稿和回执，暂停回复。</p>
      )}
      <TriggerProvenanceDetails draft={selectedDraft} />
      {selectedDraft?.handoff && (
        <p className="hint" data-handoff={selectedDraft.handoff.state}>{selectedDraft.handoff.reason}</p>
      )}
      {selectedDraft?.may_reconsider && selectedDraft.updated_at != null && (
        <div className="hint">
          未找到提交记录。将核对最新会话和授权，仍有必要时会生成新回复并自动发送。
          <button
            type="button"
            disabled={busy || isSelectedDirty || !policy?.auto_send}
            onClick={() => void runAction(async () => {
              await apiPost("/api/v1/operations/messages/drafts/{identity}/reconsider", {
                pathParams: { identity: selectedDraft.id },
                query: { updated_at: selectedDraft.updated_at! },
              });
              await refreshMessages();
            })}
          >
            按当前会话重新判断
          </button>
        </div>
      )}

      {selectedDraft?.delivery_fault && (
        <p className="hint" role="status" data-delivery-fault={selectedDraft.delivery_fault.state}>
          故障信 #{selectedDraft.delivery_fault.id} · {selectedDraft.delivery_fault.reason}
          {selectedDraft.delivery_fault.occurrences > 1 && " · 累计 " + selectedDraft.delivery_fault.occurrences + " 次"}
          {selectedDraft.delivery_fault.wake_at != null &&
            " · 下次处理 " + new Date(selectedDraft.delivery_fault.wake_at * 1000).toLocaleString()}
        </p>
      )}

      <p data-draft-status="">
        {isSelectedDirty && !editable
          ? "草稿已移出当前列表，本地修改可复制。"
          : selectedDraft
            ? `${draftState.label}${selectedDraft.purpose && draftState.waiting ? ` · ${selectedDraft.purpose}` : ""}${selectedDraft.error && selectedDraft.status !== "publish_uncertain" ? ` · ${selectedDraft.error}` : ""}${isSelectedDirty ? " · 有未保存修改" : ""}`
            : ""}
      </p>

      {sendFailed(selectedDraft) && (
        <p className="hint" data-send-failed="">
          已保留原稿和发送记录，不会自动重发。
          {Boolean(selectedDraft?.image_uploads?.length) && "图片上传成功不代表私信已送达。"}
        </p>
      )}
      {blocked && <p className="hint">当前账号或渠道不支持这种图片发送方式，请检查账号或重新选图。</p>}
      {editable && (
        <div className="actions" style={{ marginBottom: 10 }}>
          <button
            type="button"
            data-pick-meme=""
            disabled={!editable || busy || !singleAllowed}
            onClick={() => {
              if (!selectedDraft || !value) return;
              setMemePickerMode({
                attach: false,
                draftId: selectedDraft.id,
                account: value.account_id,
                character: selectedDraft.character_id,
                updatedAt: selectedDraft.updated_at,
                selectedAssetId: selectedDraft.meme_id,
              });
            }}
          >
            选择表情包
          </button>
          <button
            type="button"
            data-attach-image=""
            disabled={!editable || busy || !mixedAllowed || !editorText.trim() || !selectedDraft?.account_id}
            onClick={() => {
              if (!selectedDraft || !value) return;
              setMemePickerMode({
                attach: true,
                draftId: selectedDraft.id,
                account: value.account_id,
                character: selectedDraft.character_id,
                updatedAt: selectedDraft.updated_at,
                selectedAssetId: selectedDraft.illustration?.asset_id,
              });
            }}
          >
            附图并保留正文
          </button>
          {Boolean(selectedDraft?.image_ref?.job_id) && (
            <button
              type="button"
              data-reselect-image=""
              disabled={busy || isSelectedDirty || !awaitingChoice}
              onClick={() =>
                void runAction(async () => {
                  if (!selectedDraft) return;
                  await apiPost(
                    "/api/v1/operations/messages/drafts/{identity}/review",
                    {
                      pathParams: { identity: selectedDraft.id },
                      body: {
                        action: "reselect_image",
                        updated_at: selectedDraft.updated_at,
                        expected_image: selectedDraft.illustration ?? null,
                      },
                    }
                  );
                  await refreshMessages();
                })
              }
            >
              重新选图
            </button>
          )}
          <button
            type="button"
            data-clear-meme=""
            disabled={!editable || busy || !hasImage || !editorText.trim()}
            onClick={() =>
              void runAction(async () => {
                if (!selectedDraft) return;
                await apiPost(
                  "/api/v1/operations/messages/drafts/{identity}/review",
                  {
                    pathParams: { identity: selectedDraft.id },
                    body: {
                      action: "edit",
                      updated_at: selectedDraft.updated_at,
                      meme_id: null,
                      ...(editorText.trim() ? { text: editorText } : {}),
                    },
                  }
                );
                await refreshMessages();
              })
            }
          >
            使用纯文字
          </button>
          <a href="#assets">表情包采集与整理 →</a>
        </div>
      )}

      {(hasImage || textOnly) && (
        <div data-meme-preview="" className={styles.memeAttachmentPreview}>
          <strong data-meme-name="">
            {ref
              ? ref.asset_id
                ? "图库配图"
                : ref.artifact_id
                  ? "生成配图"
                  : "私信配图"
              : legacyImage
                ? asset?.title || selectedDraft?.meme_id || "已选图片"
                : textOnly
                  ? "纯文字"
                  : ""}
          </strong>
          {previewUrl && !imagePreviewError && (
            <figure>
              <img
                data-meme-image=""
                src={previewUrl}
                alt="已选私信配图"
                onError={() => setImagePreviewError(true)}
              />
            </figure>
          )}
          {imagePreviewError && (
            <span data-meme-fallback="" className="hint">
              图片暂时无法预览。
            </span>
          )}
          <p data-meme-availability="" className="hint">
            {ref
              ? illustrationStatus(ref)
              : legacyImage && assetUnavailable
                ? "当前图片已禁用或缺失，请更换图片或改用文字。"
                : ""}
          </p>
          <p data-image-mode="" className="hint">
            {legacyImage
              ? "只发一张图，文字可以留空。平台回执仅确认送达，动图播放需在接收端核对。"
              : hasImage && !awaitingChoice
                ? "先发图片，再向同一 UID 发送正文，各自取得平台回执。"
                : ""}
          </p>
        </div>
      )}

      {!hideEditor && (
        <label>
          <span data-text-label="">
            {legacyImage ? "文字备选（可留空，不会随图片发送）" : "私信内容"}
          </span>
          <textarea
            data-text=""
            rows={6}
            disabled={busy || (!editable && !isSelectedDirty)}
            readOnly={!editable}
            value={editorText}
            onChange={(e) => {
              if (!selectedDraft || !currentEditKey) return;
              const nextText = e.target.value;
              setEdits((prev) => {
                const next = new Map(prev);
                if (nextText === (selectedDraft.text || "")) next.delete(currentEditKey);
                else next.set(currentEditKey, nextText);
                return next;
              });
            }}
          />
        </label>
      )}

      <div className="actions" style={{ marginTop: 10 }}>
        {editable && (
          <>
            <button
              type="button"
              data-review="edit"
              disabled={busy || missingText}
              onClick={() =>
                void runAction(async () => {
                  if (!selectedDraft) return;
                  const result = await apiPost<
                    "/api/v1/operations/messages/drafts/{identity}/review",
                    MessageDraft
                  >("/api/v1/operations/messages/drafts/{identity}/review", {
                    pathParams: { identity: selectedDraft.id },
                    body: {
                      action: "edit",
                      text: editorText,
                      updated_at: selectedDraft.updated_at,
                      expected_image: selectedDraft.illustration ?? null,
                    },
                  });
                  applyDraftResult(result, selectedDraft.id);
                  await refreshMessages();
                })
              }
            >
              保存草稿
            </button>
            <button
              type="button"
              data-review="approve"
              className="primary"
              disabled={busy || needsImagePreview || blocked || missingText}
              onClick={() =>
                void runAction(async () => {
                  if (!selectedDraft) return;
                  const result = await apiPost<
                    "/api/v1/operations/messages/drafts/{identity}/review",
                    MessageDraft
                  >("/api/v1/operations/messages/drafts/{identity}/review", {
                    pathParams: { identity: selectedDraft.id },
                    body: {
                      action: "approve",
                      text: editorText,
                      updated_at: selectedDraft.updated_at,
                      expected_image: selectedDraft.illustration ?? null,
                    },
                  });
                  applyDraftResult(result, selectedDraft.id);
                  await refreshMessages();
                })
              }
            >
              审核通过
            </button>
            <button
              type="button"
              data-review="reject"
              disabled={busy}
              onClick={() =>
                void runAction(async () => {
                  if (!selectedDraft) return;
                  const result = await apiPost<
                    "/api/v1/operations/messages/drafts/{identity}/review",
                    MessageDraft
                  >("/api/v1/operations/messages/drafts/{identity}/review", {
                    pathParams: { identity: selectedDraft.id },
                    body: {
                      action: "reject",
                      text: editorText,
                      updated_at: selectedDraft.updated_at,
                      expected_image: selectedDraft.illustration ?? null,
                    },
                  });
                  applyDraftResult(result, selectedDraft.id);
                  await refreshMessages();
                })
              }
            >
              拒绝
            </button>
            <button
              type="button"
              data-copy=""
              disabled={
                hasImage ||
                !selectedDraft ||
                !["approved", "copied"].includes(selectedDraft.status) ||
                isSelectedDirty ||
                busy
              }
              onClick={() =>
                void runAction(async () => {
                  if (!selectedDraft) return;
                  await navigator.clipboard.writeText(editorText);
                  const result = await apiPost<
                    "/api/v1/operations/messages/drafts/{identity}/review",
                    MessageDraft
                  >("/api/v1/operations/messages/drafts/{identity}/review", {
                    pathParams: { identity: selectedDraft.id },
                    body: { action: "copy" },
                  });
                  applyDraftResult(result, selectedDraft.id);
                  await refreshMessages();
                })
              }
            >
              复制已审核内容
            </button>
            <button
              type="button"
              data-send=""
              className="primary"
              disabled={
                !selectedDraft ||
                awaitingChoice ||
                !(legacyImage
                  ? ["pending_review", "approved", "copied"]
                  : ["approved", "copied"]
                ).includes(selectedDraft.status) ||
                isSelectedDirty ||
                busy ||
                assetUnavailable || blocked || missingText ||
                !policy?.enabled ||
                !policy?.credentials_configured
              }
              onClick={() =>
                void runAction(async () => {
                  if (!selectedDraft) return;
                  try {
                    if (selectedDraft.message_kind === "image") {
                      await apiPost(
                        "/api/v1/operations/messages/drafts/{identity}/review",
                        {
                          pathParams: { identity: selectedDraft.id },
                          body: {
                            action: "approve",
                            updated_at: selectedDraft.updated_at,
                            expected_image: selectedDraft.illustration ?? null,
                          },
                        }
                      );
                    }
                    const result = await apiPost<
                      "/api/v1/operations/messages/drafts/{identity}/send",
                      MessageDraft
                    >("/api/v1/operations/messages/drafts/{identity}/send", {
                      pathParams: { identity: selectedDraft.id },
                    });
                    applyDraftResult(result, selectedDraft.id);
                    if (result.status === "published") {
                      emitNotice(
                        selectedDraft.message_kind === "image"
                          ? "单张图片已发送，平台回执已保存。"
                          : "私信已发送，平台回执已保存。"
                      );
                    }
                  } finally {
                    await refreshMessages();
                  }
                })
              }
            >
              {legacyImage ? "批准并发送图片" : "发送已审核私信"}
            </button>
          </>
        )}

        {selectedDraft?.reply_eligible !== false && canContinueOrRetry && !hideRetryForGeneration && (
          <button
            type="button"
            data-retry=""
            disabled={busy}
            onClick={() =>
              void runAction(async () => {
                if (!selectedDraft) return;
                await apiPost(
                  "/api/v1/operations/messages/drafts/{identity}/retry",
                  { pathParams: { identity: selectedDraft.id } }
                );
                await refreshMessages();
              })
            }
          >
            {draftState.continueAgreement ? "继续完成约定" : "重试生成"}
          </button>
        )}
      </div>

      <OperationContinuationCard
        value={selectedDraft?.continuation}
        channel="messages"
        localId={selectedDraft?.id}
        dirty={isSelectedDirty}
        entityStatus={selectedDraft?.status}
        onRefresh={() => refreshMessages()}
      />

      <pre data-receipt="" className="code-small" style={{ marginTop: 10 }}>
        {selectedDraft?.image_uploads?.length || selectedDraft?.delivery_steps?.length
          ? JSON.stringify(
              {
                图片上传: selectedDraft.image_uploads,
                分步送达: selectedDraft.delivery_steps,
                最终回执: selectedDraft.receipt,
              },
              null,
              2
            )
          : typeof selectedDraft?.receipt === "string"
            ? selectedDraft.receipt
            : selectedDraft?.receipt
              ? JSON.stringify(selectedDraft.receipt, null, 2)
              : selectedDraft?.status === "publish_uncertain"
                ? selectedDraft.error || ""
                : ""}
      </pre>
      <MemePickerModal
        open={Boolean(memePickerMode)}
        messageDraftId={memePickerMode?.draftId}
        selectedAssetId={memePickerMode?.selectedAssetId}
        description="选择启用的图片，保存后重新审核。"
        accept={ACCEPT_ALL_MEMES}
        onClose={() => setMemePickerMode(null)}
        onSelect={async (assetId, assetObj) => {
          if (!memePickerMode || !value || !selectedDraft) return;
          if (
            memePickerMode.draftId !== selectedDraft.id ||
            memePickerMode.account !== value.account_id ||
            memePickerMode.character !== selectedDraft.character_id
          ) {
            throw new Error("账号或草稿已变化，请重新选图。");
          }
          const ctx = memePickerMode;
          await apiPost("/api/v1/operations/messages/drafts/{identity}/review", {
            pathParams: { identity: ctx.draftId },
            body: {
              action: "edit",
              updated_at: ctx.updatedAt ?? selectedDraft.updated_at,
              ...(ctx.attach && assetId && assetObj
                ? {
                    image_ref: {
                      asset_id: assetId,
                      sha256: (assetObj as { sha256?: string }).sha256,
                    },
                  }
                : { meme_id: assetId }),
              text: editorText,
            },
          });
          if (assetObj && selectedDraft.character_id) {
            setMemeCache((prev) =>
              new Map(prev).set(
                `${selectedDraft.character_id}:${assetObj.asset_id}`,
                assetObj
              )
            );
          }
          if (currentEditKey) {
            setEdits((prev) => {
              const next = new Map(prev);
              next.delete(currentEditKey);
              return next;
            });
          }
          await refreshMessages();
        }}
      />
    </>
  );
}
