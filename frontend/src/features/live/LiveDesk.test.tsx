import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { characterDisplayStore } from "@/shared/hooks/useCharacterDisplay";
import { clearDirtyRegistry } from "@/shared/lib/dirtyRegistry";
import { LiveDesk } from "./LiveDesk";
import { LiveFeature } from "./LiveFeature";
import { LiveMusicPage } from "./LiveMusicPage";
import { LiveSettingsPage } from "./LiveSettingsPage";
import { LiveStandaloneApp } from "./LiveStandaloneApp";
import { OvertimeHud } from "./OvertimeHud";
import { liveActionDisabled, moveSongInQueue } from "./liveControls";
import type { LiveQueueItem, LiveStudioData } from "./types";

function makeStudioView(overrides: Partial<LiveStudioData> = {}): LiveStudioData {
  return {
    session_id: "sess-1",
    state: "stopped",
    muted: false,
    live_enabled: true,
    overlay_connected: false,
    character: { id: "whale", version: 1, name: "Aqua" },
    performance: { pets_enabled: true, avatar_enabled: false },
    assets: [{ id: "idle", url: "/assets/whale/idle.png" }],
    live2d: null,
    scene: {
      width: 1920,
      height: 1080,
      title: "直播标题",
      background: "ocean",
      items: [],
    },
    queue: [
      {
        id: "q-song-1",
        type: "song",
        requester: "观众A",
        media: { mode: "direct", song: { id: "s1", title: "第一首歌", artist: "歌手A" } },
      },
      {
        id: "q-chat-1",
        type: "chat",
        requester: "观众B",
        text: "你好",
      },
      {
        id: "q-song-2",
        type: "song",
        requester: "观众C",
        media: { mode: "direct", song: { id: "s2", title: "第二首歌", artist: "歌手B" } },
      },
    ],
    events: [],
    chat: [{ id: 1, type: "chat", requester: "观众B", text: "你好", status: "queued", received_at: 1700000000 }],
    dialogue: [],
    current: null,
    last_spoken: null,
    playback: null,
    error: null,
    ...overrides,
  };
}

describe("liveControls parity", () => {
  it("matches session and feature gating rules for main and standalone live controls including winding_down", () => {
    expect(liveActionDisabled("start", { state: "stopped" }, { enabled: false })).toBe(true);
    expect(liveActionDisabled("stop", { state: "live" }, { enabled: false })).toBe(false);
    expect(liveActionDisabled("wind_down", { state: "live" }, { enabled: false })).toBe(false);
    expect(liveActionDisabled("start", { state: "stopped" }, { enabled: true })).toBe(false);
    expect(liveActionDisabled("pause", { state: "stopped" }, { enabled: true })).toBe(true);
    expect(liveActionDisabled("resume", { state: "paused" }, { enabled: true })).toBe(false);
    expect(liveActionDisabled("wind_down", { state: "live" }, { enabled: true })).toBe(false);
    expect(liveActionDisabled("wind_down", { state: "stopped" }, { enabled: true })).toBe(true);

    // During winding_down: prevent duplicate start/wind_down/pause, allow stop/mute/skip
    const wdStatus = {
      state: "winding_down",
      muted: false,
      current_job: { id: "job-1" },
      queue_length: 1,
    };
    expect(liveActionDisabled("start", wdStatus, { enabled: true })).toBe(true);
    expect(liveActionDisabled("wind_down", wdStatus, { enabled: true })).toBe(true);
    expect(liveActionDisabled("pause", wdStatus, { enabled: true })).toBe(true);
    expect(liveActionDisabled("stop", wdStatus, { enabled: true })).toBe(false);
    expect(liveActionDisabled("mute", wdStatus, { enabled: true })).toBe(false);
    expect(liveActionDisabled("skip", wdStatus, { enabled: true })).toBe(false);
  });

  it("reorders songs cleanly without shifting non-song items", () => {
    const queue: LiveQueueItem[] = [
      { id: "song-1", type: "song" },
      { id: "chat-1", type: "chat" },
      { id: "song-2", type: "song" },
    ];
    expect(moveSongInQueue(queue, "song-2", -1)).toEqual(["song-2", "chat-1", "song-1"]);
    expect(moveSongInQueue(queue, "song-1", -1)).toBeNull();
  });
});

