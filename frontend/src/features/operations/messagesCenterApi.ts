import { apiGet, apiPost } from "@/shared/api/client";
import type {
  AccountStatsResponse,
  ActivityRouteMode,
  ActorTier,
  FollowDraftItem,
  FollowDraftsResponse,
  MessagesCenterItem,
  MessagesCenterKind,
  MessagesCenterResponse,
  MessagesCenterUnreadSummary,
} from "./types";

export const MESSAGE_KIND_OPTIONS: ReadonlyArray<{
  key: MessagesCenterKind;
  label: string;
}> = [
  { key: "all", label: "全部" },
  { key: "mention", label: "@我" },
  { key: "reply", label: "回复" },
  { key: "like_received", label: "收到的赞" },
  { key: "system_notice", label: "系统通知" },
  { key: "new_follower", label: "新粉丝" },
  { key: "follow_update", label: "关注动态" },
  { key: "work_milestone", label: "作品里程碑" },
];

export const MESSAGE_KIND_LABELS: Record<string, string> = {
  mention: "@我",
  reply: "回复",
  comment_reply: "回复",
  own_content_comment: "作品评论",
  own_comment: "作品评论",
  like_received: "收到的赞",
  like: "收到的赞",
  system_notice: "系统通知",
  system: "系统通知",
  new_follower: "新粉丝",
  follow_update: "关注动态",
  work_milestone: "作品里程碑",
};

export interface ActorTierMeta {
  key: ActorTier;
  label: string;
  tone: "good" | "blue" | "amber" | "neutral";
}

export const ACTOR_TIER_FILTER_OPTIONS: ReadonlyArray<{
  key: "all" | ActorTier;
  label: string;
}> = [
  { key: "all", label: "全部身份" },
  { key: "bound_owner", label: "主人" },
  { key: "trusted_circle", label: "亲友" },
  { key: "mutual_or_following", label: "互关·关注" },
  { key: "familiar_viewer", label: "熟人" },
  { key: "stranger", label: "路人" },
];

export const ACTOR_TIER_META: Record<string, ActorTierMeta> = {
  bound_owner: { key: "bound_owner", label: "主人", tone: "good" },
  self_account: { key: "self_account", label: "本账号", tone: "blue" },
  trusted_circle: { key: "trusted_circle", label: "亲友", tone: "blue" },
  mutual_or_following: { key: "mutual_or_following", label: "互关·关注", tone: "amber" },
  familiar_viewer: { key: "familiar_viewer", label: "熟人", tone: "neutral" },
  stranger: { key: "stranger", label: "路人", tone: "neutral" },
};

export const ACTIVITY_ROUTING_KINDS: ReadonlyArray<{
  key: string;
  label: string;
  hint: string;
}> = [
  { key: "like_received", label: "收到的赞", hint: "点赞聚合通知" },
  { key: "system_notice", label: "系统通知", hint: "站内系统公告与审核提醒" },
  { key: "new_follower", label: "新粉丝", hint: "新增关注者" },
  { key: "follow_update", label: "关注动态", hint: "已关注 UP 主投稿/动态" },
  { key: "work_milestone", label: "作品里程碑", hint: "自有投稿播放/互动里程碑" },
];

export const ACTIVITY_ROUTING_TIERS: ReadonlyArray<{
  key: Exclude<ActorTier, "self_account">;
  label: string;
}> = [
  { key: "bound_owner", label: "主人" },
  { key: "trusted_circle", label: "亲友" },
  { key: "mutual_or_following", label: "互关·关注" },
  { key: "familiar_viewer", label: "熟人" },
  { key: "stranger", label: "路人" },
];

export const ACTIVITY_ROUTE_MODE_OPTIONS: ReadonlyArray<{
  value: ActivityRouteMode;
  label: string;
}> = [
  { value: "archive_only", label: "仅归档" },
  { value: "pulse_only", label: "脉冲提醒" },
  { value: "interact", label: "允许互动" },
];

export const DEFAULT_ACTIVITY_ROUTING: Record<string, Record<string, ActivityRouteMode>> = {
  like_received: {
    bound_owner: "pulse_only",
    trusted_circle: "pulse_only",
    mutual_or_following: "pulse_only",
    familiar_viewer: "archive_only",
    stranger: "archive_only",
  },
  system_notice: {
    bound_owner: "pulse_only",
    trusted_circle: "pulse_only",
    mutual_or_following: "pulse_only",
    familiar_viewer: "pulse_only",
    stranger: "pulse_only",
  },
  new_follower: {
    bound_owner: "pulse_only",
    trusted_circle: "pulse_only",
    mutual_or_following: "pulse_only",
    familiar_viewer: "pulse_only",
    stranger: "archive_only",
  },
  follow_update: {
    bound_owner: "archive_only",
    trusted_circle: "archive_only",
    mutual_or_following: "archive_only",
    familiar_viewer: "archive_only",
    stranger: "archive_only",
  },
  work_milestone: {
    bound_owner: "pulse_only",
    trusted_circle: "pulse_only",
    mutual_or_following: "pulse_only",
    familiar_viewer: "pulse_only",
    stranger: "pulse_only",
  },
};

