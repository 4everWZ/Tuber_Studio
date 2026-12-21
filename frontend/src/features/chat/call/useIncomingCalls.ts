import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, apiGet, apiPost } from "@/shared/api/client";
import { streamSseRequest } from "@/shared/api/sse";
import type { PrivateCallRecord, PrivateCallSnapshot } from "../types";

export interface UseIncomingCallsOptions {
  active: boolean;
  characterKey: string;
  onUnauthorized?: () => void;
}

export function useIncomingCalls({
  active,
  characterKey,
  onUnauthorized,
}: UseIncomingCallsOptions) {
  const [snapshot, setSnapshot] = useState<PrivateCallSnapshot | null>(null);
  const [busyAction, setBusyAction] = useState<"" | "answering" | "rejecting">("");
  const [errorText, setErrorText] = useState("");
  const [remainingSeconds, setRemainingSeconds] = useState<number | null>(null);
  const onUnauthorizedRef = useRef(onUnauthorized);
  onUnauthorizedRef.current = onUnauthorized;

  const refresh = useCallback(async (signal?: AbortSignal) => {
    try {
      const next = await apiGet<"/api/v1/agent/private-call/state", PrivateCallSnapshot>(
        "/api/v1/agent/private-call/state",
        { signal }
      );
      if (!signal?.aborted) {
        setSnapshot(next);
        setErrorText("");
      }
    } catch {
      // Ignore transient polling failures; SSE reconnect will recover.
    }
  }, []);

  useEffect(() => {
    if (!active) {
      setSnapshot(null);
      setRemainingSeconds(null);
      return;
    }
    let disposed = false;
    let reconnectTimer: ReturnType<typeof setTimeout> | undefined;
    const abort = new AbortController();

    async function connect() {
      if (disposed || abort.signal.aborted) return;
      try {
        await streamSseRequest<void>("/api/v1/agent/private-call/events", {
          method: "GET",
          signal: abort.signal,
          requireDone: false,
          onUnauthorized: onUnauthorizedRef.current,
          onEvent(event, data) {
            if (disposed) return;
            if (
              (event === "ready" || event === "call_ringing" || event === "call_state") &&
              data &&
              typeof data === "object"
            ) {
              setSnapshot(data as PrivateCallSnapshot);
              setErrorText("");
            }
          },
        });
      } catch (error) {
        if (error instanceof ApiError && [401, 403, 404, 405].includes(error.status)) {
          return;
        }
      }
      if (!disposed && !abort.signal.aborted) {
        reconnectTimer = setTimeout(() => void connect(), 2500);
      }
    }

    void connect();
    return () => {
      disposed = true;
      abort.abort();
      if (reconnectTimer) clearTimeout(reconnectTimer);
    };
  }, [active, characterKey]);

  const ringing = snapshot?.ringing ?? null;

  useEffect(() => {
    if (!ringing?.expires_at) {
      setRemainingSeconds(null);
      return;
    }
    const update = () => {
      const left = Math.max(0, Math.ceil((ringing.expires_at ?? 0) - Date.now() / 1000));
      setRemainingSeconds(left);
      if (left === 0) {
        void refresh();
      }
    };
    update();
    const timer = setInterval(update, 1000);
    return () => clearInterval(timer);
  }, [ringing?.call_id, ringing?.expires_at, refresh]);

  const acceptRinging = useCallback(async (callId: string): Promise<PrivateCallRecord | null> => {
    setBusyAction("answering");
    setErrorText("");
    try {
      const record = await apiPost<"/api/v1/agent/private-call/calls/{call_id}/answer", PrivateCallRecord>(
        "/api/v1/agent/private-call/calls/{call_id}/answer",
        { pathParams: { call_id: callId } }
      );
      await refresh();
      return record;
    } catch (error) {
      setErrorText(error instanceof Error ? error.message : "接听失败");
      await refresh();
      return null;
    } finally {
      setBusyAction("");
    }
  }, [refresh]);

  const rejectRinging = useCallback(async (callId: string): Promise<void> => {
    setBusyAction("rejecting");
    setErrorText("");
    try {
      await apiPost<
        "/api/v1/agent/private-call/calls/{call_id}/reject",
        PrivateCallRecord,
        { reason?: string }
      >("/api/v1/agent/private-call/calls/{call_id}/reject", {
        pathParams: { call_id: callId },
        body: { reason: "owner_rejected" },
      });
    } catch (error) {
      setErrorText(error instanceof Error ? error.message : "拒接失败");
    } finally {
      setBusyAction("");
      await refresh();
    }
  }, [refresh]);

  const latestMissed = snapshot?.recent?.find((item) => item.state === "missed") ?? null;

  return {
    snapshot,
    ringing,
    latestMissed,
    remainingSeconds,
    busyAction,
    errorText,
    refresh,
    acceptRinging,
    rejectRinging,
  };
}