describe("LiveDesk", () => {
  beforeEach(() => {
    clearDirtyRegistry();
  });

  afterEach(() => {
    clearDirtyRegistry();
    vi.unstubAllGlobals();
  });

  it("renders status, handles start/pause/stop actions, queue reorder & conflict error, mock sfx, and feed tabs", async () => {
    let currentView = makeStudioView();
    const requests: Array<{ url: string; method: string; body?: unknown }> = [];
    let forceQueueConflict = false;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method || "GET";
        const body = init?.body ? JSON.parse(String(init.body)) : undefined;
        requests.push({ url, method, body });

        if (url.endsWith("/api/v1/live/studio")) {
          return Response.json(currentView);
        }
        if (url.endsWith("/api/v1/live/start") && method === "POST") {
          currentView = { ...currentView, state: "live" };
          return Response.json({ state: "live" });
        }
        if (url.endsWith("/api/v1/live/pause") && method === "POST") {
          currentView = { ...currentView, state: "paused" };
          return Response.json({ state: "paused" });
        }
        if (url.endsWith("/api/v1/live/queue") && method === "PUT") {
          if (forceQueueConflict) {
            return new Response(
              JSON.stringify({ code: "CONFLICT", message: "队列已改变", details: null }),
              { status: 409, headers: { "Content-Type": "application/json" } }
            );
          }
          return Response.json({ queue: body });
        }
        if (url.endsWith("/api/v1/live/mock-event") && method === "POST") {
          return Response.json({ status: "queued" });
        }
        return Response.json({});
      })
    );

    render(
      <LiveDesk
        settings={{ overlay_url: "http://127.0.0.1:8020/overlay#token=abc", features: { live_enabled: true } }}
        visible
      />
    );

    await waitFor(() => {
      expect(document.querySelector("[data-desk-session]")?.textContent).toBe("未开播");
      expect(document.querySelector("[data-desk-song-count]")?.textContent).toBe("2 首待播");
      expect(document.querySelector("[data-desk-other-count]")?.textContent).toBe("另有 1 条待播互动");
    });

    // Start live session
    fireEvent.click(document.querySelector('[data-desk-action="start"]') as HTMLButtonElement);
    await waitFor(() => {
      expect(document.querySelector("[data-desk-session]")?.textContent).toBe("本地会话运行中");
    });

    // Pause live session
    fireEvent.click(document.querySelector('[data-desk-action="pause"]') as HTMLButtonElement);
    await waitFor(() => {
      expect(document.querySelector("[data-desk-session]")?.textContent).toBe("队列已暂停");
    });

    // Reorder second song up
    const upBtn = document.querySelector(
      '[data-queue-id="q-song-2"][data-queue-action="up"]'
    ) as HTMLButtonElement;
    fireEvent.click(upBtn);
    await waitFor(() => {
      const putReq = requests.find((r) => r.url.endsWith("/api/v1/live/queue") && r.method === "PUT");
      expect(putReq?.body).toEqual(["q-song-2", "q-chat-1", "q-song-1"]);
    });

    // 409 race displays friendly conflict message
    forceQueueConflict = true;
    fireEvent.click(upBtn);
    await waitFor(() => {
      expect(document.querySelector("[data-desk-action-error]")?.textContent).toBe(
        "队列已更新，请重新选择。"
      );
    });

    // Switch to SFX mock event -> asset field visible & submits metadata.asset_id
    const mockForm = document.querySelector("[data-desk-mock]") as HTMLFormElement;
    const typeSelect = mockForm.querySelector('select[name="type"]') as HTMLSelectElement;
    fireEvent.change(typeSelect, { target: { value: "sfx" } });
    const assetLabel = document.querySelector("[data-desk-asset-label]") as HTMLLabelElement;
    expect(assetLabel.hidden).toBe(false);
    fireEvent.change(mockForm.querySelector('input[name="asset"]') as HTMLInputElement, {
      target: { value: "sample1" },
    });
    fireEvent.submit(mockForm);

    await waitFor(() => {
      const mockReq = requests.find((r) => r.url.endsWith("/api/v1/live/mock-event"));
      expect(mockReq?.body).toMatchObject({
        type: "sfx",
        metadata: { asset_id: "sample1" },
      });
    });

    // Switch feed tab via keyboard ArrowRight (chat -> dialogue -> queue)
    const chatTab = document.getElementById("desk-chat-tab") as HTMLButtonElement;
    fireEvent.keyDown(chatTab, { key: "ArrowRight" });
    expect(document.getElementById("desk-dialogue-tab")?.getAttribute("aria-selected")).toBe("true");
    const dialogueTab = document.getElementById("desk-dialogue-tab") as HTMLButtonElement;
    fireEvent.keyDown(dialogueTab, { key: "ArrowRight" });
    expect(document.getElementById("desk-queue-tab")?.getAttribute("aria-selected")).toBe("true");
  });

  it("drives BroadcastTopBar OBS layout & URLs, StageMonitor layers, ShowDock 6 tabs, and ContextualMockRail", async () => {
    let currentView = makeStudioView({ state: "live" });
    let sceneLayout = { active_layout: "chat" as "chat" | "game", layout_locked: false };
    let activePoll: Record<string, unknown> | null = null;
    let rundownState: Record<string, unknown> = {
      active: false,
      paused: false,
      status: "idle",
      current_index: 0,
      current_segment: null,
      remaining_seconds: 0,
      hot_chat_prompt: false,
    };
    const rundownPlan = {
      name: "多游戏轮播→闲聊",
      enabled_games: ["draw_and_guess", "turtle_soup", "roast_radio", "song_party"],
      hold_on_last: true,
      auto_switch_layout: true,
      chat_entry: {
        opening_mode: "chat_opening",
        opening_chat_minutes: 15,
        poll_duration_seconds: 90,
        min_votes: 1,
        include_continue_chat: true,
        avoid_repeat: true,
        allow_chat_vote_trigger: true,
        vote_trigger_threshold: 2,
        allow_chat_extend: true,
        chat_adaptive_enabled: true,
        chat_hot_threshold_per_2m: 12,
      },
      segments: [
        {
          id: "seg-open",
          title: "开场闲聊",
          kind: "chat",
          duration_minutes: 15,
          obs_layout: "chat",
          auto_start_show: false,
          graceful_finish: true,
          settings: {},
        },
        {
          id: "seg-dg",
          title: "你画我猜 2.0",
          kind: "draw_and_guess",
          duration_minutes: 25,
          obs_layout: "game",
          auto_start_show: true,
          graceful_finish: true,
          settings: {},
        },
      ],
    };

    const requests: Array<{ url: string; method: string; body?: unknown }> = [];
    const writeTextMock = vi.fn(async () => {});
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: writeTextMock },
      configurable: true,
    });
    const openedWindow = { opener: {} as unknown, location: "" };
    const windowOpenSpy = vi.fn(() => openedWindow as unknown as Window);
    vi.stubGlobal("open", windowOpenSpy);

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method || "GET";
        const body = init?.body ? JSON.parse(String(init.body)) : undefined;
        requests.push({ url, method, body });

        if (url.endsWith("/api/v1/live/studio")) return Response.json(currentView);
        if (url.endsWith("/api/v1/live/shows/status")) {
          return Response.json({
            character: { id: "whale", name: "Aqua" },
            draw_and_guess: { active: false, state: "idle", word: "机械键盘" },
            turtle_soup: { active: false, state: "idle", surface: "深夜电梯", answer: "测试汤底" },
            roast_radio: { active: false, mode: "debate", topic: "宵夜白饭", votes_a: 2, votes_b: 1 },
            cold_director: { tier: 2, tier_label: "自娱整活", elapsed_seconds: 310 },
            overtime: {
              active: true,
              energy: 40,
              threshold: 100,
              overtime_minutes: 15,
              max_overtime_minutes: 120,
              remaining_seconds: 900,
            },
            poll: activePoll,
            rundown: rundownState,
            scene_layout: sceneLayout,
          });
        }
        if (url.endsWith("/api/v1/live/games/status")) {
          return Response.json({
            active_game_id: "stardew_valley",
            owner: "studio",
            active_status: { display_name: "星露谷物语", summary: "正在浇水" },
          });
        }
        if (url.endsWith("/api/v1/live/rundown")) {
          return Response.json({
            plan: rundownPlan,
            state: rundownState,
            presets: [],
            game_catalog: [
              { kind: "draw_and_guess", label: "你画我猜 2.0", default_layout: "game", description: "" },
              { kind: "turtle_soup", label: "灵魂海龟汤", default_layout: "game", description: "" },
            ],
          });
        }
        if (url.endsWith("/api/v1/live/scene/layout") && method === "POST") {
          const patch = body as { layout?: "chat" | "game"; locked?: boolean };
          sceneLayout = {
            active_layout: patch.layout ?? sceneLayout.active_layout,
            layout_locked: patch.locked ?? sceneLayout.layout_locked,
          };
          currentView = {
            ...currentView,
            scene: {
              ...currentView.scene,
              background: sceneLayout.active_layout === "game" ? "transparent" : "ocean",
            },
          };
          return Response.json(sceneLayout);
        }
        if (url.endsWith("/api/v1/live/rundown/start") && method === "POST") {
          rundownState = {
            active: true,
            paused: false,
            status: "running",
            current_index: 0,
            current_segment: rundownPlan.segments[0],
            remaining_seconds: 900,
            hot_chat_prompt: true,
          };
          return Response.json({ state: rundownState });
        }
        if (url.endsWith("/api/v1/live/rundown/vote-now") && method === "POST") {
          activePoll = {
            id: "poll-1",
            topic: "接下来玩什么？",
            options: ["你画我猜", "灵魂海龟汤"],
            counts: { 你画我猜: 1, 灵魂海龟汤: 0 },
            total_votes: 1,
            remaining_seconds: 90,
            phase: "started",
          };
          return Response.json({ poll: activePoll });
        }
        if (url.endsWith("/api/v1/live/rundown/settle-vote") && method === "POST") {
          activePoll = null;
          rundownState = {
            ...rundownState,
            current_index: 1,
            current_segment: rundownPlan.segments[1],
          };
          return Response.json({ spoken_text: "投票结果：你画我猜胜出！" });
        }
        if (url.endsWith("/api/v1/live/rundown/next") && method === "POST") {
          return Response.json({ spoken_text: "切到下一环节" });
        }
        if (url.endsWith("/api/v1/live/cold-director/trigger") && method === "POST") {
          return Response.json({ spoken_text: "暖场小剧场启动！" });
        }
        if (url.endsWith("/api/v1/live/mock-event") && method === "POST") {
          const parsed = body as { text?: string } | undefined;
          if (parsed?.text === "1") {
            return Response.json({ status: "recorded", reason: "已计票" });
          }
          return Response.json({ status: "queued" });
        }
        return Response.json({});
      })
    );

    render(
      <LiveDesk
        settings={{
          overlay_url: "http://127.0.0.1:8020/overlay#token=xyz",
          features: { live_enabled: true },
        }}
        visible
      />
    );

    await waitFor(() => {
      expect(document.querySelector("[data-desk-cold-tier]")?.textContent).toContain("T2");
      expect(document.querySelector("[data-desk-overtime-pill]")?.textContent).toContain("+15m · 40%");
    });

    // OBS layout switch & lock
    fireEvent.click(document.querySelector('[data-layout-btn="game"]') as HTMLButtonElement);
    await waitFor(() => {
      expect(
        requests.some(
          (r) =>
            r.url.endsWith("/api/v1/live/scene/layout") &&
            (r.body as { layout?: string })?.layout === "game"
        )
      ).toBe(true);
      expect(document.querySelector("[data-stage-layout-badge]")?.textContent).toContain("游戏布局");
    });

    fireEvent.click(document.querySelector("[data-layout-lock]") as HTMLButtonElement);
    await waitFor(() => {
      expect(document.querySelector("[data-layout-lock]")?.getAttribute("aria-pressed")).toBe("true");
    });

    // Copy OBS URLs menu
    fireEvent.click(document.querySelector("[data-obs-menu-toggle]") as HTMLButtonElement);
    fireEvent.click(document.querySelector('[data-copy-obs="game"]') as HTMLButtonElement);
    await waitFor(() => {
      expect(writeTextMock).toHaveBeenCalledWith(
        "http://127.0.0.1:8020/overlay?layout=game#token=xyz"
      );
    });
    fireEvent.click(document.querySelector("[data-obs-menu-toggle]") as HTMLButtonElement);
    fireEvent.click(document.querySelector("[data-open-draw-guess-preview]") as HTMLButtonElement);
    expect(openedWindow.location).toBe("http://127.0.0.1:8020/overlay/draw-guess?preview=1");

    // StageMonitor 3-way layer switcher -> show_only renders standby placeholder
    fireEvent.click(document.querySelector('[data-stage-layer="show_only"]') as HTMLButtonElement);
    expect(document.getElementById("show-standby-placeholder")).not.toBeNull();
    fireEvent.click(document.querySelector('[data-stage-layer="all"]') as HTMLButtonElement);

    // Rundown start & poll -> StageMonitor renders #live-poll-card & ContextualMockRail adapts to poll
    fireEvent.click(document.querySelector("[data-rundown-start]") as HTMLButtonElement);
    await waitFor(() => {
      expect(document.querySelector("[data-rundown-hot-chat]")).not.toBeNull();
    });
    fireEvent.click(document.querySelector("[data-rundown-vote-now]") as HTMLButtonElement);
    await waitFor(() => {
      expect(document.getElementById("live-poll-card")).not.toBeNull();
      expect(document.querySelector("[data-simulator-context]")?.textContent).toBe("投票进行中");
      expect(document.querySelector('[data-quick-mock="poll-vote-1"]')).not.toBeNull();
      expect(document.querySelector('[data-quick-mock="poll-settle-empty"]')).not.toBeNull();
    });

    // Vote 1 and settle vote
    fireEvent.click(document.querySelector('[data-quick-mock="poll-vote-1"]') as HTMLButtonElement);
    await waitFor(() => {
      expect(
        requests.some((r) => r.url.endsWith("/api/v1/live/mock-event") && (r.body as { text?: string })?.text === "1")
      ).toBe(true);
    });
    fireEvent.click(document.querySelector("[data-rundown-settle-vote]") as HTMLButtonElement);
    await waitFor(() => {
      expect(document.getElementById("live-poll-card")).toBeNull();
    });

    // Switch ShowDock tabs -> ContextualMockRail adapts + host-only secret toggle + Cold Director trigger
    fireEvent.click(document.querySelector('[data-dock-tab="draw_guess"]') as HTMLButtonElement);
    expect(document.querySelector("[data-simulator-context]")?.textContent).toBe("你画我猜 2.0");
    expect(document.querySelector('[data-quick-mock="chat-guess"]')).not.toBeNull();
    fireEvent.click(document.querySelector("[data-dg-toggle-secret]") as HTMLButtonElement);
    expect(screen.getByText("机械键盘")).toBeInTheDocument();

    fireEvent.click(document.querySelector('[data-dock-tab="cold_director"]') as HTMLButtonElement);
    fireEvent.click(document.getElementById("desk-cold-trigger-btn") as HTMLButtonElement);
    await waitFor(() => {
      expect(document.querySelector("[data-desk-action-state]")?.textContent).toBe("暖场小剧场启动！");
    });

    // Pinned gift button -> sends price & count matching InteractiveRulesService.extract_gift_info
    fireEvent.click(document.querySelector('[data-quick-mock="gift-rice"]') as HTMLButtonElement);
    await waitFor(() => {
      const giftReq = requests.find(
        (r) =>
          r.url.endsWith("/api/v1/live/mock-event") &&
          (r.body as { type?: string })?.type === "gift"
      );
      expect(giftReq?.body).toMatchObject({
        type: "gift",
        text: "应援礼物",
        metadata: { gift_name: "应援礼物", count: 1, price: 100 },
      });
    });

    // Layout mode switcher (cockpit -> theater -> cockpit) & collapsible simulator
    expect(document.querySelector('[data-console-grid-mode]')?.getAttribute("data-console-grid-mode")).toBe(
      "cockpit"
    );
    fireEvent.click(document.querySelector('[data-console-layout="theater"]') as HTMLButtonElement);
    expect(document.querySelector('[data-console-grid-mode]')?.getAttribute("data-console-grid-mode")).toBe(
      "theater"
    );
    fireEvent.click(document.querySelector('[data-console-layout="cockpit"]') as HTMLButtonElement);
    expect(document.querySelector('[data-console-grid-mode]')?.getAttribute("data-console-grid-mode")).toBe(
      "cockpit"
    );

    fireEvent.click(document.querySelector("[data-simulator-toggle]") as HTMLButtonElement);
    expect(document.querySelector('[data-quick-mock="gift-rice"]')).toBeNull();
    fireEvent.click(document.querySelector("[data-simulator-toggle]") as HTMLButtonElement);
    expect(document.querySelector('[data-quick-mock="gift-rice"]')).not.toBeNull();

    // Live time adjustments, custom vote duration & custom extend-chat minutes in ShowDock
    fireEvent.click(document.querySelector('[data-dock-tab="rundown"]') as HTMLButtonElement);
    fireEvent.click(document.querySelector('[data-rundown-delta="5"]') as HTMLButtonElement);
    await waitFor(() => {
      expect(
        requests.some(
          (r) =>
            r.url.endsWith("/api/v1/live/rundown/adjust-time") &&
            (r.body as { delta_minutes?: number })?.delta_minutes === 5
        )
      ).toBe(true);
    });

    fireEvent.change(document.querySelector("[data-rundown-set-remaining-input]") as HTMLInputElement, {
      target: { value: "25" },
    });
    fireEvent.click(document.querySelector("[data-rundown-set-remaining-btn]") as HTMLButtonElement);
    await waitFor(() => {
      expect(
        requests.some(
          (r) =>
            r.url.endsWith("/api/v1/live/rundown/adjust-time") &&
            (r.body as { set_remaining_minutes?: number })?.set_remaining_minutes === 25
        )
      ).toBe(true);
    });

    fireEvent.change(document.querySelector("[data-rundown-extend-minutes]") as HTMLInputElement, {
      target: { value: "8" },
    });
    fireEvent.click(document.querySelector("[data-rundown-extend-chat]") as HTMLButtonElement);
    await waitFor(() => {
      expect(
        requests.some(
          (r) =>
            r.url.endsWith("/api/v1/live/rundown/extend-chat") &&
            (r.body as { minutes?: number })?.minutes === 8
        )
      ).toBe(true);
    });

    fireEvent.change(document.querySelector("[data-rundown-vote-duration]") as HTMLInputElement, {
      target: { value: "45" },
    });
    fireEvent.click(document.querySelector("[data-rundown-vote-now]") as HTMLButtonElement);
    await waitFor(() => {
      expect(
        requests.some(
          (r) =>
            r.url.endsWith("/api/v1/live/rundown/vote-now") &&
            (r.body as { duration_seconds?: number })?.duration_seconds === 45
        )
      ).toBe(true);
    });
  });

  it("handles winding_down controls, blocking_tasks badge, dynamic character labels, and dynamic plugins in ShowDock", async () => {
    let currentView = makeStudioView({
      state: "live",
      character: { id: "star", version: 1, name: "星璃" },
      current: { id: "job-9", type: "chat", status: "playing" },
    });
    const requests: Array<{ url: string; method: string; body?: unknown }> = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method || "GET";
        const body = init?.body ? JSON.parse(String(init.body)) : undefined;
        requests.push({ url, method, body });

        if (url.endsWith("/api/v1/live/studio")) return Response.json(currentView);
        if (url.endsWith("/api/v1/live/shows/status")) {
          return Response.json({
            state: currentView.state,
            winding_down: currentView.winding_down,
            character: { id: "star", name: "星璃" },
            overtime: { active: true, energy: 20, threshold: 100, overtime_minutes: 0, remaining_seconds: 600 },
          });
        }
        if (url.endsWith("/api/v1/live/plugins")) {
          return Response.json({
            plugins: [
              {
                manifest: {
                  id: "chinese_chess",
                  name: "中国象棋",
                  category: "game",
                  default_layout: "game",
                  actions: [
                    { name: "move_piece", label: "♟️ 走棋一步" },
                    { name: "offer_draw", label: "🤝 提议和棋" },
                  ],
                },
                active: true,
                enabled: true,
                has_active_task: true,
                active_task_summary: "象棋残局对弈中",
                status_summary: {},
              },
            ],
            config: {
              enabled_plugins: ["chinese_chess"],
              active_slot_plugins: { stage_activity: "chinese_chess" },
              rotation_enabled: false,
              rotation_pool: [],
              rotation_trigger: "manual",
              rotation_interval_minutes: 20,
              plugin_settings: {},
            },
            validation: { ok: true, conflicts: [], warnings: [] },
          });
        }
        if (url.endsWith("/api/v1/live/games/status")) {
          return Response.json({
            active_game_id: "chinese_chess",
            owner: "studio",
            active_status: { display_name: "中国象棋", summary: "第 5 回合" },
          });
        }
        if (url.endsWith("/api/v1/live/wind_down") && method === "POST") {
          currentView = {
            ...currentView,
            state: "winding_down",
            winding_down: {
              active: true,
              reason: "主播手动收尾",
              source: "manual",
              blocking_tasks: [
                {
                  kind: "plugin",
                  id: "chinese_chess",
                  name: "中国象棋 (第 5 回合)",
                  boundary: "round_end",
                },
              ],
            },
          };
          return Response.json({ state: "winding_down" });
        }
        if (url.endsWith("/api/v1/live/plugins/chinese_chess/action") && method === "POST") {
          return Response.json({ spoken_text: "将帅对峙，小心应对！" });
        }
        return Response.json({});
      })
    );

    render(
      <LiveDesk
        settings={{ overlay_url: "http://127.0.0.1:8020/overlay", features: { live_enabled: true } }}
        visible
      />
    );

    await waitFor(() => {
      expect(document.querySelector('[data-desk-action="wind_down"]')).not.toBeNull();
    });

    // Dynamic character name in Draw & Guess mode option and no hardcoded 白饭 in OvertimeHud
    fireEvent.click(document.querySelector('[data-dock-tab="draw_guess"]') as HTMLButtonElement);
    expect(document.body.textContent).toContain("星璃 作画观众猜");
    expect(document.body.textContent).not.toContain("白饭加班能量条");

    // Dynamic game plugin actions in ShowDock games tab
    fireEvent.click(document.querySelector('[data-dock-tab="games"]') as HTMLButtonElement);
    await waitFor(() => {
      expect(document.querySelector('[data-dock-game-action="move_piece"]')).not.toBeNull();
    });
    fireEvent.click(document.querySelector('[data-dock-game-action="move_piece"]') as HTMLButtonElement);
    await waitFor(() => {
      expect(
        requests.some(
          (r) =>
            r.url.endsWith("/api/v1/live/plugins/chinese_chess/action") &&
            (r.body as { action?: string })?.action === "move_piece"
        )
      ).toBe(true);
    });

    // Trigger wind_down
    fireEvent.click(document.querySelector('[data-desk-action="wind_down"]') as HTMLButtonElement);
    await waitFor(() => {
      expect(document.querySelector("[data-desk-session]")?.textContent).toBe("正在收尾下播");
      const wdBadge = document.querySelector("[data-desk-winding-down]");
      expect(wdBadge).not.toBeNull();
      expect(wdBadge?.textContent).toContain("中国象棋 (第 5 回合)");
      expect(wdBadge?.textContent).not.toContain("[object Object]");
    });

    const hudRender = render(
      <OvertimeHud
        shows={{
          state: "winding_down",
          winding_down: {
            active: true,
            blocking_tasks: [
              { kind: "plugin", id: "draw_and_guess", name: "你画我猜 2.0", boundary: "round_end" },
            ],
          },
        }}
      />
    );
    expect(hudRender.container.querySelector("#winding-down-stage-pill")?.textContent).toContain(
      "你画我猜 2.0"
    );
    expect(hudRender.container.querySelector("#winding-down-stage-pill")?.textContent).not.toContain(
      "[object Object]"
    );
    hudRender.unmount();

    const startBtn = document.querySelector('[data-desk-action="start"]') as HTMLButtonElement;
    const stopBtn = document.querySelector('[data-desk-action="stop"]') as HTMLButtonElement;
    const muteBtn = document.querySelector('[data-desk-action="mute"]') as HTMLButtonElement;
    const skipBtn = document.querySelector('[data-desk-action="skip"]') as HTMLButtonElement;
    expect(startBtn.disabled).toBe(true);
    expect(stopBtn.disabled).toBe(false);
    expect(stopBtn.textContent).toBe("立即停止");
    expect(muteBtn.disabled).toBe(false);
    expect(skipBtn.disabled).toBe(false);
  });
});

