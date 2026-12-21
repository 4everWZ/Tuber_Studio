import styles from "../Companion.module.css";
import type { PrivateCallRecord } from "../types";

const CALL_TYPE_LABELS: Record<string, string> = {
  companion: "陪伴来电",
  reminder: "提醒来电",
  appointment: "约定来电",
  followup: "跟进来电",
  urgent: "紧急来电",
};

export interface IncomingCallBannerProps {
  call: PrivateCallRecord;
  characterName?: string;
  remainingSeconds: number | null;
  busyAction: "" | "answering" | "rejecting";
  errorText?: string;
  onAccept: (call: PrivateCallRecord) => void;
  onReject: (call: PrivateCallRecord) => void;
}

export function IncomingCallBanner({
  call,
  characterName,
  remainingSeconds,
  busyAction,
  errorText,
  onAccept,
  onReject,
}: IncomingCallBannerProps) {
  const typeLabel = CALL_TYPE_LABELS[call.call_type] ?? "工坊来电";
  const wantsVisual =
    call.requested_media.includes("camera") || call.requested_media.includes("screen");
  const relatedSummary =
    call.related_item && typeof call.related_item.summary === "string"
      ? call.related_item.summary
      : null;

  return (
    <section
      id="incoming-call-banner"
      className={styles.incomingCallBanner}
      role="alertdialog"
      aria-labelledby="incoming-call-title"
      aria-describedby="incoming-call-reason"
    >
      <div className={styles.incomingCallHeader}>
        <strong id="incoming-call-title">
          {characterName ? `${characterName} 发来${typeLabel}` : `收到${typeLabel}`}
        </strong>
        {remainingSeconds !== null && (
          <span className={styles.incomingCallTimer} aria-live="off">
            {remainingSeconds}s 后转未接
          </span>
        )}
      </div>

      <p id="incoming-call-reason" className={styles.incomingCallReason}>
        {call.reason}
      </p>

      {relatedSummary && (
        <p className={styles.incomingCallMeta}>关联事项：{relatedSummary}</p>
      )}

      <p className={styles.incomingCallPrivacy}>
        {wantsVisual
          ? "接听后默认仅开启语音；摄像头与屏幕共享保持关闭，需你手动开启。"
          : "接听后仅开启语音，摄像头与屏幕共享保持关闭。"}
      </p>

      {errorText && (
        <p role="status" className={styles.incomingCallError}>
          {errorText}
        </p>
      )}

      <div className={styles.incomingCallActions}>
        <button
          id="incoming-call-accept"
          type="button"
          disabled={Boolean(busyAction)}
          onClick={() => onAccept(call)}
        >
          {busyAction === "answering" ? "正在接听…" : "接听（仅语音）"}
        </button>
        <button
          id="incoming-call-reject"
          type="button"
          disabled={Boolean(busyAction)}
          onClick={() => onReject(call)}
        >
          {busyAction === "rejecting" ? "正在拒接…" : "拒绝"}
        </button>
      </div>
    </section>
  );
}
