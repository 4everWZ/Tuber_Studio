import type { OperationJsonResponse } from "@/shared/api/client";

export const draftDispositionPath = "/api/v1/operations/draft-dispositions/{channel}/{identity}";
export type DraftDisposition = NonNullable<OperationJsonResponse<typeof draftDispositionPath, "get">>;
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
