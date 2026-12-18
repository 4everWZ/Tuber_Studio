import type { components } from "@/shared/api/schema";

export type ReplayStatus = components["schemas"]["ReplayStatus"];
export type Policy = ReplayStatus["policy"];
export type Recording = ReplayStatus["recordings"][number];
export type Clip = ReplayStatus["clips"][number];
export type EventItem = Recording["events"][number];
export type Candidate = Recording["candidates"][number];
export type Space = ReplayStatus["space"];
export type Asset = Space["assets"][number];
export type Segment = Pick<Recording["segments"][number], "id" | "state" | "reason" | "start_ms" | "end_ms" | "url">;
export type Limits = Pick<ReplayStatus, "max_drift_ms" | "min_clip_ms" | "max_title_chars">;
export type RangeDraft = { start: string; end: string };
export type ClipDraft = { title: string; ranges: RangeDraft[]; candidateId?: string };

const phases: Record<string, string> = {
  recording: "录制中", processing: "处理中", ended: "已结束", interrupted: "录制中断",
  expired: "整场已过期", ready: "可用", missing: "文件缺失", failed: "处理失败", isolated: "已隔离",
  pending: "待筛选", extracting: "提取中", saved: "已保存", discarded: "已舍弃", gap: "缺段",
  live: "直播中", paused: "已暂停", winding_down: "下播收尾", stopped: "未开播",
  writing: "写入中", unclassified: "归属待核实", managed: "由原模块管理", changed: "文件已变更",
};
export const stateLabel = (value: string) => phases[value] || value;

export function spaceBytes(value: number): string {
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let index = 0;
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024;
    index++;
  }
  return Number(value.toFixed(2)) + " " + units[index];
}

export function timecode(ms: number, precise = false): string {
  const padded = (n: number) => String(Math.floor(n)).padStart(2, "0");
  const seconds = ms / 1000;
  const h = seconds >= 3600 ? padded(seconds / 3600) + ":" : "";
  const fraction = precise ? "." + String(Math.floor(ms % 1000)).padStart(3, "0") : "";
  return h + padded((seconds / 60) % 60) + ":" + padded(seconds % 60) + fraction;
}

export function segmentsFor(source: Recording | Clip): Segment[] {
  if ("segments" in source) return [...source.segments].sort((a, b) => a.start_ms - b.start_ms);
  return [{
    id: source.id, start_ms: 0, end_ms: source.duration_ms, url: source.url,
    state: source.url ? "ready" : "missing", reason: "",
  }];
}

export function playable(row: Segment) {
  return row.state === "ready" && !!row.url && row.end_ms > row.start_ms;
}

function sourceRanges(row: Candidate | Clip) {
  return row.ranges?.length ? row.ranges : [{ start_ms: row.start_ms, end_ms: row.end_ms }];
}

export function sourceTimes(row: Candidate | Clip) {
  return sourceRanges(row).map(({ start_ms, end_ms }) =>
    timecode(start_ms, true) + " – " + timecode(end_ms, true),
  ).join("、");
}

export function toDraft(candidate: Candidate): ClipDraft {
  return {
    candidateId: candidate.id,
    title: candidate.title,
    ranges: sourceRanges(candidate).map(({ start_ms, end_ms }) => ({
      start: String(start_ms / 1000), end: String(end_ms / 1000),
    })),
  };
}

export function clipRange(draft: RangeDraft, segments: Segment[], limits: Limits) {
  const start = Math.round(Number(draft.start) * 1000);
  const end = Math.round(Number(draft.end) * 1000);
  let problem = "";
  if (!draft.start.trim() || !draft.end.trim() || !Number.isFinite(start) || !Number.isFinite(end) || start < 0) {
    problem = "请填写入点和出点。";
  } else if (end - start < limits.min_clip_ms) {
    problem = "出点需比入点至少晚 " + (limits.min_clip_ms / 1000) + " 秒。";
  } else {
    let cursor = start;
    for (const part of segments) {
      if (part.end_ms <= cursor || part.start_ms >= end) continue;
      if (!playable(part) || part.start_ms > cursor + (cursor === start ? 0 : limits.max_drift_ms)) break;
      cursor = part.end_ms;
      if (cursor >= end) break;
    }
    if (cursor < end) problem = "选段超出可播放范围或跨越缺段，请调整入点和出点。";
  }
  return { start, end, problem };
}

export function clipSelection(draft: ClipDraft, segments: Segment[], limits: Limits) {
  const parts = draft.ranges.map((part) => clipRange(part, segments, limits));
  const invalid = parts.findIndex(({ problem, start }, i) =>
    !!problem || (i > 0 && start < parts[i - 1].end),
  );
  const message = invalid < 0 ? "" : parts[invalid].problem || "时段须按先后顺序排列，不能重叠。";
  return {
    parts,
    duration: parts.reduce((total, { start, end }) => total + end - start, 0),
    problem: parts.length > 1 && message ? "时段 " + (invalid + 1) + " · " + message : message,
    start: parts[0].start, end: parts[parts.length - 1].end,
    ranges: parts.map(({ start, end }) => ({ start_ms: start, end_ms: end })),
  };
}
