import type { OperationScheduleItem } from "./types";

/** Older schedules omit the flag and follow the server's stop-on-end default. */
export function scheduleEndLabel(stopOnEnd?: boolean): string {
  return stopOnEnd === false ? "继续按基础设置运营" : "自动停止";
}

export function scheduleResultLabel(item: Pick<OperationScheduleItem, "stop_on_end" | "end_behavior">): string {
  if (item.end_behavior === "inbox_only") return "停止探索，继续收件";
  if (item.end_behavior === "stop_all") return "自动停止全部运营";
  return scheduleEndLabel(item.stop_on_end);
}
