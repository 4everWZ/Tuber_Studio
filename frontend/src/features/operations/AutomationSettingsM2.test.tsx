import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearDirtyRegistry } from "@/shared/lib/dirtyRegistry";
import { operationsStore } from "@/shared/operations/operationsStore";
import { AutomationSettingsPage } from "./AutomationSettingsPage";
import { DiscoverySourceForm } from "./DiscoveryPanel";
import { PermissionMatrix } from "./PermissionMatrix";
import type { AutomationStatus } from "./types";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeM2Status(overrides: Partial<AutomationStatus> = {}): AutomationStatus {
  return {
    state: "off",
    policy: { enabled: false, emergency: false },
    vision: { images: true },
    automatic_sending_ready: true,
    blockers: [],
    settings: {
      discovery_enabled: true,
      daily_watch_limit: 0,
      daily_coin_limit: 0,
      max_replies_per_video: 2,
      max_per_hour: 5,
      max_per_day: 20,
      interval_seconds: 300,
      workers: 4,
      candidate_limit: 20,
      decision_max_tokens: 8192,
      deadline_seconds: 1800,
      business_timezone: "Asia/Taipei",
      frame_sampling: "baseline",
      top_level_enabled: true,
      top_level_auto_publish: false,
      reply_enabled: true,
      reply_auto_publish: false,
      comment_like_enabled: false,
      comment_like_auto_publish: false,
      video_like_enabled: false,
      video_like_auto_publish: false,
      dynamic_like_enabled: false,
      dynamic_like_auto_publish: false,
      video_fav_enabled: false,
      video_fav_auto_publish: false,
      video_coin_enabled: false,
      video_coin_auto_publish: false,
      follow_draft_enabled: true,
      like_feed_enabled: true,
      system_notice_enabled: true,
      follower_feed_enabled: true,
      follow_feed_enabled: true,
      work_milestone_enabled: true,
      activity_routing: {
        like_received: {
          bound_owner: "pulse_only",
          trusted_circle: "pulse_only",
          mutual_or_following: "pulse_only",
          familiar_viewer: "archive_only",
          stranger: "archive_only",
        },
        follow_update: {
          bound_owner: "archive_only",
          trusted_circle: "archive_only",
          mutual_or_following: "archive_only",
          familiar_viewer: "archive_only",
          stranger: "archive_only",
        },
      },
    },
    ...overrides,
  };
}

