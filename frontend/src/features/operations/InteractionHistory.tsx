import { useEffect, useState } from "react";
import { apiGet } from "@/shared/api/client";
import type { components } from "@/shared/api/schema";
import { errorMessage } from "@/shared/lib/errors";
import { socialTime, type SocialOverview } from "./socialModel";
import styles from "./SocialPage.module.css";

type RecordView = components["schemas"]["InteractionRecord"];
const labels: Record<RecordView["action"], string> = {
  reply: "接话", meme: "只发表情", reply_meme: "图文回应", like: "点赞", dislike: "点踩", silence: "自然收尾",
};

export function InteractionHistory({ overview }: { overview: SocialOverview }) {
  const [rows, setRows] = useState<RecordView[] | null>(null);
  const [error, setError] = useState("");
  const [pending, setPending] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    apiGet("/api/v1/operations/interactions", { signal: controller.signal })
      .then((result) => { if (!controller.signal.aborted) { setRows(result); setError(""); } })
      .catch((err) => { if (!controller.signal.aborted) setError(errorMessage(err)); });
    return () => controller.abort();
  }, [overview]);
  const channelNames = new Map(overview.channels.map(({ profile }) => [profile.id, profile.name]));
  const visible = rows?.filter((row) => !pending || row.pending);
  return <section className={styles.card} aria-label="互动判断记录">
    <div className={styles.summary}>
      <h2>近期互动判断</h2>
      <label><input type="checkbox" checked={pending} onChange={(event) => setPending(event.target.checked)} /> 仅看当时有待跟进事项的判断</label>
    </div>
    <p className={styles.minor}>仅显示当时的判断和原因。实际送达请查看各会话或发布记录。</p>
    {error && <p role="alert" className={styles.error}>{error}</p>}
    {!error && !rows && <p role="status">正在读取判断…</p>}
    {visible?.length === 0 && <p className={styles.empty}>暂无符合条件的记录</p>}
    {visible?.map((row, index) => <article key={row.at + "/" + index} className={styles.judgement}>
      <span className={styles.minor}>{socialTime(row.at)} · {channelNames.get(row.channel) ?? row.channel}</span>
      <strong>{labels[row.action]}</strong>
      <span>{row.reason}</span>
      <div className={styles.line}>
        {row.pending && <span className={styles.badge}>仍需跟进</span>}
        {row.reopened && <span className={styles.badge}>重新接话</span>}
      </div>
    </article>)}
  </section>;
}
