import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearDirtyRegistry } from "@/shared/lib/dirtyRegistry";
import { DISPLAY_TIMEZONE_STORAGE_KEY, setDisplayTimezone } from "@/shared/lib/displayTimezone";
import { operationsStore } from "@/shared/operations/operationsStore";
import { parseHashRoute } from "@/shell/navigation";
import { AutomationDashboardPage } from "./AutomationDashboardPage";
import { MessagesCenterPanel } from "./MessagesCenterPanel";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("MessagesCenterPanel & AutomationDashboardPage tab", () => {
  beforeEach(() => {
    operationsStore.reset();
    clearDirtyRegistry();
    setDisplayTimezone("UTC");
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.removeItem(DISPLAY_TIMEZONE_STORAGE_KEY);
    setDisplayTimezone("");
    operationsStore.reset();
    clearDirtyRegistry();
  });

  it("renders compact account status card, stale 412 fallback badge, and manual refresh=true", async () => {
    const user = userEvent.setup();
    const statsUrls: string[] = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.startsWith("/api/v1/account/stats")) {
          statsUrls.push(url);
          const isForce = url.includes("refresh=true");
          return jsonResponse({
            account_id: "10086",
            follower: isForce ? 1250 : 1208,
            following: 36,
            total_likes: 9800,
            archive_views: 154320,
            unread: { reply: 2, at: 1, like: 5, sys_msg: 0, up: 3 },
            deltas: { follower_24h: isForce ? 42 : 18 },
            captured_at: 1700000000,
            stale: !isForce,
            stale_reason: !isForce ? "B站空间统计返回 412，暂用上次缓存" : null,
            partial: !isForce,
            partial_reasons: !isForce ? ["upstat 暂不可用"] : [],
          });
        }
        if (url.startsWith("/api/v1/operations/follow-drafts")) {
          return jsonResponse({ items: [] });
        }
        if (url.startsWith("/api/v1/operations/messages-center")) {
          return jsonResponse({
            items: [],
            total: 0,
            page: 1,
            page_size: 20,
            dm_count: 3,
            private_href: "#messages",
          });
        }
        return jsonResponse({});
      })
    );

    const { container } = render(<MessagesCenterPanel />);

    await waitFor(() => {
      expect(container.querySelector('[data-stat="follower"]')).toHaveTextContent("1,208");
    });
    expect(container.querySelector('[data-stat="follower-24h"]')).toHaveTextContent("24h +18");
    expect(container.querySelector('[data-stat="following"]')).toHaveTextContent("36");
    expect(container.querySelector('[data-stat="likes"]')).toHaveTextContent("9,800");
    expect(container.querySelector('[data-stat="views"]')).toHaveTextContent("154,320");
    expect(container.querySelector('[data-stat="unread"]')).toHaveTextContent("回复 2 · @我 1 · 点赞 5 · 动态 3");
    expect(container.querySelector("[data-account-captured-at]")?.textContent).toContain("2023-11-14 22:13");
    expect(screen.getByText("缓存回退 · 数据可能陈旧")).toBeInTheDocument();
    expect(container.querySelector("[data-account-stale-reason]")?.textContent).toContain("412");

    await user.click(screen.getByRole("button", { name: "刷新账号状态" }));

    await waitFor(() => {
      expect(statsUrls.some((u) => u.includes("refresh=true"))).toBe(true);
      expect(container.querySelector('[data-stat="follower"]')).toHaveTextContent("1,250");
      expect(container.querySelector('[data-stat="follower-24h"]')).toHaveTextContent("24h +42");
    });
    expect(screen.queryByText("缓存回退 · 数据可能陈旧")).toBeNull();
  });

  it("filters messages-center by category chips and identity tier, renders tier badges and dm_count link without DM text", async () => {
    const user = userEvent.setup();
    const centerQueries: Array<{ kind: string | null; tier: string | null; page: string | null }> = [];

    const allItems = [
      {
        id: "evt-mention-owner",
        kind: "mention",
        actor_tier: "bound_owner",
        actor_name: "号主大人",
        source_text: "@Aqua 来看看这个新视频",
        uri: "https://www.bilibili.com/video/BV1test12345",
        timestamp: 1700000100,
      },
      {
        id: "evt-like-trusted",
        kind: "like_received",
        actor_tier: "trusted_circle",
        users: [{ uid: "2001", name: "挚友小海" }, { uid: "2002", name: "团子" }],
        counts: 4,
        title: "海洋合唱纪念",
        route: "pulse_only",
        target_ref: "BV1like998877",
        occurred_at: 1700000050,
      },
      {
        id: "evt-follower-mutual",
        kind: "new_follower",
        actor_tier: "mutual_or_following",
        actor_name: "互关老师",
        timestamp: 1700000020,
      },
      {
        id: "evt-reply-familiar",
        kind: "reply",
        actor_tier: "familiar_viewer",
        actor_name: "老观众",
        source_text: "上次直播超可爱",
        timestamp: 1700000010,
      },
      {
        id: "evt-milestone-stranger",
        kind: "work_milestone",
        actor_tier: "stranger",
        title: "投稿播放突破 10,000",
        urgent: true,
        timestamp: 1700000005,
      },
    ];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/v1/account/stats") {
          return jsonResponse({ follower: 100, following: 10, likes: 500, views: 3000, unread: {} });
        }
        if (url.pathname === "/api/v1/operations/follow-drafts") {
          return jsonResponse({ items: [] });
        }
        if (url.pathname === "/api/v1/operations/messages-center") {
          const kind = url.searchParams.get("kind");
          const tier = url.searchParams.get("tier");
          const page = url.searchParams.get("page");
          centerQueries.push({ kind, tier, page });
          const filtered = allItems.filter(
            (it) => (!kind || kind === "all" || it.kind === kind) && (!tier || it.actor_tier === tier)
          );
          return jsonResponse({
            items: filtered,
            total: filtered.length,
            page: Number(page || 1),
            page_size: 20,
            dm_count: 7,
            private_href: "#messages",
          });
        }
        return jsonResponse({});
      })
    );

    const { container } = render(<MessagesCenterPanel />);

    await waitFor(() => {
      expect(screen.getByText("号主大人")).toBeInTheDocument();
    });

    // All 8 category chips exist
    for (const label of ["全部", "@我", "回复", "收到的赞", "系统通知", "新粉丝", "关注动态", "作品里程碑"]) {
      expect(screen.getByRole("button", { name: label })).toBeInTheDocument();
    }

    // All 5 tier badges displayed
    for (const tierLabel of ["主人", "亲友", "互关·关注", "熟人", "路人"]) {
      expect(screen.getAllByText(tierLabel).length).toBeGreaterThanOrEqual(1);
    }

    // DM pill links to #messages without exposing private DM text
    const dmPill = document.getElementById("messages-center-dm-pill") as HTMLAnchorElement;
    expect(dmPill).toHaveTextContent("私信 7 条");
    expect(dmPill.getAttribute("href")).toBe("#messages");

    // Like aggregation summary
    expect(screen.getByText("挚友小海、团子 等 4 人")).toBeInTheDocument();

    // Filter by category chip: 收到的赞
    await user.click(container.querySelector('[data-msg-kind="like_received"]') as HTMLElement);
    await waitFor(() => {
      expect(centerQueries.some((q) => q.kind === "like_received" && q.page === "1")).toBe(true);
      expect(screen.queryByText("号主大人")).toBeNull();
      expect(screen.getByText("海洋合唱纪念")).toBeInTheDocument();
    });

    // Filter by identity tier: bound_owner + reset category to all
    await user.click(container.querySelector('[data-msg-kind="all"]') as HTMLElement);
    await user.selectOptions(screen.getByLabelText("按社交身份筛选"), "bound_owner");
    await waitFor(() => {
      expect(centerQueries.some((q) => q.kind === "all" && q.tier === "bound_owner")).toBe(true);
      expect(screen.getByText("号主大人")).toBeInTheDocument();
      expect(screen.queryByText("海洋合唱纪念")).toBeNull();
    });
  });

  it("renders pending follow drafts card and approves/rejects drafts", async () => {
    const user = userEvent.setup();
    const postCalls: string[] = [];
    let drafts: Array<{
      id: number | string;
      target_uid: string;
      target_name: string;
      reason: string;
      source_ref?: string;
      source_href?: string;
      status: string;
    }> = [
      {
        id: 101,
        target_uid: "998877",
        target_name: "珊瑚创作组",
        reason: "在评论区有深度海洋动画交流，值得回关",
        source_ref: "BV1follow9988",
        status: "pending_review",
      },
      {
        id: 102,
        target_uid: "554433",
        target_name: "普通路人号",
        reason: "高频互动候选",
        source_href: "https://space.bilibili.com/554433",
        status: "pending_review",
      },
    ];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method || "GET").toUpperCase();
        if (url.startsWith("/api/v1/account/stats")) {
          return jsonResponse({ follower: 100, following: 10, likes: 10, views: 100, unread: {} });
        }
        if (url === "/api/v1/operations/follow-drafts" && method === "GET") {
          return jsonResponse({ items: drafts });
        }
        if (url === "/api/v1/operations/follow-drafts/101/approve" && method === "POST") {
          postCalls.push(url);
          drafts = drafts.filter((d) => d.id !== 101);
          return jsonResponse({ draft: { id: 101, status: "approved" } });
        }
        if (url === "/api/v1/operations/follow-drafts/102/reject" && method === "POST") {
          postCalls.push(url);
          drafts = drafts.filter((d) => d.id !== 102);
          return jsonResponse({ draft: { id: 102, status: "rejected" } });
        }
        if (url.startsWith("/api/v1/operations/messages-center")) {
          return jsonResponse({ items: [], total: 0, page: 1, page_size: 20, dm_count: 0 });
        }
        return jsonResponse({});
      })
    );

    render(<MessagesCenterPanel />);

    expect(await screen.findByText("珊瑚创作组")).toBeInTheDocument();
    expect(screen.getByText("UID 998877")).toBeInTheDocument();
    expect(screen.getByText("在评论区有深度海洋动画交流，值得回关")).toBeInTheDocument();

    const approveButtons = screen.getAllByRole("button", { name: "通过关注" });
    await user.click(approveButtons[0]);
    await waitFor(() => {
      expect(postCalls).toContain("/api/v1/operations/follow-drafts/101/approve");
      expect(screen.queryByText("珊瑚创作组")).toBeNull();
    });

    await user.click(screen.getByRole("button", { name: "拒绝" }));
    await waitFor(() => {
      expect(postCalls).toContain("/api/v1/operations/follow-drafts/102/reject");
      expect(screen.getByText("暂无待审核的关注草稿。")).toBeInTheDocument();
    });
  });

  it("opens in-page 消息中心 tab inside 渠道活动 via tab click and #automation/messages-center route", async () => {
    const user = userEvent.setup();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === "/api/v1/operations/automation") {
          return jsonResponse({ state: "off", policy: { enabled: false, emergency: false } });
        }
        if (url === "/api/v1/operations/account/bilibili") {
          return jsonResponse({ state: "logged_in", profile: { name: "测试号" } });
        }
        if (url === "/api/v1/account/stats?refresh=false") {
          return jsonResponse({ follower: 321, following: 12, likes: 456, views: 7890, unread: {} });
        }
        if (url === "/api/v1/operations/follow-drafts") {
          return jsonResponse({ items: [] });
        }
        if (url.startsWith("/api/v1/operations/messages-center")) {
          return jsonResponse({ items: [], total: 0, page: 1, page_size: 20, dm_count: 2 });
        }
        if (url.startsWith("/api/v1/operations/activity")) {
          return jsonResponse({ day: "2026-12-13", page: 1, pages: 1, total: 0, items: [] });
        }
        return jsonResponse({ items: [] });
      })
    );

    const { rerender } = render(<AutomationDashboardPage route={parseHashRoute("#automation")} />);

    const msgTab = screen.getByRole("tab", { name: "消息中心" });
    expect(msgTab).toHaveAttribute("aria-selected", "false");
    await user.click(msgTab);
    expect(msgTab).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByText("321")).toBeInTheDocument();

    // Deep-link route #automation/messages-center opens 消息中心 directly
    rerender(<AutomationDashboardPage route={parseHashRoute("#automation/messages-center")} />);
    expect(screen.getByRole("tab", { name: "消息中心" })).toHaveAttribute("aria-selected", "true");
    expect(document.getElementById("messages-center-view")).not.toBeNull();
  });
});
