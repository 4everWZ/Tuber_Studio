import { useSyncExternalStore } from "react";
import { apiGet, apiPost, apiPut } from "@/shared/api/client";
import type { components } from "@/shared/api/schema";
import { errorMessage } from "@/shared/lib/errors";
import { CONTROL_SYNC_EVENT } from "@/shared/ui/SessionOverrideBanner";

export type AgendaStatus = components["schemas"]["AgendaStatus"];
export type AgendaUpdate = components["schemas"]["AgendaUpdate"];
export type AgendaWindow = components["schemas"]["AgendaWindow"];
type AgendaSkip = components["schemas"]["AgendaSkip"];

const path = "/api/v1/operations/automation/agenda";
type Snapshot = {
  status: AgendaStatus | null;
  error: string;
  saving: boolean;
  refreshing: boolean;
};
const initial: Snapshot = { status: null, error: "", saving: false, refreshing: false };

// All open views observe one server decision. A delayed GET must not replace a newer write.
let snapshot = initial;
const readers = new Set<() => void>();
let clock: number | undefined;
let request: AbortController | undefined;
let session = 0;

function publish(patch: Partial<Snapshot>) {
  snapshot = { ...snapshot, ...patch };
  for (const notify of readers) notify();
}

export async function refreshAgenda() {
  if (!readers.size || snapshot.saving) return;
  request?.abort();
  const current = new AbortController();
  request = current;
  publish({ refreshing: true });
  try {
    const status = await apiGet(path, { signal: current.signal });
    if (!status?.revision || !Array.isArray(status.activities)) throw new Error("日程数据不完整");
    if (!current.signal.aborted) publish({ status, error: "" });
  } catch (error) {
    if (!current.signal.aborted) publish({ error: errorMessage(error) });
  } finally {
    if (request === current) {
      request = undefined;
      publish({ refreshing: false });
    }
  }
}

function onVisible() {
  if (!document.hidden && !request) void refreshAgenda();
}

function subscribe(notify: () => void) {
  readers.add(notify);
  if (readers.size === 1) {
    document.addEventListener("visibilitychange", onVisible);
    window.addEventListener("focus", onVisible);
    window.addEventListener(CONTROL_SYNC_EVENT, refreshAgenda);
    clock = window.setInterval(onVisible, 5000);
    void refreshAgenda();
  }
  return () => {
    readers.delete(notify);
    if (readers.size) return;
    window.clearInterval(clock);
    document.removeEventListener("visibilitychange", onVisible);
    window.removeEventListener("focus", onVisible);
    window.removeEventListener(CONTROL_SYNC_EVENT, refreshAgenda);
    request?.abort();
    request = undefined;
    if (!snapshot.saving) snapshot = initial;
  };
}

export function useAgenda() {
  return useSyncExternalStore(subscribe, () => snapshot);
}

export function resetAgenda() {
  session++;
  request?.abort();
  request = undefined;
  publish(initial);
}

export async function changeAgenda(body: AgendaUpdate | AgendaSkip) {
  if (snapshot.saving) return null;
  const started = session;
  request?.abort();
  request = undefined;
  publish({ saving: true, refreshing: false });
  try {
    const status = "occurrence" in body
      ? await apiPost("/api/v1/operations/automation/agenda/skip", { body })
      : await apiPut(path, { body });
    if (started !== session) return null;
    publish({ status, saving: false, error: "" });
    return status;
  } catch (error) {
    if (started !== session) return null;
    publish({ saving: false });
    void refreshAgenda();
    throw error;
  }
}
