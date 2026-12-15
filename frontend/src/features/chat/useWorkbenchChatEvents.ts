import { useEffect } from "react";
import { ApiError } from "@/shared/api/client";
import { subscribeAgentChatEvents } from "@/shared/api/sse";
import { dispatchControlSync } from "@/shared/ui/SessionOverrideBanner";
import { dispatchAutomationSync } from "./types";
import type { ChatEventListener } from "./CompanionContext";

/** The authenticated workbench owns the existing push stream even off the Chat route. */
export function useWorkbenchChatEvents(onUnauthorized: () => void, onEvent: ChatEventListener) {
  useEffect(() => {
    let reconnect: ReturnType<typeof setTimeout> | undefined;
    let controller: AbortController | undefined;
    let disposed = false;
    async function connect() {
      if (disposed) return;
      controller = new AbortController();
      try {
        await subscribeAgentChatEvents({
          signal: controller.signal,
          onUnauthorized,
          onEvent(event, data) {
            if (disposed) return;
            if (event === "control_updated") {
              const payload = data && typeof data === "object" ? data as Record<string, unknown> : {};
              dispatchControlSync({
                domains: Array.isArray(payload.domains)
                  ? payload.domains.filter((value): value is string => typeof value === "string")
                  : undefined,
                scope: typeof payload.scope === "string" ? payload.scope : undefined,
                batch_id: typeof payload.batch_id === "string" ? payload.batch_id : undefined,
                action: typeof payload.action === "string" ? payload.action : undefined,
                active_overrides: payload.active_overrides && typeof payload.active_overrides === "object"
                  ? payload.active_overrides as Record<string, unknown>
                  : undefined,
                refresh: true,
              });
            }
            if (event === "control_updated" || event === "delivery") {
              dispatchAutomationSync({ refresh: true });
            }
            onEvent(event, data);
          },
        });
      } catch (error) {
        if (error instanceof ApiError && [401, 403, 404, 405].includes(error.status)) return;
      }
      if (!disposed) reconnect = setTimeout(() => void connect(), 2000);
    }
    void connect();
    return () => {
      disposed = true;
      controller?.abort();
      clearTimeout(reconnect);
    };
  }, [onUnauthorized, onEvent]);
}
