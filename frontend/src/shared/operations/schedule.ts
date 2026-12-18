/** Older schedules omit the flag and follow the server's stop-on-end default. */
export function scheduleEndLabel(stopOnEnd?: boolean): string {
  return stopOnEnd === false ? "继续按基础设置运营" : "自动停止";
}
