import { useSyncExternalStore } from "react";

export const DISPLAY_TIMEZONE_STORAGE_KEY = "aqua.displayTimezone";

export const DISPLAY_TIMEZONE_PRESETS = [
  { value: "", label: "跟随浏览器默认" },
  { value: "Asia/Shanghai", label: "Asia/Shanghai（北京时间）" },
  { value: "Asia/Taipei", label: "Asia/Taipei（台北时间）" },
  { value: "UTC", label: "UTC（协调世界时）" },
] as const;

export const CUSTOM_TIMEZONE_OPTION = "__custom__";

const listeners = new Set<() => void>();
let memoryTimezone = "";
let storageBound = false;

export function isValidIanaTimeZone(tz: string): boolean {
  const trimmed = tz.trim();
  if (!trimmed) return false;
  try {
    new Intl.DateTimeFormat("en-US", { timeZone: trimmed });
    return true;
  } catch {
    return false;
  }
}

export function resolveBrowserTimeZone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "";
  } catch {
    return "";
  }
}

function readStoredTimezone(): string {
  if (typeof localStorage === "undefined") return memoryTimezone;
  try {
    const raw = localStorage.getItem(DISPLAY_TIMEZONE_STORAGE_KEY)?.trim() || "";
    if (!raw) return "";
    return isValidIanaTimeZone(raw) ? raw : "";
  } catch {
    return memoryTimezone;
  }
}

function bindStorageListener(): void {
  if (storageBound || typeof window === "undefined") return;
  storageBound = true;
  window.addEventListener("storage", (event) => {
    if (event.key === DISPLAY_TIMEZONE_STORAGE_KEY) {
      memoryTimezone = readStoredTimezone();
      for (const listener of listeners) {
        listener();
      }
    }
  });
}

export function getDisplayTimezone(): string {
  return readStoredTimezone();
}

export function setDisplayTimezone(value: string): string {
  const trimmed = value.trim();
  if (trimmed && !isValidIanaTimeZone(trimmed)) {
    throw new Error(`无效的 IANA 时区标识：${trimmed}`);
  }
  memoryTimezone = trimmed;
  if (typeof localStorage !== "undefined") {
    try {
      if (trimmed) {
        localStorage.setItem(DISPLAY_TIMEZONE_STORAGE_KEY, trimmed);
      } else {
        localStorage.removeItem(DISPLAY_TIMEZONE_STORAGE_KEY);
      }
    } catch {
      // Ignore storage quota or restricted-mode errors; in-memory preference remains active.
    }
  }
  for (const listener of listeners) {
    listener();
  }
  return trimmed;
}

export function subscribeDisplayTimezone(listener: () => void): () => void {
  bindStorageListener();
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function useDisplayTimezone(): string {
  return useSyncExternalStore(
    subscribeDisplayTimezone,
    getDisplayTimezone,
    () => ""
  );
}

export function isPresetDisplayTimezone(tz: string): boolean {
  return DISPLAY_TIMEZONE_PRESETS.some((preset) => preset.value === tz);
}

export function getEffectiveTimeZone(tz?: string): string | undefined {
  const candidate = (tz ?? getDisplayTimezone()).trim();
  if (!candidate) return undefined;
  return isValidIanaTimeZone(candidate) ? candidate : undefined;
}

export function getDisplayTimezoneLabel(tz?: string): string {
  const current = (tz ?? getDisplayTimezone()).trim();
  if (!current) {
    const browserTz = resolveBrowserTimeZone();
    return browserTz ? `浏览器默认（${browserTz}）` : "浏览器默认";
  }
  return current;
}