function isValidRouteMode(value: unknown): value is ActivityRouteMode {
  return value === "archive_only" || value === "pulse_only" || value === "interact";
}

/** Merge server `activity_routing` over canonical M2 defaults so every matrix cell stays populated. */
export function normalizeActivityRouting(
  raw: Record<string, Record<string, ActivityRouteMode | string>> | null | undefined
): Record<string, Record<string, ActivityRouteMode>> {
  const next: Record<string, Record<string, ActivityRouteMode>> = {};
  for (const kindDef of ACTIVITY_ROUTING_KINDS) {
    const defaults = DEFAULT_ACTIVITY_ROUTING[kindDef.key] || {};
    const serverRow = raw && typeof raw[kindDef.key] === "object" ? raw[kindDef.key] : undefined;
    next[kindDef.key] = {};
    for (const tierDef of ACTIVITY_ROUTING_TIERS) {
      const candidate = serverRow?.[tierDef.key];
      next[kindDef.key][tierDef.key] = isValidRouteMode(candidate)
        ? candidate
        : defaults[tierDef.key] || "archive_only";
    }
  }
  return next;
}

export interface NormalizedAccountStats {
  available: boolean;
  follower: number | null;
  following: number | null;
  likes: number | null;
  views: number | null;
  follower24h: number | null;
  follower7d: number | null;
  likes24h: number | null;
  views24h: number | null;
  unread: MessagesCenterUnreadSummary;
  capturedAt: number | string | null;
  stale: boolean;
  staleReason: string | null;
  partial: boolean;
  partialReasons: string[];
}

function toFiniteNumber(val: unknown): number | null {
  if (typeof val === "number" && Number.isFinite(val)) return val;
  if (typeof val === "string" && val.trim() !== "") {
    const parsed = Number(val);
    if (Number.isFinite(parsed)) return parsed;
  }
  return null;
}

/** Normalize flat or nested account stats snapshots into display-ready numbers. */
export function normalizeAccountStats(raw: AccountStatsResponse | null | undefined): NormalizedAccountStats {
  const nestedStats = raw?.stats && typeof raw.stats === "object" ? raw.stats : undefined;
  const unreadRaw =
    raw?.unread && typeof raw.unread === "object"
      ? raw.unread
      : nestedStats?.unread && typeof nestedStats.unread === "object"
        ? (nestedStats.unread as MessagesCenterUnreadSummary)
        : {};
  const deltas = raw?.deltas || {};

  return {
    available: raw?.available !== false,
    follower: toFiniteNumber(raw?.follower ?? raw?.followers ?? nestedStats?.follower ?? nestedStats?.followers),
    following: toFiniteNumber(raw?.following ?? nestedStats?.following),
    likes: toFiniteNumber(raw?.likes ?? raw?.total_likes ?? nestedStats?.likes ?? nestedStats?.total_likes),
    views: toFiniteNumber(
      raw?.archive_views ??
        raw?.views ??
        raw?.total_views ??
        raw?.archive_view ??
        nestedStats?.archive_views ??
        nestedStats?.views ??
        nestedStats?.archive_view
    ),
    follower24h: toFiniteNumber(deltas.follower_24h),
    follower7d: toFiniteNumber(deltas.follower_7d),
    likes24h: toFiniteNumber(deltas.likes_24h),
    views24h: toFiniteNumber(deltas.views_24h),
    unread: unreadRaw,
    capturedAt: raw?.captured_at ?? null,
    stale: Boolean(raw?.stale),
    staleReason: raw?.stale_reason ?? raw?.error ?? null,
    partial: Boolean(raw?.partial),
    partialReasons: Array.isArray(raw?.partial_reasons) ? raw.partial_reasons.filter(Boolean) : [],
  };
}

export function formatSignedDelta(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "";
  if (value > 0) return `+${value}`;
  return String(value);
}

export function formatMetricCount(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "—";
  return value.toLocaleString("zh-CN");
}

