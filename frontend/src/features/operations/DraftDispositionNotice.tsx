import { useEffect, useState } from "react";
import { apiGet, type OperationJsonResponse } from "@/shared/api/client";

const endpoint = "/api/v1/operations/draft-dispositions/{channel}/{identity}";
export type DraftDisposition = NonNullable<OperationJsonResponse<typeof endpoint, "get">>;
export type DraftChannel = DraftDisposition["channel"];
export const draftChannels = { comments: "评论", browsing: "浏览评论", dynamics: "动态", messages: "私信" };
export const draftStorageLabels = { hot: "保留正文", packed: "已压缩", pruned: "正文已清理" };
export const draftDispositionReasons: Record<string, string> = {
  duplicate: "同源重复", superseded: "已由新稿替代", active: "自主稿", owner_review: "号主已审核或修改",
  owner_draft: "号主手稿", legacy_unclassified: "历史归属待核实",
};

export function draftHref(channel: DraftChannel, id: string, retired = false) {
  if (channel === "browsing" || channel === "comments") return `#comments/${retired ? "history" : "review"}/${channel}/${encodeURIComponent(id)}`;
  if (channel === "dynamics") return `#dynamics/posts/${encodeURIComponent(id)}`;
  return `#messages/drafts/${encodeURIComponent(id)}`;
}

export function DraftDispositionNotice({ channel, id, updatedAt }: { channel: DraftChannel; id: string | number; updatedAt?: number }) {
  const [value, setValue] = useState<DraftDisposition | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    setValue(null);
    void apiGet(endpoint, { pathParams: { channel, identity: String(id) }, signal: controller.signal })
      .then((result) => { if (!controller.signal.aborted) setValue(result); })
      .catch(() => { /* Existing detail retains the authoritative status and reason. */ });
    return () => controller.abort();
  }, [channel, id, updatedAt]);
  if (!value?.retired_at) return null;
  return <p className="hint">
    {draftDispositionReasons[value.reason] || value.reason}{" · "}{draftStorageLabels[value.storage]}
    {value.replacement_channel && value.replacement_id && <>{" · "}沿用 <a href={draftHref(value.replacement_channel, value.replacement_id)}>{draftChannels[value.replacement_channel]} #{value.replacement_id}</a></>}
  </p>;
}
