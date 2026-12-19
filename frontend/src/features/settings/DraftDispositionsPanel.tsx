import { useState } from "react";
import { apiGet, type OperationJsonResponse } from "@/shared/api/client";
import { useDisplayTimezone } from "@/shared/lib/displayTimezone";
import { formatTimestamp } from "@/shared/lib/formatters";
import { errorMessage } from "@/shared/lib/errors";
import { draftChannels, draftDispositionReasons, draftHref, draftStorageLabels } from "@/shared/operations/draftDispositions";

const endpoint = "/api/v1/operations/draft-dispositions";
type Page = OperationJsonResponse<typeof endpoint, "get">;

export function DraftDispositionsPanel() {
  const [page, setPage] = useState<Page | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const timeZone = useDisplayTimezone();
  async function read(before?: number | null) {
    setBusy(true);
    setError("");
    try {
      setPage(await apiGet(endpoint, { query: { limit: 30, ...(before ? { before } : {}) } }));
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusy(false);
    }
  }
  return (
    <section aria-label="草稿处理记录">
      <div className="panel-heading">
        <h3>草稿处理记录</h3>
        <button type="button" disabled={busy} onClick={() => void read()}>查看当前账号与角色记录</button>
      </div>
      {error && <p role="alert">{error}</p>}
      {page && <>
        {page.items.length === 0 ? <p className="hint">暂无处理记录。</p> : <ul>
          {page.items.map((item) => <li key={`${item.channel}/${item.draft_id}`}>
            <a href={draftHref(item.channel, item.draft_id, !!item.retired_at || !["approved", "pending_review"].includes(item.status))}>{draftChannels[item.channel]} #{item.draft_id}</a>
            {" · "}{draftDispositionReasons[item.reason] || item.reason}{" · "}{item.protected ? "受保护" : draftStorageLabels[item.storage]}
            {" · "}{formatTimestamp(item.updated_at, { timeZone })}
            {item.replacement_channel && item.replacement_id && <>{" · "}沿用 <a href={draftHref(item.replacement_channel, item.replacement_id)}>{draftChannels[item.replacement_channel]} #{item.replacement_id}</a></>}
          </li>)}
        </ul>}
        {page.next_before != null && <button type="button" disabled={busy} onClick={() => void read(page.next_before)}>下一页</button>}
      </>}
    </section>
  );
}