function resolveRefHref(ref: string | null | undefined): string | null {
  if (!ref || typeof ref !== "string") return null;
  const trimmed = ref.trim();
  if (!trimmed) return null;
  if (/^https?:\/\//i.test(trimmed)) return trimmed;
  const bvMatch = trimmed.match(/BV[0-9A-Za-z]{10}/);
  if (bvMatch) {
    return `https://www.bilibili.com/video/${encodeURIComponent(bvMatch[0])}`;
  }
  const dynMatch = trimmed.match(/^dynamic:(\d+)$/);
  if (dynMatch) {
    return `https://t.bilibili.com/${encodeURIComponent(dynMatch[1])}`;
  }
  return null;
}

export function resolveMessagesCenterItemSourceHref(item: MessagesCenterItem): string | null {
  const direct = item.uri || item.source_href || item.href;
  if (direct && typeof direct === "string") return direct;
  const fromRef = resolveRefHref(item.target_ref);
  if (fromRef) return fromRef;
  if (item.bvid && /^BV[0-9A-Za-z]{10}$/.test(item.bvid)) {
    return `https://www.bilibili.com/video/${encodeURIComponent(item.bvid)}`;
  }
  const uid = item.actor_uid ?? item.sender_uid ?? item.uid;
  if (uid != null && /^\d+$/.test(String(uid))) {
    return `https://space.bilibili.com/${encodeURIComponent(String(uid))}`;
  }
  return null;
}

export function resolveFollowDraftSourceHref(draft: FollowDraftItem): string | null {
  if (draft.source_href) return draft.source_href;
  if (draft.source_url) return draft.source_url;
  const fromRef = resolveRefHref(draft.source_ref);
  if (fromRef) return fromRef;
  const bvid = draft.source_bvid || draft.bvid;
  if (bvid && /^BV[0-9A-Za-z]{10}$/.test(bvid)) {
    return `https://www.bilibili.com/video/${encodeURIComponent(bvid)}`;
  }
  if (draft.target_uid && /^\d+$/.test(String(draft.target_uid))) {
    return `https://space.bilibili.com/${encodeURIComponent(String(draft.target_uid))}`;
  }
  return null;
}

export interface MessagesCenterQueryParams {
  kind?: MessagesCenterKind;
  tier?: "all" | ActorTier;
  page?: number;
  page_size?: number;
}

export async function fetchMessagesCenter(
  params: MessagesCenterQueryParams,
  signal?: AbortSignal
): Promise<MessagesCenterResponse> {
  const query: {
    kind?: string;
    tier?: string | null;
    page?: number;
    page_size?: number;
  } = {
    kind: params.kind || "all",
    page: params.page ?? 1,
    page_size: params.page_size ?? 20,
  };
  if (params.tier && params.tier !== "all") {
    query.tier = params.tier;
  }
  return apiGet<"/api/v1/operations/messages-center", MessagesCenterResponse>(
    "/api/v1/operations/messages-center",
    {
      query,
      signal,
    }
  );
}

export async function fetchAccountStats(
  refresh = false,
  signal?: AbortSignal
): Promise<AccountStatsResponse> {
  return apiGet<"/api/v1/account/stats", AccountStatsResponse>("/api/v1/account/stats", {
    query: { refresh },
    signal,
  });
}

export async function fetchFollowDrafts(signal?: AbortSignal): Promise<FollowDraftItem[]> {
  const res = await apiGet<
    "/api/v1/operations/follow-drafts",
    FollowDraftsResponse | FollowDraftItem[]
  >("/api/v1/operations/follow-drafts", {
    signal,
  });
  if (Array.isArray(res)) return res;
  return Array.isArray(res?.items) ? res.items : [];
}

export async function approveFollowDraft(
  draftId: string | number
): Promise<FollowDraftItem | { draft: FollowDraftItem }> {
  return apiPost<
    "/api/v1/operations/follow-drafts/{draft_id}/approve",
    FollowDraftItem | { draft: FollowDraftItem },
    never
  >("/api/v1/operations/follow-drafts/{draft_id}/approve", {
    pathParams: { draft_id: Number(draftId) },
  });
}

export async function rejectFollowDraft(
  draftId: string | number,
  reason?: string
): Promise<FollowDraftItem | { draft: FollowDraftItem }> {
  return apiPost<
    "/api/v1/operations/follow-drafts/{draft_id}/reject",
    FollowDraftItem | { draft: FollowDraftItem },
    { reason?: string }
  >("/api/v1/operations/follow-drafts/{draft_id}/reject", {
    pathParams: { draft_id: Number(draftId) },
    ...(reason ? { body: { reason } } : {}),
  });
}
