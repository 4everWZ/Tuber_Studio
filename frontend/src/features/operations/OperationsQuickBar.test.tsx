import { agendaFixture } from "@/shared/operations/agenda.fixture";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearDirtyRegistry } from "@/shared/lib/dirtyRegistry";
import { DISPLAY_TIMEZONE_STORAGE_KEY, setDisplayTimezone } from "@/shared/lib/displayTimezone";
import { AppSessionProvider, type AppSessionValue } from "@/shared/hooks/useAppSession";
import { parseHashRoute } from "@/shell/navigation";
import { AutomationDashboardPage } from "./AutomationDashboardPage";
import { AutomationRecordsPage } from "./AutomationRecordsPage";
import { formatIssueDiagnostic, issueLogStore } from "./IssueLogStore";
import { IssuesPage } from "./IssuesPage";
import { OperationsQuickBar } from "./OperationsQuickBar";
import { operationsStore } from "@/shared/operations/operationsStore";
import type { AutomationStatus } from "./types";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function makeStatus(overrides: Partial<AutomationStatus> = {}): AutomationStatus {
  return {
    state: "off",
    started_at: 100,
    status_sequence: 1,
    policy: { enabled: false, emergency: false },
    settings: {
      top_level_enabled: true,
      reply_enabled: false,
      daily_watch_limit: 0,
    },
    backlog: {
      total_heads: 2,
      ready_heads: 1,
      waiting_comments: 1,
      oldest_seconds: 95,
      oldest_ready_seconds: 8,
      sends: { queued: 1, deferred: 0, reactions: 0, rejected: 0 },
      review: { comments: 1, messages: 0, dynamics: 0 },
      uncertain: {},
    },
    ...overrides,
  };
}