describe("LiveMusicPage and LiveSettingsPage", () => {
  beforeEach(() => {
    clearDirtyRegistry();
    characterDisplayStore.reset();
  });

  afterEach(() => {
    clearDirtyRegistry();
    characterDisplayStore.reset();
    vi.unstubAllGlobals();
  });

  it("uploads and deletes local songs, gates singing option, and filters online song covers", async () => {
    let songs = [
      { id: "song-1", title: "深海摇篮曲", artist: "Aqua", live_allowed: true, vocal: "abc" },
    ];
    const requests: Array<{ url: string; method: string; body?: unknown }> = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method || "GET";
        requests.push({ url, method });

        if (url.endsWith("/api/v1/live/music")) {
          return Response.json({
            settings: { default_mode: "direct", volume: 0.8, queue_limit: 20, cooldown_seconds: 30 },
            songs,
            singing: { available: false, reason: "演唱模型尚未接入" },
          });
        }
        if (url.endsWith("/api/v1/live/online")) {
          return Response.json({
            settings: {
              enabled: true,
              usage: "local_test",
              sources: ["bodian", "migu"],
              quality: "flac_preferred",
              fallback_bitrate: 320000,
              allow_lower_quality: false,
              cache_limit_mib: 15360,
              max_download_mib: 96,
              max_duration_seconds: 600,
              license_note: "test",
              live_allowed: true,
              commercial_allowed: false,
            },
            component: { installed: true, running: true, migu_configured: false },
            cache_bytes: 0,
            candidates: [],
          });
        }
        if (url.includes("/api/v1/live/online/search")) {
          return Response.json({
            songs: [
              {
                id: "ol-1",
                title: "允许封面曲",
                artist: "歌手X",
                duration: 185,
                cover: "http://p2.music.126.net/ok.jpg",
              },
              {
                id: "ol-2",
                title: "非法封面曲",
                artist: "歌手Y",
                duration: 200,
                cover: "https://untrusted.example/bad.jpg",
              },
            ],
          });
        }
        if (url.endsWith("/api/v1/live/songs/song-1") && method === "DELETE") {
          songs = [];
          return Response.json({ removed: "song-1" });
        }
        if (url.endsWith("/api/v1/live/uploads") && method === "POST") {
          return Response.json({ id: "a".repeat(64), format: "wav", duration: 10 });
        }
        if (url.includes("/api/v1/live/songs/") && method === "PUT") {
          const savedSong = JSON.parse(String(init?.body || "{}"));
          songs = [...songs, savedSong];
          return Response.json(savedSong);
        }
        if (url.endsWith("/api/v1/live/online/confirm") && method === "POST") {
          return Response.json({ status: "queued" });
        }
        return Response.json({});
      })
    );

    vi.stubGlobal("confirm", vi.fn(() => true));

    render(
      <LiveMusicPage
        settings={{ features: { live_enabled: true } }}
        visible
        onFeedback={vi.fn()}
      />
    );

    await waitFor(() => {
      expect(screen.getByText("深海摇篮曲")).toBeInTheDocument();
    });

    const singOption = document.querySelector('#request-mode option[value="sing"]') as HTMLOptionElement;
    expect(singOption.disabled).toBe(true);
    expect(singOption.textContent).toBe("演唱（模型待接入）");

    // Search online songs and verify cover allowlist
    fireEvent.change(document.getElementById("online-query") as HTMLInputElement, {
      target: { value: "海" },
    });
    fireEvent.submit(document.getElementById("online-search-form") as HTMLFormElement);

    await waitFor(() => {
      expect(screen.getByText("允许封面曲")).toBeInTheDocument();
      expect(screen.getByText("非法封面曲")).toBeInTheDocument();
    });
    const covers = document.querySelectorAll("#online-results img");
    expect(covers).toHaveLength(1);
    expect(covers[0]?.getAttribute("src")).toBe("https://p2.music.126.net/ok.jpg");

    // Delete local song
    fireEvent.click(screen.getByRole("button", { name: "移除歌曲 深海摇篮曲" }));
    await waitFor(() => {
      expect(requests.some((r) => r.url.endsWith("/api/v1/live/songs/song-1") && r.method === "DELETE")).toBe(
        true
      );
    });
  });

  it("keeps gated Live2D option disabled in LiveSettingsPage even when avatar_enabled was stored", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/api/v1/live/options")) {
          return Response.json({
            timezone: "Asia/Shanghai",
            web_fetch: false,
            weather: null,
            idle: false,
            idle_text: "",
          });
        }
        if (url.endsWith("/api/v1/live/view")) {
          return Response.json({
            scene: { width: 1920, height: 1080, title: "live", background: "ocean", items: [] },
            queue: [],
            events: [],
            state: "stopped",
            live2d: null,
            activities: [{ topic: "夜宵选择", options: ["泡面", "水果"], result: "泡面胜出" }],
          });
        }
        if (url.endsWith("/api/v1/system/settings/performance")) {
          return Response.json({ pets_enabled: true, avatar_enabled: true });
        }
        if (url.endsWith("/api/v1/system/cache")) {
          return Response.json({
            categories: {
              music: {
                bytes: 2048,
                limit_bytes: 4096,
                reclaimable_bytes: 512,
                protected_bytes: 1536,
              },
            },
            settings: { music_limit_mib: 1024 },
          });
        }
        return Response.json({});
      })
    );

    render(<LiveSettingsPage visible />);

    await waitFor(() => {
      const petsCheckbox = screen.getByLabelText("显示角色宠物") as HTMLInputElement;
      expect(petsCheckbox.disabled).toBe(false);
      expect(petsCheckbox.checked).toBe(true);
      expect((document.getElementById("live-timezone") as HTMLInputElement).value).toBe("Asia/Shanghai");
      expect(document.getElementById("live-poll-state")?.textContent).toBe("夜宵选择 · 泡面胜出");
      expect(document.querySelector('a[href="#cache-panel"]')?.textContent).toContain("前往统一缓存设置");
    });

    const avatarCheckbox = screen.getByLabelText("直播 3D/Live2D 形象同步（暂未开放）") as HTMLInputElement;
    expect(avatarCheckbox.disabled).toBe(true);
    expect(avatarCheckbox.checked).toBe(false);
    expect(screen.getByText(/控制对话、语音通话与直播台是否展示当前角色形象/)).toBeInTheDocument();

    const windDownInput = document.getElementById("live-wind-down-timeout") as HTMLInputElement;
    expect(windDownInput.value).toBe("0");
  });

  it("renders all five LiveFeature workbench tabs cleanly", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/api/v1/live/studio")) return Response.json(makeStudioView());
        if (url.endsWith("/api/v1/live/view")) {
          return Response.json({
            scene: { width: 1920, height: 1080, title: "live", background: "ocean", items: [] },
            queue: [],
            events: [],
            state: "stopped",
            live2d: null,
          });
        }
        if (url.endsWith("/api/v1/live/music")) {
          return Response.json({
            settings: { default_mode: "direct", volume: 0.8, queue_limit: 20, cooldown_seconds: 30 },
            songs: [],
            singing: { available: false, reason: "待接入" },
          });
        }
        if (url.endsWith("/api/v1/live/online")) {
          return Response.json({
            settings: {
              enabled: false,
              usage: "local_test",
              sources: ["bodian"],
              quality: "flac_preferred",
              fallback_bitrate: 320000,
              allow_lower_quality: false,
              cache_limit_mib: 15360,
              max_download_mib: 96,
              max_duration_seconds: 600,
              license_note: "",
              live_allowed: false,
              commercial_allowed: false,
            },
            component: { installed: true, running: false },
            cache_bytes: 0,
            candidates: [],
          });
        }
        if (url.endsWith("/api/v1/live/options")) {
          return Response.json({ timezone: null, web_fetch: false, weather: null, idle: false, idle_text: "" });
        }
        if (url.endsWith("/api/v1/system/settings/performance")) {
          return Response.json({ pets_enabled: true, avatar_enabled: false });
        }
        if (url.endsWith("/api/v1/system/cache")) {
          return Response.json({ categories: {}, settings: {} });
        }
        if (url.endsWith("/api/v1/live/interactive-rules")) {
          return Response.json({
            song_request: { mode: "free", min_coin: 0, gift_names: [] },
            draw_and_guess: { enabled: true, trigger_mode: "gift_only", min_coin: 10, round_duration_sec: 60, gift_names: [] },
          });
        }
        if (url.endsWith("/api/v1/live/games/status")) {
          return Response.json({ active_game_id: "stardew_valley", owner: "studio", active_status: { display_name: "星露谷物语" } });
        }
        if (url.endsWith("/api/v1/live/games/device/stardew")) {
          return Response.json({ configured: false, online: false, state: null });
        }
        if (url.endsWith("/api/v1/live/draw-and-guess/status")) {
          return Response.json({ active: false, state: "idle" });
        }
        return Response.json({});
      })
    );

    const tabs = ["live", "live-scene", "live-music", "live-settings", "live-interaction"] as const;
    for (const page of tabs) {
      const { unmount } = render(
        <LiveFeature
          route={{
            page,
            section: "live",
            anchor: null,
            routeKind: undefined,
            routeId: undefined,
            taskId: undefined,
            hash: `#${page}`,
          }}
        />
      );
      expect(document.querySelector(`[data-section="${page}"]`)).not.toBeNull();
      await waitFor(() => {
        expect(document.querySelector("[data-live-page]")).not.toBeNull();
      });
      unmount();
    }
  });

  it("uploads local song via /api/v1/live/uploads and PUT /api/v1/live/songs/{id} and confirms online candidate", async () => {
    const calls: Array<{ url: string; method: string; body?: unknown }> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method || "GET";
        calls.push({ url, method, body: typeof init?.body === "string" ? JSON.parse(init.body) : undefined });

        if (url.endsWith("/api/v1/live/music")) {
          return Response.json({
            settings: { default_mode: "direct", volume: 0.8, queue_limit: 20, cooldown_seconds: 30 },
            songs: [],
            singing: { available: false, reason: "待接入" },
          });
        }
        if (url.endsWith("/api/v1/live/online")) {
          return Response.json({
            settings: {
              enabled: true,
              usage: "local_test",
              sources: ["bodian"],
              quality: "flac_preferred",
              fallback_bitrate: 320000,
              allow_lower_quality: false,
              cache_limit_mib: 15360,
              max_download_mib: 96,
              max_duration_seconds: 600,
              license_note: "test",
              live_allowed: true,
              commercial_allowed: false,
            },
            component: { installed: true, running: true, migu_configured: true },
            cache_bytes: 0,
            candidates: [
              {
                token: "tok_12345678901234567890",
                requester: "观众甲",
                songs: [{ id: "cand-1", title: "候选曲", artist: "歌手Z", duration: 120 }],
              },
            ],
          });
        }
        if (url.endsWith("/api/v1/live/uploads") && method === "POST") {
          return Response.json({ id: "b".repeat(64) });
        }
        if (url.includes("/api/v1/live/songs/") && method === "PUT") {
          return Response.json({});
        }
        if (url.endsWith("/api/v1/live/online/confirm") && method === "POST") {
          return Response.json({ status: "queued" });
        }
        return Response.json({});
      })
    );

    render(<LiveMusicPage settings={{ features: { live_enabled: true } }} visible onFeedback={vi.fn()} />);

    await waitFor(() => {
      expect(screen.getByText("候选曲")).toBeInTheDocument();
      expect(screen.getByText("在线点歌（可选组件）")).toBeInTheDocument();
      expect(screen.getByText(/咪咕点歌凭证需在服务端配置/)).toBeInTheDocument();
      expect(document.body.textContent).not.toContain("MIGU_COOKIE");
      expect(document.querySelectorAll("h1")).toHaveLength(1);
    });

    // Confirm candidate
    fireEvent.click(screen.getByRole("button", { name: "确认 1" }));
    await waitFor(() => {
      const confirmCall = calls.find((c) => c.url.endsWith("/api/v1/live/online/confirm"));
      expect(confirmCall?.body).toEqual({ token: "tok_12345678901234567890", number: 1 });
    });

    // Upload local song
    fireEvent.click(document.getElementById("import-song") as HTMLButtonElement);
    fireEvent.change(document.getElementById("song-title") as HTMLInputElement, {
      target: { value: "新上传歌" },
    });
    fireEvent.change(document.getElementById("song-license") as HTMLTextAreaElement, {
      target: { value: "自有原创" },
    });
    fireEvent.change(document.getElementById("song-lyrics") as HTMLTextAreaElement, {
      target: { value: "[00:05.00]第一句" },
    });
    const fileInput = document.getElementById("song-file") as HTMLInputElement;
    const file = new File(["RIFF"], "song.wav", { type: "audio/wav" });
    Object.defineProperty(fileInput, "files", { value: [file], configurable: true });
    fireEvent.submit(document.getElementById("song-form") as HTMLFormElement);

    await waitFor(() => {
      expect(calls.some((c) => c.url.includes("/api/v1/live/songs/") && c.method === "PUT")).toBe(
        true
      );
    });
    const putSong = calls.find((c) => c.url.includes("/api/v1/live/songs/") && c.method === "PUT");
    expect(putSong?.body).toMatchObject({
      title: "新上传歌",
      audio: "b".repeat(64),
      lyrics: [{ time: 5, text: "第一句" }],
    });
  });

  it("renders LiveStandaloneApp login gate on 401 and boots into desk after login", async () => {
    let authed = false;
    window.history.replaceState(null, "", "/live");

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith("/api/v1/system/auth/login") && init?.method === "POST") {
          authed = true;
          return Response.json({ authenticated: true });
        }
        if (url.endsWith("/api/v1/system/settings")) {
          if (!authed) {
            return new Response(JSON.stringify({ code: "UNAUTHORIZED", message: "请登录", details: null }), {
              status: 401,
              headers: { "Content-Type": "application/json" },
            });
          }
          return Response.json({ features: { live_enabled: true }, overlay_url: "http://127.0.0.1/overlay" });
        }
        if (url.endsWith("/api/v1/live/studio")) {
          return Response.json(makeStudioView());
        }
        if (url.endsWith("/api/v1/operations/account/bilibili")) {
          return Response.json({ state: "not_configured" });
        }
        return Response.json({});
      })
    );

    render(<LiveStandaloneApp />);

    await waitFor(() => {
      expect(document.getElementById("login-form")).not.toBeNull();
    });

    fireEvent.change(document.getElementById("token") as HTMLInputElement, {
      target: { value: "admin-tok" },
    });
    fireEvent.submit(document.getElementById("login-form") as HTMLFormElement);

    await waitFor(() => {
      const deskEl = document.getElementById("live-desk");
      expect(deskEl).not.toBeNull();
      expect(deskEl?.tagName).toBe("DIV");
      expect(document.querySelector("[data-desk-session]")?.textContent).toBe("未开播");
      expect(screen.getByText("Aqua 直播工坊")).toBeInTheDocument();
      const tabs = [...document.querySelectorAll("[data-live-tab]")].map((el) =>
        el.textContent?.trim()
      );
      expect(tabs).toEqual(["导播台", "排班与规则", "场景编排", "曲库与点歌", "直播设置"]);
    });

    fireEvent.click(document.querySelector('[data-live-tab="interaction"]') as HTMLAnchorElement);
    await waitFor(() => {
      expect(document.querySelector('[data-live-page="live-interaction"]')).not.toBeNull();
    });
  });

  it("renders collapsible LiveBrainPanel from /api/v1/live/brain and toggles voice bridge start/stop", async () => {
    let bridgeActive = false;
    const calls: Array<{ url: string; method: string; body?: unknown }> = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method || "GET";
        const body = init?.body ? JSON.parse(String(init.body)) : undefined;
        calls.push({ url, method, body });

        if (url.endsWith("/api/v1/live/studio")) {
          return Response.json(makeStudioView({ state: "live" }));
        }
        if (url.endsWith("/api/v1/live/games/status")) {
          return Response.json({
            active_game_id: "stardew_valley",
            owner: "operator",
            planner_enabled: true,
            control_version: 3,
            active_status: { display_name: "星露谷物语" },
          });
        }
        if (url.endsWith("/api/v1/live/brain")) {
          return Response.json({
            session_id: "sess-1",
            state: "live",
            generation: 7,
            interrupt_count: 2,
            interrupted_spoken: "刚想说今天天气",
            brief: {
              active_goal: "和观众一起完成春季播种",
              plan_steps: ["浇水", "种防风草"],
              running_narrative: "号主接管手柄，正在整理农田。",
              callback_jokes: ["白饭忘带水壶"],
              emotional_stance: "cheerful",
              revision: 4,
            },
            cognitive_brain: {
              occupancy_percent: 42.5,
              compact_count: 1,
              active_tokens: 41779,
              configured_tokens: 98304,
              refresh_count: 6,
              pending_events: 1,
              refresh_in_flight: false,
            },
            arbiter: {
              running: true,
              generation: 7,
              interrupt_count: 2,
              proactive_cooldown_seconds: 30,
              proactive_count: 3,
              game_executor_hook_attached: true,
              game_queue_depth: 1,
              game_dispatches_executed: 5,
              game_dispatch_errors: 0,
            },
            voice_bridge: {
              active: bridgeActive,
              configured: true,
              utterance_count: bridgeActive ? 4 : 0,
            },
          });
        }
        if (url.endsWith("/api/v1/live/voice-bridge/start") && method === "POST") {
          bridgeActive = true;
          return Response.json({
            active: true,
            status: { active: true, configured: true, utterance_count: 0 },
          });
        }
        if (url.endsWith("/api/v1/live/voice-bridge/stop") && method === "POST") {
          bridgeActive = false;
          return Response.json({ active: false, configured: true, utterance_count: 4 });
        }
        return Response.json({});
      })
    );

    render(<LiveDesk settings={{ local_access: true }} />);

    await waitFor(() => {
      expect(document.querySelector("[data-brain-fast-summary]")?.textContent).toContain("gen 7");
      expect(document.querySelector("[data-brain-fast-summary]")?.textContent).toContain("打断 2");
      expect(document.querySelector("[data-brain-slow-summary]")?.textContent).toContain("42.5%");
      expect(document.querySelector("[data-brain-slow-summary]")?.textContent).toContain("压缩 1");
      expect(document.querySelector("[data-brain-game-summary]")?.textContent).toContain("号主接管 (operator)");
    });

    // Details start collapsed
    expect(document.getElementById("live-brain-details")).toBeNull();

    // Expand panel and inspect CognitiveBrief + Game Executor
    fireEvent.click(document.getElementById("live-brain-toggle") as HTMLButtonElement);
    expect(document.getElementById("live-brain-details")).not.toBeNull();
    expect(document.querySelector('[data-brain-section="slow"]')?.textContent).toContain("41779 / 98304");
    expect(document.querySelector("[data-brief-goal]")?.textContent).toBe("和观众一起完成春季播种");
    expect(document.querySelector("[data-brief-stance]")?.textContent).toBe("cheerful");
    expect(document.querySelector("[data-brief-narrative]")?.textContent).toContain("整理农田");
    expect(document.querySelector("[data-brief-steps]")?.textContent).toContain("浇水");
    expect(document.querySelector("[data-brief-callbacks]")?.textContent).toContain("白饭忘带水壶");
    expect(document.querySelector("[data-game-owner]")?.textContent).toBe("号主接管 (operator)");

    // Toggle voice bridge start -> stop
    const bridgeBtn = document.getElementById("live-voice-bridge-toggle") as HTMLButtonElement;
    expect(bridgeBtn.textContent).toBe("开启语音连麦桥");
    fireEvent.click(bridgeBtn);
    await waitFor(() => {
      expect(calls.some((c) => c.url.endsWith("/api/v1/live/voice-bridge/start") && c.method === "POST")).toBe(true);
      expect(document.querySelector("[data-voice-bridge-badge]")?.textContent).toContain("连麦桥运行中");
    });

    fireEvent.click(document.getElementById("live-voice-bridge-toggle") as HTMLButtonElement);
    await waitFor(() => {
      expect(calls.some((c) => c.url.endsWith("/api/v1/live/voice-bridge/stop") && c.method === "POST")).toBe(true);
      expect(document.querySelector("[data-voice-bridge-badge]")?.textContent).toContain("连麦桥未开启");
    });
  });

  it("exposes and saves duplex_barge_in_enabled, game_planner_enabled, and proactive_commentary_cooldown_seconds in LiveSettingsPage", async () => {
    const savedBodies: Array<Record<string, unknown>> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method || "GET";
        if (url.endsWith("/api/v1/live/options") && method === "GET") {
          return Response.json({
            timezone: "Asia/Shanghai",
            web_fetch: false,
            weather: null,
            idle: false,
            idle_text: "",
            wind_down_timeout_minutes: 0,
            duplex_barge_in_enabled: true,
            game_planner_enabled: false,
            proactive_commentary_cooldown_seconds: 45,
          });
        }
        if (url.endsWith("/api/v1/live/options") && method === "PUT") {
          const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
          savedBodies.push(body);
          return Response.json(body);
        }
        if (url.endsWith("/api/v1/live/view")) {
          return Response.json({
            scene: { width: 1920, height: 1080, title: "live", background: "ocean", items: [] },
            queue: [],
            events: [],
            state: "stopped",
            live2d: null,
          });
        }
        if (url.endsWith("/api/v1/system/settings/performance")) {
          return Response.json({ pets_enabled: true, avatar_enabled: false });
        }
        return Response.json({});
      })
    );

    render(<LiveSettingsPage visible />);

    const bargeIn = (await waitFor(() => document.getElementById("live-duplex-barge-in"))) as HTMLInputElement;
    const gamePlanner = document.getElementById("live-game-planner") as HTMLInputElement;
    const cooldown = document.getElementById("live-proactive-cooldown") as HTMLInputElement;

    await waitFor(() => {
      expect(bargeIn.checked).toBe(true);
      expect(gamePlanner.checked).toBe(false);
      expect(cooldown.value).toBe("45");
    });

    fireEvent.click(bargeIn);
    fireEvent.click(gamePlanner);
    fireEvent.change(cooldown, { target: { value: "12" } });
    fireEvent.submit(document.getElementById("live-options-form") as HTMLFormElement);

    await waitFor(() => {
      expect(savedBodies).toHaveLength(1);
      expect(savedBodies[0]).toMatchObject({
        duplex_barge_in_enabled: false,
        game_planner_enabled: true,
        proactive_commentary_cooldown_seconds: 12,
      });
    });
  });
});
