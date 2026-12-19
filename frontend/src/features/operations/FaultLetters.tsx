import { useState } from "react";
import { apiGet } from "@/shared/api/client";
import type { components } from "@/shared/api/schema";
import { errorMessage } from "@/shared/lib/errors";
import { formatTimestamp } from "@/shared/lib/formatters";

type Letter = components["schemas"]["FaultLetter"];

const decisions: Record<string, string> = {
  received: "角色已收信", silent: "已读，未提醒", recorded: "提醒已写入对话",
  sending: "提醒提交中", uncertain: "提醒结果待核对", unavailable: "提醒判断未完成",
  accepted: "提醒已受理", verified: "提醒已确认送达", failed: "提醒未送达",
  rejected: "提醒被拒绝",
};

export function FaultLetters() {
  const [rows, setRows] = useState<Letter[]>([]);
  const [busy, setBusy] = useState(false);
  const [more, setMore] = useState(false);
  const [error, setError] = useState("");

  async function read(before?: number) {
    setBusy(true);
    setError("");
    try {
      const page = await apiGet("/api/v1/agent/fault-letters", { query: { before, limit: 21 } });
      setRows(previous => [...(before ? previous : []), ...page.slice(0, 20)]);
      setMore(page.length > 20);
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <details onToggle={e => { if (e.currentTarget.open && !busy) void read(); }}>
      <summary>私信故障信</summary>
      <section aria-label="故障信记录">
        <div className="actions">
          <button type="button" disabled={busy} onClick={() => void read()}>刷新故障信</button>
          <span className="hint">系统按原任务恢复。查看记录不会重试发送。</span>
        </div>
        {error && <p role="alert">{error}</p>}
        {!busy && !error && !rows.length && <p>当前账号与角色没有故障信。</p>}
        {rows.map(row => (
          <article key={row.id}>
            <p>#{row.id} · {row.reason} · {formatTimestamp(row.updated_at)}
              {row.occurrences > 1 && " · 共 " + row.occurrences + " 次"}
              {row.wake_at != null && " · 下次处理 " + formatTimestamp(row.wake_at)}
            </p>
            <div className="actions">
              <span className="hint">
                {row.closed_at == null ? "处理中" : "已结束"} · {row.mail
                  ? decisions[row.mail.decision] || "提醒状态待核实" : "待投递给角色"}
              </span>
              {row.stage !== "sync" && <a href={"#messages/drafts/" + row.source_id}>打开原稿</a>}
            </div>
          </article>
        ))}
        {more && <button type="button" disabled={busy} onClick={() => void read(rows.at(-1)?.id)}>更早记录</button>}
      </section>
    </details>
  );
}