describe("OperationsQuickBar & operationsStore", () => {
  beforeEach(() => {
    operationsStore.reset();
    issueLogStore.reset();
    clearDirtyRegistry();
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    localStorage.removeItem(DISPLAY_TIMEZONE_STORAGE_KEY);
    setDisplayTimezone("");
    operationsStore.reset();
    issueLogStore.reset();
    clearDirtyRegistry();
  });

  it("renders stopping state, active rounds vs waiting rounds, and detailed backlog summary", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse(agendaFixture())));
    const status = makeStatus({
      state: "stopping",
      policy: { enabled: true, emergency: false },
      waiting_round: { round_id: "rnd-w", remaining: 4 },
      active_schedule: {
        id: "sch-qb",
        kind: "duration",
        label: "定时刷 1 小时",
        status: "active",
        enabled: true,
        scope_discovery: true,
        scope_inbox: true,
        end_local_display: "2026-11-27 03:30",
        remaining_seconds: 1800,
        weekdays: [],
        weekday_labels: [],
        timezone: "Asia/Taipei",
        created_at: 10,
        updated_at: 10,
      },
    });

    const { container } = render(
      <OperationsQuickBar status={status} onToggleMaster={vi.fn()} />
    );

    expect(await screen.findByText(/绘画.*停止探索，继续收件/)).toBeInTheDocument();
    expect(container.querySelector("#op-home-state")?.textContent).toBe("正在停止自主运营");
    expect(container.querySelector("#op-toggle-auto")).toBeDisabled();
    expect(container.querySelector("#op-active-schedule")?.textContent).toContain(
      "定时计划「定时刷 1 小时」运行中"
    );
    expect(container.querySelector("#op-active-rounds")?.textContent).toBe(
      "视频轮次已保存 · 待续跑 · 剩余 4 项"
    );
    expect(container.querySelector("#op-backlog-heading")?.textContent).toContain(
      "待回访 2 楼 · 可执行 1 楼 · 最老等待 1 分 35 秒"
    );
    expect(container.querySelector("#op-backlog-detail")?.textContent).toContain("可执行中最久等待 8 秒");
    expect(container.querySelector("#op-backlog-detail")?.textContent).toContain(
      "已授权待发 1（等待 0）"
    );
  });

  it("reflects changes to expiry on the same active plan and reads the upcoming plan separately", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse({ detail: "未连接" }, 503)));
    const active = {
      id: "plan", kind: "daily_window" as const, label: "日间探索", status: "active", enabled: true,
      scope_discovery: true, scope_inbox: false, stop_on_end: true,
      weekdays: [], weekday_labels: [], timezone: "Asia/Taipei", created_at: 10, updated_at: 10,
    };
    const status = makeStatus({ state: "running", active_schedule: active, schedules: [active] });
    operationsStore.applyAutomationStatus(status);
    const { rerender } = render(<OperationsQuickBar status={status} onToggleMaster={vi.fn()} />);
    expect(document.getElementById("op-active-schedule")).toHaveTextContent("自动停止");
    await act(async () => operationsStore.applyLiveStatus({ state: "running", active_schedule: { ...active, stop_on_end: false } }));
    const next = operationsStore.getSnapshot().status;
    expect(next?.schedules?.[0].stop_on_end).toBe(false);
    rerender(<OperationsQuickBar status={next} onToggleMaster={vi.fn()} />);
    expect(document.getElementById("op-active-schedule")).toHaveTextContent("继续按基础设置运营");
    await act(async () => operationsStore.applyLiveStatus({
      state: "running", active_schedule: { ...active, stop_on_end: false, end_behavior: "inbox_only" },
    }));
    const onlyInbox = operationsStore.getSnapshot().status;
    expect(onlyInbox?.schedules?.[0].end_behavior).toBe("inbox_only");
    rerender(<OperationsQuickBar status={onlyInbox} onToggleMaster={vi.fn()} />);
    expect(document.getElementById("op-active-schedule")).toHaveTextContent("停止探索，继续收件");
    expect(await screen.findByText(/日程读取失败/)).toBeInTheDocument();
    await act(async () => operationsStore.applyLiveStatus({
      state: "running", active_schedule: { ...active, stop_on_end: false, end_behavior: "inbox_only", label: "调整后的日间探索", updated_at: 15 },
    }));
    expect(operationsStore.getSnapshot().status?.schedules?.[0].label).toBe("调整后的日间探索");
    const upcoming = makeStatus({ schedules: [{ ...active, status: "scheduled", stop_on_end: false }] });
    rerender(<OperationsQuickBar status={upcoming} onToggleMaster={vi.fn()} />);
    expect(document.getElementById("op-active-schedule")).toHaveTextContent(/下一次定时计划.*继续按基础设置运营/);
  });

  it("starts with saved permissions without mutating them and blocks duplicate clicks while pending", async () => {
    const postCalls: Array<{ url: string; body: unknown }> = [];
    const gate = deferred<Response>();

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method || "GET").toUpperCase();
        const body = init?.body ? JSON.parse(String(init.body)) : undefined;
        if (method === "POST") {
          postCalls.push({ url, body });
          return gate.promise;
        }
        return jsonResponse(makeStatus());
      })
    );

    await operationsStore.refreshStatus();
    expect(operationsStore.getSnapshot().status?.settings?.reply_enabled).toBe(false);

    const first = operationsStore.toggleMasterAutomation(true);
    const second = operationsStore.toggleMasterAutomation(true);
    expect(postCalls).toHaveLength(1);
    expect(postCalls[0].url).toBe("/api/v1/operations/automation/enable");
    expect(postCalls[0].body).toEqual({ enabled: true });

    gate.resolve(
      jsonResponse(
        makeStatus({
          state: "running",
          started_at: 200,
          status_sequence: 2,
          policy: { enabled: true, emergency: false },
        })
      )
    );
    await Promise.all([first, second]);

    expect(operationsStore.getSnapshot().status?.policy?.enabled).toBe(true);
    expect(operationsStore.getSnapshot().status?.settings?.reply_enabled).toBe(false);
  });

  it("ignores delayed stop/poll status snapshots older than current (started_at, status_sequence)", async () => {
    const staleGate = deferred<Response>();
    let callIdx = 0;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method || "GET").toUpperCase();
        if (url === "/api/v1/operations/automation" && method === "GET") {
          callIdx += 1;
          if (callIdx === 1) {
            return staleGate.promise;
          }
          return jsonResponse(
            makeStatus({
              state: "running",
              started_at: 300,
              status_sequence: 5,
              policy: { enabled: true, emergency: false },
            })
          );
        }
        return jsonResponse({});
      })
    );

    // Start slow poll first, then force a newer poll that returns running (300, 5)
    const slowPoll = operationsStore.refreshStatus();
    const freshPoll = operationsStore.refreshStatus({ background: false });
    await freshPoll;
    expect(operationsStore.getSnapshot().status?.state).toBe("running");

    // Stale poll resolves later with older (100, 1) stopping/off snapshot
    staleGate.resolve(
      jsonResponse(
        makeStatus({
          state: "off",
          started_at: 100,
          status_sequence: 1,
          policy: { enabled: false, emergency: false },
        })
      )
    );
    await slowPoll;

    // Monotonic guard must preserve newer running snapshot
    expect(operationsStore.getSnapshot().status?.state).toBe("running");
    expect(operationsStore.getSnapshot().status?.status_sequence).toBe(5);
  });
});

