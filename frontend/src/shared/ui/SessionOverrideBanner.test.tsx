import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CONTROL_SYNC_EVENT, SessionOverrideBanner } from "./SessionOverrideBanner";

describe("SessionOverrideBanner", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("stays hidden when no active overrides exist", async () => {
    const fetchMock = vi.fn(async () =>
      Response.json({
        overrides: {
          live: { active: false, count: 0, overrides: {}, flat_overrides: {} },
        },
      })
    );
    vi.stubGlobal("fetch", fetchMock);

    const { container } = render(<SessionOverrideBanner domain="live" />);

    await waitFor(() => {
      expect(fetchMock).toHaveBeenCalledTimes(1);
    });
    expect(container.querySelector("[data-session-override-banner]")).toBeNull();
  });

  it("renders active overrides count, expandable details, and clears via DELETE /api/v1/control/overrides/live", async () => {
    let active = true;
    const requests: Array<{ url: string; method: string }> = [];
    const syncEvents: unknown[] = [];
    const onSync = (event: Event) => {
      syncEvents.push((event as CustomEvent).detail);
    };
    window.addEventListener(CONTROL_SYNC_EVENT, onSync);

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method || "GET";
        requests.push({ url, method });
        if (url === "/api/v1/control/overrides" && method === "GET") {
          return Response.json({
            overrides: {
              live: active
                ? {
                    active: true,
                    scope: "session",
                    preset_id: "chat_only",
                    count: 2,
                    flat_overrides: {
                      "scene.oc_variant": "q",
                      "music.enabled": false,
                    },
                  }
                : { active: false, count: 0, flat_overrides: {} },
            },
          });
        }
        if (url === "/api/v1/control/overrides/live" && method === "DELETE") {
          active = false;
          return Response.json({
            domain: "live",
            cleared: true,
            active_overrides: {
              live: { active: false, count: 0, flat_overrides: {} },
            },
          });
        }
        return new Response("Not Found", { status: 404 });
      })
    );

    const onCleared = vi.fn();
    render(<SessionOverrideBanner domain="live" onCleared={onCleared} />);

    await waitFor(() => {
      expect(
        screen.getByText(/当前处于临时覆盖模式（仅本次直播 \/ 排班有效，不影响默认配置）· 已覆盖 2 项/)
      ).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "查看明细" }));
    expect(screen.getByText("scene.oc_variant")).toBeInTheDocument();
    expect(screen.getByText(/q/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "恢复默认" }));

    await waitFor(() => {
      expect(requests.some((r) => r.url === "/api/v1/control/overrides/live" && r.method === "DELETE")).toBe(true);
      expect(onCleared).toHaveBeenCalledTimes(1);
    });

    expect(syncEvents.length).toBeGreaterThanOrEqual(1);
    expect(screen.queryByText(/当前处于临时覆盖模式/)).toBeNull();
    window.removeEventListener(CONTROL_SYNC_EVENT, onSync);
  });
});
