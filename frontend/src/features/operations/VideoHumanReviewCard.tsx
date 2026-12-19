import { useState } from "react";
import { StatusPill } from "@/shared";
import type { components } from "@/shared/api/schema";
import { formatRelativeTime } from "@/shared/lib/formatters";
import type { VideoHumanReview } from "./videoStudioTypes";

export type VideoReviewSubmission = components["schemas"]["VideoCutReviewArgs"];

const REVIEW_LABELS: Record<VideoHumanReview["status"], string> = {
  unavailable: "待合格成片", pending: "待人工复核", approved: "人工复核通过",
  returned: "已退回", stale: "版本已变化，待重新复核",
};

export function VideoHumanReviewCard({ review, disabled, onReview }: {
  review: VideoHumanReview;
  disabled: boolean;
  onReview: (body: VideoReviewSubmission) => void;
}) {
  const [narrative, setNarrative] = useState(false);
  const [visuals, setVisuals] = useState(false);
  const [audio, setAudio] = useState(false);
  const [note, setNote] = useState("");
  const checks = [
    { name: "叙事完整、事实与来源一致", value: narrative, set: setNarrative },
    { name: "画面、字幕与节奏合格", value: visuals, set: setVisuals },
    { name: "原声 / 配音、音画同步合格", value: audio, set: setAudio },
  ];
  function submit(decision: "approved" | "returned") {
    if (!review.content_hash) return;
    onReview({
      expected_content_hash: review.content_hash, version: review.version,
      narrative, visuals, audio, note: note.trim(), decision,
    });
  }
  return (
    <section className="panel" aria-label="人工成片复核">
      <div className="panel-heading">
        <strong>人工成片复核</strong>
        <StatusPill tone={review.deliverable ? "good" : "amber"} label={review.source_error ? "来源待复核" : REVIEW_LABELS[review.status]} />
      </div>
      {review.source_error && <p role="alert" className="hint">{review.source_error}</p>}
      {review.latest && (
        <p className="hint">
          最近复核 {formatRelativeTime(review.latest.reviewed_at)} ·{" "}
          {review.latest.decision === "approved" ? "通过" : "退回"}{review.latest.note && ` · ${review.latest.note}`}
        </p>
      )}
      {review.can_review && (
        <div style={{ display: "grid", gap: 8 }}>
          {checks.map(({ name, value, set }) => (
            <label key={name} className="actions" style={{ justifyContent: "start" }}>
              <input type="checkbox" disabled={disabled} checked={value} onChange={(e) => set(e.target.checked)} />
              {name}
            </label>
          ))}
          <label>
            <span className="hint">复核记录 / 退回原因</span>
            <textarea aria-label="复核记录 / 退回原因" rows={2} value={note} disabled={disabled}
              maxLength={2000} onChange={(e) => setNote(e.target.value)} />
          </label>
          <div className="actions">
            <button type="button" className="primary" disabled={disabled || !!review.source_error || !review.content_hash || !narrative || !visuals || !audio}
              onClick={() => submit("approved")}>通过当前版本</button>
            <button type="button" disabled={disabled || !review.content_hash || !note.trim()} onClick={() => submit("returned")}>退回修改</button>
          </div>
        </div>
      )}
      {review.history.length > 0 && (
        <details>
          <summary>历史复核（{review.history.length}）</summary>
          <ul>
            {review.history.map((item, index) => (
              <li key={index}>{formatRelativeTime(item.reviewed_at)} · {item.decision === "approved" ? "通过" : "退回"} ·{" "}
                {item.version}{item.note && ` · ${item.note}`}</li>
            ))}
          </ul>
        </details>
      )}
    </section>
  );
}