describe("AutomationRecordsPage", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("refreshes records without calling /api/v1/operations/automation and supports lazy evidence & intents", async () => {
    const user = userEvent.setup();
    const seenUrls: string[] = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method || "GET").toUpperCase();
        seenUrls.push(`${method} ${url}`);

        if (url.startsWith("/api/v1/operations/rounds")) {
          return jsonResponse([
            { id: "round-1", status: "completed", public_drafts: 2, public_published: 1 },
          ]);
        }
        if (url.startsWith("/api/v1/operations/tasks")) {
          return jsonResponse([
            {
              id: "task-1",
              round_id: "round-1",
              bvid: "BV1rec1",
              title: "记录测试视频",
              status: "completed",
            },
          ]);
        }
        if (url.startsWith("/api/v1/operations/intents")) {
          return jsonResponse([
            {
              id: "intent-1",
              kind: "video_like",
              status: "pending_review",
              target: { bvid: "BV1rec1", text: "想点赞这个视频" },
            },
          ]);
        }
        if (url.startsWith("/api/v1/operations/inbox")) {
          return jsonResponse({ items: [] });
        }
        if (url.startsWith("/api/v1/operations/discovery/records")) {
          return jsonResponse({
            sent: [{ id: "sent-1", bvid: "BV1rec1", text: "已发出的主评", updated_at: 1700000000 }],
            issues: [],
            issue_history: [],
          });
        }
        if (url.startsWith("/api/v1/operations/activity")) {
          return jsonResponse({
            day: "2026-11-22",
            page: 1,
            pages: 1,
            total: 0,
            counts: { total: 0, sent: 0, pending: 0 },
            items: [],
          });
        }
        if (url === "/api/v1/operations/comments/workbench/browsing/sent-1") {
          return jsonResponse({
            channel: "browsing",
            id: "sent-1",
            status: "published",
            evidence_segments: [{ start: 12, observation: "视频第 12 秒提到主题" }],
          });
        }
        if (url === "/api/v1/operations/intents/intent-1/review" && method === "POST") {
          return jsonResponse({ id: "intent-1", status: "approved" });
        }
        return jsonResponse({});
      })
    );

    render(<AutomationRecordsPage route={parseHashRoute("#automation-records")} />);

    // Open diagnostics details, switch to tasks tab -> verifies tasks loaded without calling /automation
    await user.click(screen.getByText("任务与诊断"));
    await user.click(screen.getByRole("tab", { name: "浏览任务" }));
    expect(await screen.findByText(/记录测试视频/)).toBeInTheDocument();
    expect(seenUrls.some((u) => u.includes("/api/v1/operations/automation"))).toBe(false);

    // Open published section and expand BV1rec1 <details> for lazy evidence load
    await user.click(screen.getByText("近期公开发布"));
    const evidenceSummary = await screen.findByText(/跟帖 · BV1rec1/);
    await user.click(evidenceSummary);
    await waitFor(() => {
      expect(seenUrls).toContain("GET /api/v1/operations/comments/workbench/browsing/sent-1");
      expect(screen.getByText(/视频第 12 秒提到主题/)).toBeInTheDocument();
    });

    // Switch to intents tab and approve
    await user.click(screen.getByRole("tab", { name: /点赞与收藏/ }));
    await user.click(await screen.findByRole("button", { name: "审核通过" }));
    await waitFor(() => {
      expect(seenUrls).toContain("POST /api/v1/operations/intents/intent-1/review");
    });
  });

  it("renders discovery/history watched videos and falls back to latest round with activity when rounds[0] is empty", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.startsWith("/api/v1/operations/rounds")) {
          return jsonResponse([
            { id: "round-empty-inbox", kind: "inbox", status: "completed", public_drafts: 0 },
            { id: "round-active-disc", kind: "discovery", status: "completed", public_drafts: 1 },
          ]);
        }
        if (url.startsWith("/api/v1/operations/tasks")) return jsonResponse([]);
        if (url.startsWith("/api/v1/operations/intents")) return jsonResponse([]);
        if (url.startsWith("/api/v1/operations/inbox")) return jsonResponse({ items: [] });
        if (url.startsWith("/api/v1/operations/discovery/records")) {
          return jsonResponse({ sent: [], issues: [], issue_history: [] });
        }
        if (url.startsWith("/api/v1/operations/discovery/history")) {
          return jsonResponse({
            day: "2026-12-14",
            page: 1,
            pages: 1,
            total: 1,
            items: [
              {
                bvid: "BV1watch9999",
                title: "海洋科普纪录片",
                status: "viewed_without_comment",
                watched: true,
                reply_count: 0,
                main_decision: {
                  video_preference: "like",
                  explanation: "看完画面很震撼，暂时先收藏",
                },
                round_id: "round-active-disc",
                updated_at: 1700000100,
              },
            ],
          });
        }
        if (url.includes("round_id=round-empty-inbox")) {
          return jsonResponse({ day: "2026-12-14", page: 1, pages: 1, total: 0, items: [] });
        }
        if (url.includes("round_id=round-active-disc")) {
          return jsonResponse({
            day: "2026-12-14",
            page: 1,
            pages: 1,
            total: 1,
            items: [
              {
                id: "act-1",
                kind: "video",
                title: "海洋科普纪录片",
                bvid: "BV1watch9999",
                status: "viewed_without_comment",
                text: "本轮完成观影",
              },
            ],
          });
        }
        return jsonResponse({});
      })
    );

    const { container } = render(
      <AutomationRecordsPage route={parseHashRoute("#automation-records")} />
    );

    expect(await screen.findByText(/本轮完成观影/)).toBeInTheDocument();
    expect(container.querySelector("#automation-watched-videos")?.textContent).toContain("BV1watch9999");
    expect(container.querySelector("#automation-watched-videos")?.textContent).toContain("海洋科普纪录片");
    expect(container.querySelector("#automation-watched-videos")?.textContent).toContain(
      "看完画面很震撼，暂时先收藏"
    );
  });
});

