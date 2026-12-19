import { apiGet, apiPost } from "@/shared/api/client";
import type { QueueDetail } from "./types";

export function keyOf(row: { channel: string; id: string | number } | null | undefined): string {
  return row ? `${row.channel}/${row.id}` : "";
}

export async function fetchQueueDetail(key: string, signal?: AbortSignal): Promise<QueueDetail> {
  const [rawChannel, identity] = key.split("/");
  if (!identity || (rawChannel !== "comments" && rawChannel !== "browsing" && rawChannel !== "jobs")) {
    throw new Error("未知草稿入口，请重新选择。");
  }
  const channel = rawChannel;
  const detail = await apiGet<"/api/v1/operations/comments/workbench/{channel}/{identity}", QueueDetail>(
    "/api/v1/operations/comments/workbench/{channel}/{identity}",
    { pathParams: { channel, identity }, signal }
  );
  // The comment detail projection stores a numeric id and omits channel.
  // The verified workbench route supplies the canonical identity.
  if (String(detail.id) !== identity || (detail.channel && detail.channel !== channel)) {
    throw new Error("返回的草稿与所选记录不一致，请刷新。");
  }
  return { ...detail, channel, id: identity };
}

export function isOlderDetail(incoming: QueueDetail, previous?: QueueDetail): boolean {
  return typeof previous?.updated_at === "number" && typeof incoming.updated_at === "number" &&
    incoming.updated_at < previous.updated_at;
}

export async function postQueueRowEndpoint(
  row: QueueDetail,
  endpoint: "review" | "publish" | "copy",
  body?: Record<string, unknown>
): Promise<Record<string, unknown>> {
  if (row.channel === "comments") {
    if (endpoint === "review") {
      return apiPost("/api/v1/operations/comments/drafts/{draft_id}/review", {
        pathParams: { draft_id: Number(row.id) },
        body: body as never,
      }) as Promise<Record<string, unknown>>;
    }
    if (endpoint === "publish") {
      return apiPost("/api/v1/operations/comments/drafts/{draft_id}/publish", {
        pathParams: { draft_id: Number(row.id) },
      }) as Promise<Record<string, unknown>>;
    }
    return apiPost("/api/v1/operations/comments/drafts/{draft_id}/copy", {
      pathParams: { draft_id: Number(row.id) },
    }) as Promise<Record<string, unknown>>;
  }
  if (row.channel !== "browsing") throw new Error("此记录不支持评论草稿操作。");
  if (endpoint === "review") {
    return apiPost("/api/v1/operations/intents/{identity}/review", {
      pathParams: { identity: row.id },
      body: body as never,
    }) as Promise<Record<string, unknown>>;
  }
  if (endpoint !== "publish") throw new Error("此记录不支持复制操作。");
  return apiPost("/api/v1/operations/intents/{identity}/publish", {
    pathParams: { identity: row.id },
  }) as Promise<Record<string, unknown>>;
}
