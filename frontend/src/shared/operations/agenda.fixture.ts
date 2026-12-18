import type { AgendaStatus } from "./agenda";

export function agendaFixture(patch: Partial<AgendaStatus> = {}): AgendaStatus {
  const policy = {
    enabled: true, paused: false, sleep_start: "22:30", wake_time: "08:15",
    late_minutes: 35, late_nights_per_week: 2,
    modes: { painting: "auto", chat: "fixed" } as const, windows: [],
  };
  const activity = {
    id: "painting", name: "绘画", description: "整理素材", mode: "auto" as const,
    available: true, demand: true, active: true, manual: false, reason: "", phase: "准备",
    resources: ["画板"], checkpoint: "草图", minimum_seconds: 45, pausable: true,
  };
  return {
    now: 1796140800, timezone: "Asia/Taipei", revision: "r1", current: "painting", sleeping: false, until: null,
    reason: "接手空档", operations_enabled: true, discovery: false, inbox: true, paused: false,
    policy,
    activities: [
      activity,
      { ...activity, id: "chat", name: "闲聊", mode: "fixed", available: false, active: false,
        checkpoint: "", resources: [], reason: "频道未启用" },
    ],
    fields: [
      ...["enabled", "paused", "sleep_start", "wake_time", "late_minutes", "late_nights_per_week"].map((key) => "system.agenda." + key),
      ...["activity", "label", "enabled", "date", "start_time", "end_time"].map((key) => "system.agenda_window." + key),
    ].map((target) => ({
      target, title: target, kind: "field", settings_href: "#automation", read_only: true, risk_tier: "T1",
      domain: "system", description: "",
      value_schema: target.endsWith(".late_minutes") ? { minimum: 2, maximum: 75 } : {},
    })),
    window_defaults: {
      id: "new", activity: "painting", enabled: true, label: "", date: null, weekdays: [],
      start_time: "21:10", end_time: "00:30",
    },
    windows: [],
    ...patch,
  };
}
