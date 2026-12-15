import type { VideoRangeInput, VideoSelectionInput } from "./types";

export type ShortcutInputAction = "agent_task" | "dynamic" | "browse" | "full_video";

interface ShortcutInputMeta {
  label: string;
  placeholder?: string;
  command?: string;
}

export const SHORTCUT_INPUTS: Record<ShortcutInputAction, ShortcutInputMeta> = {
  agent_task: { label: "交办任务", placeholder: "交代目标、材料和你需要的结果", command: "" },
  dynamic: { label: "写动态", placeholder: "输入动态主题", command: "发个动态" },
  browse: { label: "刷视频", placeholder: "输入话题、视频 BV 号或链接", command: "去刷视频" },
  full_video: { label: "看完整视频" },
};

export const SHORTCUT_QUERIES: Record<string, string> = {
  public_experiences: "查看公开经历",
  video_activity: "今天刷了多少视频",
  operation_control: "自主运营",
  live_status: "查看直播状态",
  clock: "现在几点",
  activity: "查看运营动态",
};

export const EMPTY_STARTER_PROMPTS: ReadonlyArray<{ label: string; prompt: string }> = [
  { label: "看看今天渠道动态", prompt: "今天有什么运营动态？" },
  { label: "帮我记住偏好", prompt: "记住我的沟通偏好：回答保持简洁清晰" },
  { label: "安排一次视频阅读", prompt: "去刷一个最近值得看的技术视频" },
];

export interface VideoRangeDraft {
  id: number;
  part: string;
  start: string;
  end: string;
}

export const DEFAULT_INPUT_PLACEHOLDER = "给 Aqua 发消息…";

export function parseVideoSelection(bvidInput: string, ranges: VideoRangeDraft[]): VideoSelectionInput {
  const bvid = /^(?:https:\/\/www\.bilibili\.com\/video\/)?(BV[0-9A-Za-z]{10})(?:\/?(?:[?#].*)?)$/.exec(
    bvidInput.trim()
  )?.[1];
  if (!bvid) {
    throw new Error("请输入有效的视频 BV 号或 B 站视频链接。");
  }
  const parsedRanges: VideoRangeInput[] = ranges.map((row) => {
    const part = Number(row.part);
    const start = Number(row.start);
    const end = Number(row.end);
    if (!Number.isFinite(part) || !Number.isFinite(start) || !Number.isFinite(end) || end <= start) {
      throw new Error("取材时段的终点须晚于起点。");
    }
    return { part, start, end };
  });
  return { bvid, ranges: parsedRanges };
}