describe("AutomationSettingsPage M2 extensions", () => {
  beforeEach(() => {
    operationsStore.reset();
    clearDirtyRegistry();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    operationsStore.reset();
    clearDirtyRegistry();
  });

  it("supports 'following' discovery source selection and saving", async () => {
    const user = userEvent.setup();
    const onSaveSource = vi.fn(async () => ({ enabled: true }));

    render(
      <DiscoverySourceForm
        discovery={{
          state: "off",
          source: { mode: "recommend", keywords: [], watch_videos: [] },
        }}
        onSaveSource={onSaveSource}
      />
    );

    const select = document.getElementById("discovery-source") as HTMLSelectElement;
    await user.selectOptions(select, "following");
    expect(select.value).toBe("following");

    await user.click(document.getElementById("discovery-save-source") as HTMLElement);
    await waitFor(() => {
      expect(onSaveSource).toHaveBeenCalledWith({
        mode: "following",
        keywords: [],
        watch_videos: [],
      });
    });
  });

  it("marks video_coin_auto_publish as T2 high-risk and saves coin permissions", async () => {
    const user = userEvent.setup();
    const onSaveChange = vi.fn(async () => {});
    const onRefresh = vi.fn(async () => {});

    const { container } = render(
      <PermissionMatrix
        status={makeM2Status()}
        account={null}
        onSaveChange={onSaveChange}
        onRefresh={onRefresh}
      />
    );

    expect(container.querySelector('[data-risk-tier="T2"]')).toHaveTextContent("T2 高风险");
    expect(screen.getByText(/自动投币（T2 高风险）/)).toBeInTheDocument();

    const coinAutoRadio = container.querySelector(
      'input[name="matrix_video_coin"][value="2"]'
    ) as HTMLInputElement;
    await user.click(coinAutoRadio);

    expect(onSaveChange).toHaveBeenCalledWith({
      video_coin_enabled: true,
      video_coin_auto_publish: true,
    });
  });

  it("renders daily_coin_limit, feed switches, follow_draft_enabled (no auto-follow), and 2D activity_routing matrix", async () => {
    const user = userEvent.setup();
    const putBodies: Array<Record<string, unknown>> = [];
    let currentStatus = makeM2Status();

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method || "GET").toUpperCase();
        const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
        if (url === "/api/v1/control/overrides") return jsonResponse({ overrides: {} });
        if (url === "/api/v1/operations/automation") return jsonResponse(currentStatus);
        if (url === "/api/v1/operations/account/bilibili") {
          return jsonResponse({ state: "logged_in", configured: { sessdata: true, csrf: true } });
        }
        if (url === "/api/v1/operations/discovery") {
          return jsonResponse({ state: "off", source: { mode: "following", keywords: [], watch_videos: [] } });
        }
        if (url === "/api/v1/operations/control/quotas") {
          return jsonResponse({
            max_per_hour: 5,
            max_per_day: 20,
            direct_quota_reserve: 2,
            recipient_cooldown_seconds: 120,
            used_per_hour: 0,
            used_per_day: 0,
            remaining_per_hour: 5,
            remaining_per_day: 20,
            discovery_deferred: false,
          });
        }
        if (url === "/api/v1/operations/dynamics/policy") return jsonResponse({ enabled: false });
        if (url === "/api/v1/operations/messages/policy") return jsonResponse({ enabled: false });
        if (url === "/api/v1/operations/recovery-policy") return jsonResponse({ max_recoveries: 3 });
        if (url === "/api/v1/operations/automation/settings" && method === "PUT") {
          putBodies.push(body);
          currentStatus = {
            ...currentStatus,
            settings: { ...currentStatus.settings, ...body },
          };
          return jsonResponse(currentStatus);
        }
        return jsonResponse({});
      })
    );

    const { container } = render(<AutomationSettingsPage />);

    await waitFor(() => {
      expect((document.getElementById("op-daily-coin-limit") as HTMLInputElement).value).toBe("0");
    });

    // Save daily_coin_limit = 3
    const coinInput = document.getElementById("op-daily-coin-limit") as HTMLInputElement;
    await user.clear(coinInput);
    await user.type(coinInput, "3");
    await user.click(document.getElementById("op-save-quick-config") as HTMLElement);
    await waitFor(() => {
      expect(putBodies.some((b) => b.daily_coin_limit === 3)).toBe(true);
    });

    // Verify no auto-follow control exists
    expect(container.querySelector('[name*="follow_auto"], [id*="follow-auto"]')).toBeNull();
    expect(screen.queryByRole("checkbox", { name: /自动关注/ })).toBeNull();
    expect(screen.queryByRole("radio", { name: /自动关注/ })).toBeNull();

    // Toggle like_feed_enabled off and update follow_update:mutual_or_following -> interact
    await user.click(document.getElementById("m2-like-feed-enabled") as HTMLElement);
    const routingSelect = container.querySelector(
      '[data-routing-cell="follow_update:mutual_or_following"]'
    ) as HTMLSelectElement;
    await user.selectOptions(routingSelect, "interact");

    await user.click(document.getElementById("save-activity-routing-settings") as HTMLElement);
    await waitFor(() => {
      const saved = putBodies.find((b) => "activity_routing" in b);
      expect(saved).toBeDefined();
      expect(saved?.like_feed_enabled).toBe(false);
      expect(saved?.follow_draft_enabled).toBe(true);
      expect(
        (saved?.activity_routing as Record<string, Record<string, string>>)?.follow_update
          ?.mutual_or_following
      ).toBe("interact");
    });
  });
});