describe("IssuesPage", () => {
  beforeEach(() => {
    issueLogStore.reset();
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    issueLogStore.reset();
  });

  it("acknowledges unread issues and clears issue history", async () => {
    const user = userEvent.setup();
    const calls: string[] = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method || "GET").toUpperCase();
        calls.push(`${method} ${url}`);
        if (url.startsWith("/api/v1/operations/discovery/records")) {
          if (calls.some((c) => c.includes("/issues/clear"))) {
            return jsonResponse({ issues: [], issue_history: [] });
          }
          if (calls.some((c) => c.includes("/issues/acknowledge"))) {
            return jsonResponse({
              issues: [{ id: "iss-1", error: "接口超时", unread_occurrences: 0, updated_at: 1700000000 }],
              issue_history: [],
            });
          }
          return jsonResponse({
            issues: [{ id: "iss-1", error: "接口超时", unread_occurrences: 2, updated_at: 1700000000 }],
            issue_history: [],
          });
        }
        return jsonResponse({});
      })
    );

    render(<IssuesPage />);
    expect(await screen.findByText(/接口超时/)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "标为已读" }));
    await waitFor(() => {
      expect(calls).toContain("POST /api/v1/operations/issues/acknowledge");
    });

    await user.click(document.getElementById("clear-workspace-issues") as HTMLElement);
    await waitFor(() => {
      expect(calls).toContain("POST /api/v1/operations/issues/clear");
      expect(screen.getByText("暂无匹配的告警或错误。")).toBeInTheDocument();
    });
  });

  it("ignores aborted fetches and abort messages so cancelled requests never enter #issues", async () => {
    const controller = new AbortController();
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        controller.abort();
        throw new DOMException("signal is aborted without reason", "AbortError");
      })
    );

    const res = await issueLogStore.refresh({ signal: controller.signal });
    expect(res).toBeNull();
    issueLogStore.recordLocal("signal is aborted without reason", "#comments");
    issueLogStore.recordLocal("The user aborted a request.", "#messages");

    expect(issueLogStore.getSnapshot().entries).toHaveLength(0);
    expect(issueLogStore.getSnapshot().error).toBeNull();
  });

  it("shows 正在读取账号状态… on AutomationDashboardPage while /account/bilibili is pending", async () => {
    operationsStore.reset();
    let resolveAccount!: (res: Response) => void;
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/automation/agenda")) return Promise.resolve(jsonResponse(agendaFixture()));
        if (url.endsWith("/api/v1/operations/account/bilibili")) {
          return new Promise<Response>((resolve) => {
            resolveAccount = resolve;
          });
        }
        return Promise.resolve(jsonResponse({ items: [] }));
      })
    );

    const session: AppSessionValue = {
      authenticated: true,
      localAccess: true,
      wsConnected: true,
      status: { character: { id: "aqua", name: "Aqua", version: 1 } },
      settings: { local_access: true },
      refreshStatus: vi.fn(async () => null),
      refreshSettings: vi.fn(async () => null),
      navigate: vi.fn(),
      logout: vi.fn(async () => {}),
      onUnauthorized: vi.fn(),
    };

    render(
      <AppSessionProvider value={session}>
        <AutomationDashboardPage route={parseHashRoute("#automation")} />
      </AppSessionProvider>
    );

    expect(screen.getByText("正在读取账号状态…")).toBeInTheDocument();
    expect(screen.queryByText("未配置")).toBeNull();

    resolveAccount(jsonResponse({ state: "logged_in", profile: { name: "大肥鱼本鱼" } }));
    expect(await screen.findByText("已登录")).toBeInTheDocument();
  });

  it("sanitizes raw Pydantic/finish_reason traces and allows individual ack on client-side transient issues", async () => {
    const user = userEvent.setup();
    setDisplayTimezone("UTC");

    const pydanticTrace =
      "1 validation error for ResponseDecision\nreason\n  String should have at most 40 characters [type=string_too_long]\n    For further information visit https://errors.pydantic.dev/2.10/v/string_too_long";
    const lengthTrace = "API回复未完整结束（finish_reason=length），本次输出额度为 2048 tokens。";

    expect(formatIssueDiagnostic(pydanticTrace).summary).toContain("模型输出结构校验未通过");
    expect(formatIssueDiagnostic(pydanticTrace).summary).not.toContain("errors.pydantic.dev");
    expect(formatIssueDiagnostic(lengthTrace).summary).toContain("单次输出上限");

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.startsWith("/api/v1/operations/discovery/records")) {
          return jsonResponse({
            issues: [
              { id: "iss-pyd", bvid: "BV1pyd", error: pydanticTrace, unread_occurrences: 1, updated_at: 1700000000 },
              { id: "iss-len", bvid: "BV1len", error: lengthTrace, unread_occurrences: 1, updated_at: 1700000000 },
            ],
            issue_history: [],
          });
        }
        return jsonResponse({});
      })
    );

    issueLogStore.recordLocal("保存设置失败：网络超时", "#settings");
    expect(issueLogStore.unreadCount()).toBe(1);

    const { unmount } = render(<IssuesPage />);
    expect(await screen.findByText(/模型输出结构校验未通过/)).toBeInTheDocument();
    expect(screen.getByText(/达到单次输出上限/)).toBeInTheDocument();
    const localTextEl = screen.getByText("保存设置失败：网络超时");
    expect(localTextEl).toBeInTheDocument();
    expect(screen.getAllByText(/2023-11-14 22:13:20/).length).toBeGreaterThanOrEqual(2);
    expect(screen.getAllByText("技术详情")).toHaveLength(2);

    // Individual ack button exists on the client-side transient issue (3 unread items -> 3 buttons)
    const ackButtons = screen.getAllByRole("button", { name: "标为已读" });
    expect(ackButtons).toHaveLength(3);
    expect(issueLogStore.unreadCount()).toBe(3);

    // Click the transient local issue's ack button
    const localArticle = localTextEl.closest("article")!;
    await user.click(within(localArticle).getByRole("button", { name: "标为已读" }));
    expect(issueLogStore.unreadCount()).toBe(2);
    expect(within(localArticle).getByText(/已读 · /)).toBeInTheDocument();

    // Persistence check across unmount/remount
    unmount();
    render(<IssuesPage />);
    expect(await screen.findByText("保存设置失败：网络超时")).toBeInTheDocument();
    expect(issueLogStore.unreadCount()).toBe(2);
    expect(screen.getAllByRole("button", { name: "标为已读" })).toHaveLength(2);
  });
});
