import type { components } from "@/shared/api/schema";

type Schemas = components["schemas"];
export type SocialOverview = Schemas["SocialOverview"];
export type SocialAccount = SocialOverview["channels"][number];
export type SocialConversation = SocialOverview["conversations"][number];
export type SocialThread = Schemas["SocialThread"];
export type TimelineQuery = { before?: string; after?: string; topic?: string };
export type SocialMessage = SocialThread["messages"][number];
export type SocialAccess = Required<Schemas["SocialAccess"]>;
export type SocialPermissionOverride = Schemas["SocialPermissionOverride"];
export type ExternalApprovalDispatch = Schemas["ExternalApprovalDispatch"];

const EMPTY_ACCESS: SocialAccess = {
  capabilities: [],
  mode: "manual",
  owner_commands: false,
  approval_confirmations: false,
  proactive_media: false,
  incoming_calls: false,
};

export function accessFor(overview: SocialOverview | null, channel: string): SocialAccess {
  return { ...EMPTY_ACCESS, ...overview?.policy.channels?.[channel] };
}

const CAPABILITIES: Record<string, string> = {
  direct: "收发私聊",
  group: "收发群聊",
  mentions: "接收提及",
  mention_send: "发送提及",
  quote: "引用消息",
  unmentioned: "未被提及时回应",
  proactive_direct: "主动私聊",
  proactive_group: "主动群聊",
  readback: "发送回执核对",
  image_direct: "私聊静图",
  gif_direct: "私聊 GIF",
  image_group: "群聊静图",
  gif_group: "群聊 GIF",
  receive_voice_direct: "私聊接收语音",
  receive_voice_group: "群聊接收语音",
  voice_direct: "私聊发送语音",
  voice_group: "群聊发送语音",
  inline_buttons: "交互确认按钮",
  call: "实时通话",
};

const ACCOUNT_STATES: Record<string, string> = {
  offline: "未连接", pending: "等待验证", connected: "已连接", revoked: "已断开",
};

const MESSAGE_STATES: Record<string, string> = {
  received: "已接收", blocked: "已拦截", silent: "自然结束", draft: "待审核草稿",
  sending: "发送中", accepted: "已受理", uncertain: "待核对", rejected: "未送达",
  verified: "确认送达", command: "号主指令", discarded: "已退回", handled: "已处理",
  manual: "等待处理", empty: "暂无消息", processing: "处理中",
};

export const capabilityLabel = (capability: string) => CAPABILITIES[capability] || capability;
export const accountLabel = (state: string) => ACCOUNT_STATES[state] || state;
export const messageLabel = (state: string) => MESSAGE_STATES[state] || state;
export const scopeLabel = (scope: string) => scope === "group" ? "群聊" : "私聊";

export function socialTime(value?: number) {
  if (!value) return "未记录";
  return new Date(value * 1000).toLocaleString("zh-CN", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

export type SocialMutation = (action: () => Promise<SocialOverview>, success?: string) => Promise<boolean>;
