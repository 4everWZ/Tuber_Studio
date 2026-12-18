import { agendaFixture } from "@/shared/operations/agenda.fixture";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AppSessionProvider, type AppSessionValue } from "@/shared/hooks/useAppSession";
import { OperationControlCard } from "./OperationControlCard";
import type { AutomationControlStatus } from "./types";

function makeSession(): AppSessionValue {
  return {
    authenticated: true,
    localAccess: true,
    wsConnected: true,
    status: { character: { id: "whale", version: 1, name: "Aqua" } },
    settings: {},
    refreshStatus: async () => null,
    refreshSettings: async () => null,
    navigate: vi.fn(),
    logout: async () => {},
    onUnauthorized: vi.fn(),
  };
}

function makeStatus(overrides: Partial<AutomationControlStatus> = {}): AutomationControlStatus {
  return {
    account_id: "100",
    character: { id: "whale", version: 1 },
    state: "off",
    policy: { enabled: false, emergency: false },
    settings: {
      discovery_enabled: true,
      top_level_enabled: true,
      top_level_auto_publish: false,
      reply_enabled: true,
      reply_auto_publish: true,
      comment_like_enabled: false,
      comment_like_auto_publish: false,
      video_like_enabled: false,
      video_like_auto_publish: false,
      video_fav_enabled: false,
      video_fav_auto_publish: false,
    },
    base: {
      messages: { enabled: true, auto_send: true, auto_poll: true, allow_comment_handoff: true },
      dynamics: { enabled: false, auto_publish: false },
    },
    active_overrides: {
      active: true,
      scope: "session",
      count: 1,
      flat_overrides: { "quotas.max_per_hour": 3 },
    },
    ...overrides,
  };
}

describe("OperationControlCard (P1 T2 boundary)", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("updates the end behavior from shared status after an edit elsewhere", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => Response.json(agendaFixture())));
    const props = {
      requestId: "schedule-flag", initialStatus: makeStatus({ active_schedule: { label: "日间探索" } }),
      controlsPending: false, onControlsPendingChange: vi.fn(), onReflectAutomation: vi.fn(),
    };
    const session = makeSession();
    const view = (sharedStatus: AutomationControlStatus | null) => (
      <AppSessionProvider value={session}>
        <OperationControlCard {...props} sharedStatus={sharedStatus} />
      </AppSessionProvider>
    );
    const { rerender } = render(view(null));
    expect(screen.getByText(/日间探索.*自动停止/)).toBeInTheDocument();
    rerender(view(makeStatus({ active_schedule: { label: "日间探索", stop_on_end: false } })));
    expect(screen.getByText(/日间探索.*继续按基础设置运营/)).toBeInTheDocument();
    expect(screen.queryByText(/自动停止/)).not.toBeInTheDocument();
    rerender(view(makeStatus({ active_schedule: { label: "日间探索", stop_on_end: false, end_behavior: "inbox_only" } })));
    expect(screen.getByText(/日间探索.*停止探索，继续收件/)).toBeInTheDocument();
    expect(await screen.findByText(/绘画.*停止探索，继续收件/)).toBeInTheDocument();
  });

  it("removes all auto_publish/auto_send toggle options, renders read-only status badges with #automation link, and only saves safe enabled flags", async () => {
    const savedBodies: Array<Record<string, unknown>> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith("/automation/agenda")) return Response.json(agendaFixture());
        if (url === "/api/v1/operations/automation") {
          return new Response(JSON.stringify(makeStatus()), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url.includes("/confirm/save") && init?.method === "POST") {
          savedBodies.push(JSON.parse(String(init.body)) as Record<string, unknown>);
          return new Response(
            JSON.stringify({
              card: { type: "operation_control", data: makeStatus() },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        throw new Error(`Unexpected fetch: ${url}`);
      })
    );

    render(
      <AppSessionProvider value={makeSession()}>
        <OperationControlCard
          requestId="req-op-card-1"
          initialStatus={makeStatus()}
          sharedStatus={null}
          controlsPending={false}
          onControlsPendingChange={vi.fn()}
          onReflectAutomation={vi.fn()}
        />
      </AppSessionProvider>
    );

    expect(screen.getByText("会话覆盖生效中 (1 项)")).toBeInTheDocument();

    // No select option may allow "自动执行" (value="2") or toggling auto_publish / auto_send
    expect(screen.queryByRole("option", { name: /自动执行|自动发布|自动发送/ })).toBeNull();
    const selects = screen.getAllByRole("combobox") as HTMLSelectElement[];
    for (const sel of selects) {
      const optionValues = Array.from(sel.options).map((o) => o.value);
      expect(optionValues).not.toContain("2");
    }

    // Read-only badges reflect current T2 state + #automation link is present
    expect(screen.getAllByText("自动发布（设置页管理）").length).toBeGreaterThanOrEqual(2);
    expect(screen.getAllByText("仅审核").length).toBeGreaterThanOrEqual(1);
    const link = screen.getByRole("link", { name: "前往自动化设置页修改自动发布权限" });
    expect(link).toHaveAttribute("href", "#automation");

    // Toggling a safe channel sends ONLY enabled, never *_auto_publish / auto_send
    const topLevelSelect = screen.getByLabelText("视频主评") as HTMLSelectElement;
    fireEvent.change(topLevelSelect, { target: { value: "0" } });
    fireEvent.click(screen.getByRole("button", { name: "保存权限" }));

    await waitFor(() => {
      expect(savedBodies).toHaveLength(1);
    });
    expect(savedBodies[0]).toEqual({ browsing: { top_level_enabled: false } });
    const serialized = JSON.stringify(savedBodies[0]);
    expect(serialized).not.toContain("auto_publish");
    expect(serialized).not.toContain("auto_send");
  });
});
