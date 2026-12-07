import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearDirtyRegistry, hasAnyUnsavedChanges } from "@/shared/lib/dirtyRegistry";
import type { RundownStatusResponse } from "./consoleTypes";
import { LiveInteractionPage } from "./LiveInteractionPage";
import { LiveScenePage } from "./LiveScenePage";
import { createDefaultRundownPlan } from "./RundownBuilderPanel";
import type { LiveScheduleItem, LiveViewData, SceneData } from "./types";

function buildBaseRules(overrides: Record<string, unknown> = {}) {
  return {
    song_request: { mode: "free", min_coin: 0, gift_names: [] },
    draw_and_guess: {
      enabled: true,
      trigger_mode: "gift_only",
      min_coin: 0,
      round_duration_sec: 30,
      gift_names: [],
    },
    game_livestream: {
      enabled: true,
      active_game: "stardew_valley",
    },
    ...overrides,
  };
}

function buildBaseRundown(): RundownStatusResponse {
  const defaultPlan = createDefaultRundownPlan();
  return {
    plan: defaultPlan,
    state: {
      active: false,
      paused: false,
      status: "idle",
      current_index: 0,
      remaining_seconds: 0,
    },
    presets: [
      {
        id: "multi_game_chat",
        name: "多游戏轮播→闲聊",
        description: "开场闲聊后投票选游戏",
        plan: defaultPlan,
      },
      {
        id: "device_and_shows",
        name: "游戏实机+互动→闲聊",
        description: "实机游戏与小剧场",
        plan: {
          ...defaultPlan,
          name: "游戏实机+互动→闲聊",
          enabled_games: ["stardew_valley", "pvz", "draw_and_guess"],
        },
      },
      {
        id: "late_night_llm",
        name: "纯LLM轻综艺夜场",
        description: "夜场海龟汤与锐评",
        plan: {
          ...defaultPlan,
          name: "纯LLM轻综艺夜场",
          enabled_games: ["turtle_soup", "roast_radio", "song_party"],
        },
      },
    ],
    game_catalog: [
      { kind: "draw_and_guess", label: "你画我猜 2.0", default_layout: "game", description: "作画抢答" },
      { kind: "turtle_soup", label: "灵魂海龟汤", default_layout: "game", description: "推理线索" },
      { kind: "roast_radio", label: "锐评辩论", default_layout: "chat", description: "正反辩论" },
      { kind: "song_party", label: "点歌听歌会", default_layout: "chat", description: "听歌伴播" },
      { kind: "stardew_valley", label: "星露谷物语", default_layout: "game", description: "牧场实机" },
      { kind: "pvz", label: "植物大战僵尸", default_layout: "game", description: "草坪防线" },
    ],
  };
}

function buildFineSettings() {
  return {
    cold_director: {
      tier1_delay_sec: 90,
      tier2_delay_sec: 300,
      tier3_delay_sec: 900,
      tier1_cooldown_sec: 90,
      tier2_cooldown_sec: 150,
      tier3_cadence_sec: 300,
    },
    overtime: {
      threshold: 100,
      gift_coin_multiplier: 1.5,
      chat_base_energy: 6,
      chat_cooldown_seconds: 15,
      decay_per_minute: 4,
      default_base_duration_minutes: 60,
      default_max_overtime_minutes: 120,
      default_extension_step_minutes: 15,
    },
    draw_and_guess: {
      duration_sec: 60,
      use_llm: true,
      mode: "aqua_draws",
      hint_l2_ratio: 0.35,
      hint_l3_ratio: 0.7,
      default_theme: "",
    },
    turtle_soup: {
      use_llm: true,
      default_genre: "",
      max_questions: 20,
      auto_hint_every_n_questions: 5,
    },
  };
}

function makeScene(layout: "chat" | "karaoke" | "game", title: string): SceneData {
  return {
    width: 1920,
    height: 1080,
    title,
    background: layout === "game" ? "transparent" : "aqua_journal",
    items: [
      {
        id: "avatar",
        kind: "avatar",
        x: layout === "game" ? 1520 : 120,
        y: layout === "game" ? 632 : 108,
        width: layout === "game" ? 360 : 1040,
        height: layout === "game" ? 360 : 780,
        z: 2,
        visible: true,
        locked: false,
        text: "",
      },
      {
        id: "title",
        kind: "title",
        x: 40,
        y: 30,
        width: 500,
        height: 90,
        z: 1,
        visible: true,
        locked: false,
        text: "",
      },
    ],
  };
}

describe("LiveInteractionPage & Dual-Layout LiveScenePage", () => {
  beforeEach(() => {
    clearDirtyRegistry();
  });

  afterEach(() => {
    clearDirtyRegistry();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("manages rundown presets, 6-game pool toggles, chat opening settings, segment CRUD, and PUT /api/v1/live/rundown", async () => {
    const writes: Array<{ url: string; method: string; body: unknown }> = [];
    const rundownPayload = buildBaseRundown();

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method || "GET";
        const body = init?.body ? JSON.parse(String(init.body)) : undefined;
        if (method !== "GET") writes.push({ url, method, body });

        if (url.endsWith("/api/v1/live/rundown") && method === "GET") {
          return Response.json(rundownPayload);
        }
        if (url.endsWith("/api/v1/live/rundown") && method === "PUT") {
          return Response.json({ ...rundownPayload, plan: body });
        }
        if (url.endsWith("/api/v1/live/interactive-rules")) return Response.json(buildBaseRules());
        if (url.endsWith("/api/v1/live/schedules")) return Response.json([]);
        if (url.endsWith("/api/v1/live/fine-settings")) return Response.json(buildFineSettings());
        if (url.endsWith("/api/v1/live/games/status")) {
          return Response.json({ active_game_id: "stardew_valley", owner: "studio", active_status: { display_name: "星露谷物语" } });
        }
        if (url.endsWith("/api/v1/live/games/device/stardew")) {
          return Response.json({ configured: false, online: false, state: null });
        }
        return Response.json({});
      })
    );

    const onFeedback = vi.fn();
    render(<LiveInteractionPage visible onFeedback={onFeedback} />);

    // Clean link to Broadcast Console + duplicated show trigger buttons removed
    expect(document.getElementById("goto-live-desk-link")?.textContent).toContain("前往导播台实时控场");
    expect(document.getElementById("dg-start-btn")).toBeNull();
    expect(document.getElementById("ts-start-btn")).toBeNull();
    expect(document.getElementById("rr-start-debate-btn")).toBeNull();
    expect(document.getElementById("cold-trigger-btn")).toBeNull();

    // Wait for rundown presets & 6 game pool toggles
    await waitFor(() => {
      expect(document.querySelectorAll("[data-game-pool-toggle]").length).toBe(6);
    });
    expect(document.getElementById("rundown-chat-entry-card")?.textContent).toContain("开播入口与投票触发设置");
    expect(document.getElementById("rundown-chat-entry-card")?.textContent).not.toContain("Chat 入口");
    expect(document.getElementById("rundown-segments-card")?.textContent).toContain("直播画面布局模式");
    expect(document.getElementById("rundown-segments-card")?.textContent).not.toContain("(karaoke)");

    // Apply preset "纯LLM轻综艺夜场"
    fireEvent.change(document.getElementById("rundown-preset-select") as HTMLSelectElement, {
      target: { value: "late_night_llm" },
    });
    fireEvent.click(document.getElementById("rundown-apply-preset-btn") as HTMLButtonElement);
    expect((document.getElementById("rundown-plan-name") as HTMLInputElement).value).toBe(
      "纯LLM轻综艺夜场"
    );
    expect(hasAnyUnsavedChanges()).toBe(true);

    // Toggle stardew_valley into the enabled_games pool
    const stardewToggle = document.querySelector(
      '[data-game-pool-toggle="stardew_valley"]'
    ) as HTMLInputElement;
    expect(stardewToggle.checked).toBe(false);
    fireEvent.click(stardewToggle);
    expect(stardewToggle.checked).toBe(true);

    // Edit & save custom short/flexible durations (1m opening chat, 2m segment, 10m extend chat, 30m default game)
    fireEvent.change(document.getElementById("rundown-opening-mode") as HTMLSelectElement, {
      target: { value: "direct_rundown" },
    });
    fireEvent.change(document.getElementById("rundown-opening-minutes") as HTMLInputElement, {
      target: { value: "1" },
    });
    fireEvent.change(document.getElementById("rundown-extend-chat-minutes") as HTMLInputElement, {
      target: { value: "10" },
    });
    fireEvent.change(document.getElementById("rundown-default-game-minutes") as HTMLInputElement, {
      target: { value: "30" },
    });
    fireEvent.change(document.getElementById("rundown-min-votes") as HTMLInputElement, {
      target: { value: "0" },
    });
    fireEvent.change(document.getElementById("rundown-hot-threshold") as HTMLInputElement, {
      target: { value: "18" },
    });

    // Add a new segment, move up, edit title & kind to draw_and_guess, edit segment duration (2m) & fine duration
    const beforeSegCount = document.querySelectorAll("[data-rundown-segment]").length;
    fireEvent.click(document.getElementById("rundown-add-segment-btn") as HTMLButtonElement);
    const segCards = document.querySelectorAll("[data-rundown-segment]");
    expect(segCards.length).toBe(beforeSegCount + 1);
    const newSegId = segCards[segCards.length - 1].getAttribute("data-rundown-segment") as string;

    fireEvent.click(
      document.querySelector(`[data-segment-up="${newSegId}"]`) as HTMLButtonElement
    );
    fireEvent.change(
      document.querySelector(`[data-segment-title="${newSegId}"]`) as HTMLInputElement,
      { target: { value: "加赛你画我猜" } }
    );
    fireEvent.change(
      document.querySelector(`[data-segment-kind="${newSegId}"]`) as HTMLSelectElement,
      { target: { value: "draw_and_guess" } }
    );
    fireEvent.change(
      document.querySelector(`[data-segment-duration="${newSegId}"]`) as HTMLInputElement,
      { target: { value: "2" } }
    );
    fireEvent.change(
      document.querySelector(`[data-segment-dg-duration="${newSegId}"]`) as HTMLInputElement,
      { target: { value: "90" } }
    );

    // Save rundown via PUT /api/v1/live/rundown
    fireEvent.click(document.getElementById("rundown-save-btn") as HTMLButtonElement);
    await waitFor(() => {
      expect(document.getElementById("rundown-save-state")?.textContent).toBe("节目单与投票配置已保存。");
    });

    const putReq = writes.find((w) => w.url.endsWith("/api/v1/live/rundown") && w.method === "PUT");
    expect(putReq).toBeDefined();
    const savedBody = putReq?.body as RundownStatusResponse["plan"];
    expect(savedBody.enabled_games).toContain("stardew_valley");
    expect(savedBody.chat_entry.opening_mode).toBe("direct_rundown");
    expect(savedBody.chat_entry.opening_chat_minutes).toBe(1);
    expect(savedBody.chat_entry.extend_chat_minutes).toBe(10);
    expect(savedBody.chat_entry.default_game_duration_minutes).toBe(30);
    expect(savedBody.chat_entry.min_votes).toBe(0);
    expect(savedBody.chat_entry.chat_hot_threshold_per_2m).toBe(18);
    expect(
      savedBody.segments.some(
        (s) =>
          s.id === newSegId &&
          s.title === "加赛你画我猜" &&
          s.kind === "draw_and_guess" &&
          s.duration_minutes === 2 &&
          s.obs_layout === "game" &&
          s.settings.round_duration_sec === 90
      )
    ).toBe(true);
    expect(hasAnyUnsavedChanges()).toBe(false);
  });

  it("handles schedules CRUD (duration, once_window, daily_window) and fine-settings save", async () => {
    const writes: Array<{ url: string; method: string; body: unknown }> = [];
    let schedules: LiveScheduleItem[] = [
      {
        id: "sched-1",
        kind: "duration",
        label: "日常晚场",
        enabled: true,
        duration_minutes: 60,
        max_overtime_minutes: 120,
      },
    ];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method || "GET";
        const body = init?.body ? JSON.parse(String(init.body)) : undefined;
        if (method !== "GET") writes.push({ url, method, body });

        if (url.endsWith("/api/v1/live/rundown")) return Response.json(buildBaseRundown());
        if (url.endsWith("/api/v1/live/interactive-rules")) return Response.json(buildBaseRules());
        if (url.endsWith("/api/v1/live/fine-settings") && method === "GET") {
          return Response.json(buildFineSettings());
        }
        if (url.endsWith("/api/v1/live/fine-settings") && method === "PUT") {
          return Response.json(body);
        }
        if (url.endsWith("/api/v1/live/schedules") && method === "GET") {
          return Response.json({ schedules });
        }
        if (url.endsWith("/api/v1/live/schedules") && method === "POST") {
          const created: LiveScheduleItem = {
            id: `sched-${schedules.length + 1}`,
            enabled: true,
            ...(body as Omit<LiveScheduleItem, "id">),
          };
          schedules = [...schedules, created];
          return Response.json({ schedule: created });
        }
        if (url.endsWith("/api/v1/live/schedules/sched-1") && method === "PATCH") {
          schedules = schedules.map((s) =>
            s.id === "sched-1" ? { ...s, enabled: Boolean((body as { enabled: boolean }).enabled) } : s
          );
          return Response.json({ ok: true });
        }
        if (url.endsWith("/api/v1/live/schedules/sched-1") && method === "DELETE") {
          schedules = schedules.filter((s) => s.id !== "sched-1");
          return Response.json({ deleted: "sched-1" });
        }
        if (url.endsWith("/api/v1/live/games/status")) {
          return Response.json({ active_game_id: "stardew_valley", owner: "studio" });
        }
        if (url.endsWith("/api/v1/live/games/device/stardew")) {
          return Response.json({ configured: false, online: false, state: null });
        }
        return Response.json({});
      })
    );

    render(<LiveInteractionPage visible />);

    // Switch to 排班与加班参数 sub-tab
    fireEvent.click(document.getElementById("interaction-tab-schedules") as HTMLButtonElement);

    await waitFor(() => {
      expect(document.getElementById("schedules-count-badge")?.textContent).toBe("1 条排班");
    });

    // Toggle & delete existing schedule
    fireEvent.click(document.querySelector('[data-schedule-toggle="sched-1"]') as HTMLButtonElement);
    await waitFor(() => {
      expect(
        writes.some((w) => w.url.endsWith("/api/v1/live/schedules/sched-1") && w.method === "PATCH")
      ).toBe(true);
    });

    // Create once_window schedule
    fireEvent.change(document.getElementById("schedule-kind-select") as HTMLSelectElement, {
      target: { value: "once_window" },
    });
    fireEvent.change(document.getElementById("schedule-label-input") as HTMLInputElement, {
      target: { value: "周末特别回" },
    });
    fireEvent.change(document.getElementById("schedule-once-start-input") as HTMLInputElement, {
      target: { value: "2026-12-01 20:00" },
    });
    fireEvent.change(document.getElementById("schedule-once-end-input") as HTMLInputElement, {
      target: { value: "2026-12-01 22:30" },
    });
    fireEvent.submit(document.getElementById("live-schedule-form") as HTMLFormElement);

    await waitFor(() => {
      expect(document.getElementById("schedules-count-badge")?.textContent).toBe("2 条排班");
    });

    // Create daily_window schedule with weekday toggle
    fireEvent.change(document.getElementById("schedule-kind-select") as HTMLSelectElement, {
      target: { value: "daily_window" },
    });
    fireEvent.click(document.querySelector('[data-schedule-weekday="5"]') as HTMLInputElement);
    fireEvent.submit(document.getElementById("live-schedule-form") as HTMLFormElement);

    await waitFor(() => {
      expect(document.getElementById("schedules-count-badge")?.textContent).toBe("3 条排班");
    });
    const dailyCreate = writes.filter(
      (w) => w.url.endsWith("/api/v1/live/schedules") && w.method === "POST"
    )[1];
    expect((dailyCreate.body as { weekdays: number[] }).weekdays).toContain(5);

    // Delete sched-1
    fireEvent.click(document.querySelector('[data-schedule-delete="sched-1"]') as HTMLButtonElement);
    await waitFor(() => {
      expect(document.getElementById("schedules-count-badge")?.textContent).toBe("2 条排班");
    });

    // Edit & save fine-settings
    fireEvent.change(document.getElementById("fine-cd-t1-delay") as HTMLInputElement, {
      target: { value: "75" },
    });
    fireEvent.change(document.getElementById("fine-ot-gift-mult") as HTMLInputElement, {
      target: { value: "2.5" },
    });
    fireEvent.change(document.getElementById("fine-dg-l2-ratio") as HTMLInputElement, {
      target: { value: "0.4" },
    });
    fireEvent.change(document.getElementById("fine-ts-max-q") as HTMLInputElement, {
      target: { value: "25" },
    });
    fireEvent.change(document.getElementById("fine-ts-auto-hint") as HTMLInputElement, {
      target: { value: "4" },
    });
    expect(hasAnyUnsavedChanges()).toBe(true);

    fireEvent.submit(document.getElementById("fine-settings-form") as HTMLFormElement);
    await waitFor(() => {
      expect(document.getElementById("fine-settings-state")?.textContent).toBe("冷场与加班精调参数已保存。");
    });

    const finePut = writes.find((w) => w.url.endsWith("/api/v1/live/fine-settings") && w.method === "PUT");
    expect(finePut?.body).toMatchObject({
      cold_director: expect.objectContaining({ tier1_delay_sec: 75 }),
      overtime: expect.objectContaining({ gift_coin_multiplier: 2.5 }),
      draw_and_guess: expect.objectContaining({ hint_l2_ratio: 0.4 }),
      turtle_soup: expect.objectContaining({ max_questions: 25, auto_hint_every_n_questions: 4 }),
    });
    expect(hasAnyUnsavedChanges()).toBe(false);
  });

  it("preserves zero thresholds, protects unsaved rules from refresh, and drops stale rule loads", async () => {
    const writes: Array<{ url: string; body: unknown }> = [];
    let resolveRulesFirst: ((res: Response) => void) | null = null;
    let rulesCallCount = 0;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method || "GET";
        if (url.endsWith("/api/v1/live/interactive-rules") && method === "GET") {
          rulesCallCount += 1;
          if (rulesCallCount === 1) {
            return new Promise<Response>((resolve) => {
              resolveRulesFirst = resolve;
            });
          }
          return Response.json(buildBaseRules());
        }
        if (url.endsWith("/api/v1/live/interactive-rules") && method === "PUT") {
          const parsed = JSON.parse(String(init?.body || "{}"));
          writes.push({ url, body: parsed });
          return Response.json(parsed);
        }
        if (url.endsWith("/api/v1/live/rundown")) return Response.json(buildBaseRundown());
        if (url.endsWith("/api/v1/live/schedules")) return Response.json([]);
        if (url.endsWith("/api/v1/live/fine-settings")) return Response.json(buildFineSettings());
        if (url.endsWith("/api/v1/live/games/status")) {
          return Response.json({
            active_game_id: "stardew_valley",
            owner: "studio",
            active_status: { display_name: "星露谷物语", summary: "农场中", current_activity: "浇水" },
          });
        }
        if (url.endsWith("/api/v1/live/games/device/stardew")) {
          return Response.json({ configured: false, online: false, state: null });
        }
        return Response.json({});
      })
    );

    const { rerender } = render(<LiveInteractionPage visible initialTab="rules" />);

    // Trigger a newer rules fetch before the first slow GET resolves
    rerender(<LiveInteractionPage visible={false} initialTab="rules" />);
    rerender(<LiveInteractionPage visible initialTab="rules" />);

    const dgCoinInput = document.getElementById("rule-dg-coin") as HTMLInputElement;
    await waitFor(() => {
      expect(dgCoinInput.value).toBe("0");
    });

    // Resolve the stale first GET with a different min_coin — must be ignored
    await act(async () => {
      resolveRulesFirst?.(
        Response.json(
          buildBaseRules({
            draw_and_guess: {
              enabled: true,
              trigger_mode: "gift_only",
              min_coin: 99,
              round_duration_sec: 60,
              gift_names: [],
            },
          })
        )
      );
    });
    expect(dgCoinInput.value).toBe("0");

    // User modifies input -> dirty flag guards against re-fetch overwrites
    fireEvent.change(dgCoinInput, { target: { value: "9" } });
    expect(hasAnyUnsavedChanges()).toBe(true);

    rerender(<LiveInteractionPage visible={false} initialTab="rules" />);
    rerender(<LiveInteractionPage visible initialTab="rules" />);
    await waitFor(() => {
      expect(rulesCallCount).toBeGreaterThanOrEqual(3);
    });
    expect(dgCoinInput.value).toBe("9");

    // Reset to "0" and save -> preserves 0 and game_livestream, clears dirty
    fireEvent.change(dgCoinInput, { target: { value: "0" } });
    fireEvent.submit(document.getElementById("interactive-rules-form") as HTMLFormElement);

    await waitFor(() => {
      expect(document.getElementById("interactive-rules-state")?.textContent).toBe("互动规则已保存。");
    });

    expect(writes[0]?.url).toBe("/api/v1/live/interactive-rules");
    expect(
      (writes[0]?.body as { draw_and_guess: { min_coin: number } }).draw_and_guess.min_coin
    ).toBe(0);
    expect((writes[0]?.body as { game_livestream: { active_game: string } }).game_livestream.active_game).toBe(
      "stardew_valley"
    );
    expect(hasAnyUnsavedChanges()).toBe(false);
  });

  it("handles game switch, control, step, and Stardew device receipt polling on games sub-tab", async () => {
    const calls: Array<{ url: string; method: string; body?: unknown }> = [];
    let currentOwner = "studio";
    let currentGame = "stardew_valley";
    let receiptPolls = 0;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method || "GET";
        const body = init?.body ? JSON.parse(String(init.body)) : undefined;
        calls.push({ url, method, body });

        if (url.endsWith("/api/v1/live/rundown")) return Response.json(buildBaseRundown());
        if (url.endsWith("/api/v1/live/schedules")) return Response.json([]);
        if (url.endsWith("/api/v1/live/fine-settings")) return Response.json(buildFineSettings());
        if (url.endsWith("/api/v1/live/interactive-rules")) return Response.json(buildBaseRules());
        if (url.endsWith("/api/v1/live/games/status")) {
          return Response.json({
            active_game_id: currentGame,
            owner: currentOwner,
            active_status: {
              display_name: currentGame === "pvz" ? "植物大战僵尸" : "星露谷物语",
              summary: currentGame === "pvz" ? "草坪防线" : "农场第5天",
              current_activity: "待命",
            },
          });
        }
        if (url.endsWith("/api/v1/live/games/switch") && method === "POST") {
          currentGame = (body as { game_id: string }).game_id;
          return Response.json({ spoken_text: "已切换至植物大战僵尸" });
        }
        if (url.endsWith("/api/v1/live/games/control") && method === "POST") {
          currentOwner = (body as { owner: string }).owner;
          return Response.json({
            active_game_id: currentGame,
            owner: currentOwner,
            active_status: { display_name: "植物大战僵尸", summary: "草坪防线", current_activity: "待命" },
          });
        }
        if (url.endsWith("/api/v1/live/games/step") && method === "POST") {
          return Response.json({ message: "推进了1回合" });
        }
        if (url.endsWith("/api/v1/live/games/action") && method === "POST") {
          return Response.json({ message: "已种植向日葵" });
        }
        if (url.endsWith("/api/v1/live/games/device/stardew")) {
          return Response.json({
            configured: true,
            online: true,
            state: {
              session: "11111111-1111-1111-1111-111111111111",
              epoch: 3,
              owner: "studio",
              can_act: true,
              farm: {
                save: "测试农场",
                location: "农场",
                x: 12,
                y: 8,
                season: "春",
                day: 5,
                time: "09:00",
                stamina: 90,
                money: 500,
                slot: 0,
                inventory: [{ item: "防风草种子" }],
                front: { key: "13,8" },
              },
            },
          });
        }
        if (url.endsWith("/api/v1/live/games/device/stardew/actions") && method === "POST") {
          return Response.json({ status: "pending" });
        }
        if (url.includes("/api/v1/live/games/device/stardew/actions/11111111-1111-1111-1111-111111111111/")) {
          receiptPolls += 1;
          return Response.json({ status: receiptPolls >= 2 ? "succeeded" : "pending" });
        }
        return Response.json({});
      })
    );

    render(<LiveInteractionPage visible onFeedback={vi.fn()} />);

    // Click games sub-tab
    fireEvent.click(document.getElementById("interaction-tab-games") as HTMLButtonElement);
    expect(document.getElementById("live-game-panel")).not.toBeNull();

    await waitFor(() => {
      expect(document.getElementById("live-game-name")?.textContent).toBe("星露谷物语");
      expect(document.getElementById("device-state")?.textContent).toContain("测试农场");
    });

    fireEvent.click(screen.getByRole("button", { name: "切到《植物大战僵尸》" }));
    await waitFor(() => {
      expect(document.getElementById("live-game-name")?.textContent).toBe("植物大战僵尸");
    });

    fireEvent.click(screen.getByRole("button", { name: "🌻 种向日葵" }));
    await waitFor(() => {
      expect(calls.some((c) => c.url.endsWith("/api/v1/live/games/action"))).toBe(true);
    });

    fireEvent.click(screen.getByRole("button", { name: "推进一回合" }));
    await waitFor(() => {
      expect(calls.some((c) => c.url.endsWith("/api/v1/live/games/step"))).toBe(true);
    });

    fireEvent.click(document.getElementById("game-control") as HTMLButtonElement);
    await waitFor(() => {
      expect(document.getElementById("game-control")?.textContent).toBe("交回游戏控制");
    });

    const tillBtn = document.querySelector('[data-device-action="till_front"]') as HTMLButtonElement;
    expect(tillBtn.disabled).toBe(false);
    fireEvent.click(tillBtn);

    await waitFor(
      () => {
        expect(document.getElementById("device-result")?.textContent).toBe("游戏已确认。");
      },
      { timeout: 2000 }
    );

    const submitCall = calls.find((c) => c.url.endsWith("/api/v1/live/games/device/stardew/actions"));
    expect(submitCall?.body).toMatchObject({
      session: "11111111-1111-1111-1111-111111111111",
      epoch: 3,
      action: "till_front",
      target: "13,8",
      item: "防风草种子",
    });
  });

  it("supports dual OBS layout editing (chat vs game), transparent checkerboard preview, and layout-scoped reset/save in LiveScenePage", async () => {
    const requests: Array<{ url: string; method: string; body?: unknown }> = [];
    const profiles: Record<"chat" | "karaoke" | "game", SceneData> = {
      chat: makeScene("chat", "深海闲聊主舞台"),
      karaoke: makeScene("karaoke", "点歌听歌会"),
      game: makeScene("game", "游戏 PiP 透明层"),
    };

    vi.stubGlobal("confirm", vi.fn(() => true));
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method || "GET";
        const body = init?.body ? JSON.parse(String(init.body)) : undefined;
        requests.push({ url, method, body });

        if (url.endsWith("/api/v1/live/view")) {
          const view: LiveViewData = {
            scene: profiles.chat,
            queue: [],
            events: [],
            character: { id: "aqua", version: 1, name: "Aqua" },
            state: "live",
          };
          return Response.json(view);
        }
        if (url.endsWith("/api/v1/system/status")) {
          return Response.json({ character: { voice_profile: "aqua_v1" } });
        }
        if (url.endsWith("/api/v1/live/scene/profiles")) {
          return Response.json({
            active_layout: "chat",
            layout_locked: true,
            profiles,
            defaults: profiles,
          });
        }
        if (url.includes("/api/v1/live/scene/default") && method === "GET") {
          const layout = url.includes("layout=game") ? "game" : "chat";
          return Response.json(makeScene(layout, layout === "game" ? "默认游戏布局" : "默认闲聊布局"));
        }
        if (url.includes("/api/v1/live/scene") && method === "PUT") {
          const layout = url.includes("layout=game") ? "game" : "chat";
          profiles[layout] = body as SceneData;
          return Response.json(body);
        }
        return Response.json({});
      })
    );

    const onFeedback = vi.fn();
    render(<LiveScenePage visible onFeedback={onFeedback} />);

    // Initial load shows chat profile + locked badge
    await waitFor(() => {
      expect((document.getElementById("scene-title") as HTMLInputElement).value).toBe("深海闲聊主舞台");
      expect(document.getElementById("scene-layout-locked-badge")?.textContent).toContain("已手动锁定");
    });

    // Switch to karaoke profile -> loads aqua_journal karaoke layout
    fireEvent.click(document.querySelector('[data-scene-profile="karaoke"]') as HTMLButtonElement);
    await waitFor(() => {
      expect((document.getElementById("scene-title") as HTMLInputElement).value).toBe("点歌听歌会");
    });

    // Switch to game profile -> loads transparent PiP layout & shows checkerboard preview
    fireEvent.click(document.querySelector('[data-scene-profile="game"]') as HTMLButtonElement);
    await waitFor(() => {
      expect((document.getElementById("scene-title") as HTMLInputElement).value).toBe("游戏 PiP 透明层");
    });
    expect(document.querySelector('[data-scene-background="transparent"]')).not.toBeNull();
    expect(document.querySelector('[data-transparent-preview="true"]')).not.toBeNull();

    // Reset default for game layout -> fetches ?layout=game
    fireEvent.click(document.getElementById("reset-layout") as HTMLButtonElement);
    await waitFor(() => {
      expect((document.getElementById("scene-title") as HTMLInputElement).value).toBe("默认游戏布局");
    });
    expect(
      requests.some((r) => r.url.includes("/api/v1/live/scene/default?layout=game") && r.method === "GET")
    ).toBe(true);

    // Edit & save game layout -> writes PUT /api/v1/live/scene?layout=game
    fireEvent.change(document.getElementById("scene-title") as HTMLInputElement, {
      target: { value: "我的游戏布局" },
    });
    fireEvent.click(document.getElementById("save-layout") as HTMLButtonElement);
    await waitFor(() => {
      expect(document.getElementById("save-state")?.textContent).toBe("布局已保存");
    });
    const saveReq = requests.find(
      (r) => r.url.includes("/api/v1/live/scene?layout=game") && r.method === "PUT"
    );
    expect(saveReq).toBeDefined();
    expect((saveReq?.body as SceneData).title).toBe("我的游戏布局");
    expect((saveReq?.body as SceneData).background).toBe("transparent");
  });

  it("keeps deterministic game selection even when an earlier karaoke profile fetch resolves out of order", async () => {
    const profiles: Record<"chat" | "karaoke" | "game", SceneData> = {
      chat: makeScene("chat", "闲聊舞台"),
      karaoke: makeScene("karaoke", "歌回点歌舞台"),
      game: makeScene("game", "游戏 PiP 透明舞台"),
    };

    const delayed = { resolve: null as ((res: Response) => void) | null };
    let profileFetchCount = 0;

    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/api/v1/live/view")) {
          return Promise.resolve(
            Response.json({
              scene: profiles.chat,
              queue: [],
              events: [],
              character: { id: "aqua", version: 1, name: "Aqua" },
              state: "live",
            } satisfies LiveViewData)
          );
        }
        if (url.endsWith("/api/v1/system/status")) {
          return Promise.resolve(Response.json({ character: { voice_profile: "aqua_v1" } }));
        }
        if (url.endsWith("/api/v1/live/scene/profiles")) {
          profileFetchCount += 1;
          if (profileFetchCount === 2) {
            return new Promise<Response>((resolve) => {
              delayed.resolve = resolve;
            });
          }
          return Promise.resolve(
            Response.json({
              active_layout: "chat",
              layout_locked: false,
              profiles,
              defaults: profiles,
            })
          );
        }
        return Promise.resolve(Response.json({}));
      })
    );

    render(<LiveScenePage visible onFeedback={vi.fn()} />);

    await waitFor(() => {
      expect((document.getElementById("scene-title") as HTMLInputElement).value).toBe("闲聊舞台");
    });

    // Click karaoke (its /profiles refresh stays pending), then immediately click game
    fireEvent.click(document.querySelector('[data-scene-profile="karaoke"]') as HTMLButtonElement);
    fireEvent.click(document.querySelector('[data-scene-profile="game"]') as HTMLButtonElement);

    await waitFor(() => {
      expect((document.getElementById("scene-title") as HTMLInputElement).value).toBe("游戏 PiP 透明舞台");
      expect(document.querySelector('[data-selected-layout="game"]')).not.toBeNull();
      expect(document.body.textContent).toContain("场景编排（游戏 PiP）");
    });

    // Now the stale karaoke fetch finally resolves — must NOT overwrite game selection or scene!
    delayed.resolve?.(
      Response.json({
        active_layout: "chat",
        layout_locked: false,
        profiles,
        defaults: profiles,
      })
    );

    await waitFor(() => {
      expect((document.getElementById("scene-title") as HTMLInputElement).value).toBe("游戏 PiP 透明舞台");
      expect(document.querySelector('[data-selected-layout="game"]')).not.toBeNull();
      expect(document.body.textContent).toContain("场景编排（游戏 PiP）");
    });
  });

  it("manages plugin combination & 2-layer mutex validation, gift semantics catalog editor, wind_down_timeout_minutes, and dynamic plugin actions", async () => {
    const writes: Array<{ url: string; method: string; body?: unknown }> = [];
    let pluginConfig = {
      enabled_plugins: ["draw_and_guess", "ambient_chat"],
      active_slot_plugins: { stage_activity: "draw_and_guess" },
      rotation_enabled: false,
      rotation_pool: [] as string[],
      rotation_trigger: "manual",
      rotation_interval_minutes: 20,
      plugin_settings: {},
    };
    const pluginsList = [
      {
        manifest: {
          id: "draw_and_guess",
          name: "你画我猜 2.0",
          description: "主播作画观众猜",
          category: "show",
          default_layout: "game",
          exclusive_slots: ["stage_activity"],
          conflicts_with: [],
          config_mutex_groups: [],
          requires: [],
          can_rotate: true,
          graceful_boundary: "round_end",
          actions: [{ name: "start_round", label: "开始新一轮", allowed_in_gift: true }],
        },
        active: true,
        enabled: true,
        has_active_task: false,
        active_task_summary: null,
        status_summary: {},
      },
      {
        manifest: {
          id: "chinese_chess",
          name: "中国象棋",
          description: "双人对弈象棋插件",
          category: "game",
          default_layout: "game",
          exclusive_slots: ["stage_activity"],
          conflicts_with: ["stardew_valley"],
          config_mutex_groups: ["board_games"],
          requires: [],
          can_rotate: true,
          graceful_boundary: "round_end",
          actions: [
            { name: "move_piece", label: "♟️ 走棋一步", allowed_in_gift: true },
            { name: "resign", label: "🏳️ 认输", allowed_in_gift: false },
          ],
        },
        active: false,
        enabled: false,
        has_active_task: false,
        active_task_summary: null,
        status_summary: {},
      },
      {
        manifest: {
          id: "stardew_valley",
          name: "星露谷物语",
          description: "农场模拟联动",
          category: "game",
          default_layout: "game",
          exclusive_slots: ["stage_activity"],
          conflicts_with: ["chinese_chess"],
          config_mutex_groups: ["board_games"],
          requires: [],
          can_rotate: false,
          graceful_boundary: "step_end",
          actions: [{ name: "water_crops", label: "💧 浇水", allowed_in_gift: true }],
        },
        active: false,
        enabled: false,
        has_active_task: false,
        active_task_summary: null,
        status_summary: {},
      },
      {
        manifest: {
          id: "ambient_chat",
          name: "常规聊天",
          description: "直播间自由聊天",
          category: "capability",
          default_layout: "chat",
          exclusive_slots: ["none"],
          conflicts_with: [],
          config_mutex_groups: [],
          requires: [],
          can_rotate: false,
          graceful_boundary: "immediate",
          actions: [],
        },
        active: true,
        enabled: true,
        has_active_task: false,
        active_task_summary: null,
        status_summary: {},
      },
    ];
    let giftCatalog = {
      rules: [
        {
          id: "rule_ot",
          label: "加班能量投喂",
          gift_names: ["小心心", "花束"],
          min_coin: 10,
          meaning: "鼓励继续直播",
          effect_kind: "overtime_energy",
          target_plugin: null,
          effect_action: null,
          enabled: true,
          priority: 20,
        },
      ],
      unmatched_default_meaning: "普通观众支持",
      plugin_defaults: [],
    };
    let liveOptions = {
      timezone: "Asia/Shanghai",
      web_fetch: false,
      weather: null,
      idle: false,
      idle_text: "",
      wind_down_timeout_minutes: 0,
    };

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method || "GET";
        const body = init?.body ? JSON.parse(String(init.body)) : undefined;
        if (method !== "GET") writes.push({ url, method, body });

        if (url.endsWith("/api/v1/live/rundown")) return Response.json(buildBaseRundown());
        if (url.endsWith("/api/v1/live/schedules")) return Response.json([]);
        if (url.endsWith("/api/v1/live/fine-settings")) return Response.json(buildFineSettings());
        if (url.endsWith("/api/v1/live/interactive-rules")) return Response.json(buildBaseRules());
        if (url.endsWith("/api/v1/live/options") && method === "GET") {
          return Response.json(liveOptions);
        }
        if (url.endsWith("/api/v1/live/options") && method === "PUT") {
          liveOptions = { ...liveOptions, ...(body as typeof liveOptions) };
          return Response.json(liveOptions);
        }
        if (url.endsWith("/api/v1/live/plugins") && method === "GET") {
          return Response.json({
            plugins: pluginsList,
            config: pluginConfig,
            validation: { ok: true, conflicts: [], warnings: [] },
          });
        }
        if (url.endsWith("/api/v1/live/plugins/validate") && method === "POST") {
          const cfg = body as typeof pluginConfig;
          const hasConflict =
            cfg.enabled_plugins.includes("chinese_chess") &&
            cfg.enabled_plugins.includes("stardew_valley");
          return Response.json(
            hasConflict
              ? {
                  ok: false,
                  conflicts: [
                    {
                      kind: "conflicts_with",
                      plugins: ["chinese_chess", "stardew_valley"],
                      slot_or_group: "board_games",
                      message: "中国象棋与星露谷物语不可同时启用",
                    },
                  ],
                  warnings: ["存在未激活的冲突插件"],
                }
              : {
                  ok: true,
                  conflicts: [],
                  warnings: cfg.rotation_enabled ? ["已启用多插件轮换"] : [],
                }
          );
        }
        if (url.includes("/api/v1/live/plugins/config") && method === "PUT") {
          pluginConfig = body as typeof pluginConfig;
          return Response.json({
            plugins: pluginsList,
            config: pluginConfig,
            validation: { ok: true, conflicts: [], warnings: [] },
          });
        }
        if (url.endsWith("/api/v1/live/plugins/chinese_chess/activate") && method === "POST") {
          pluginsList.forEach((p) => {
            if (p.manifest.exclusive_slots.includes("stage_activity")) {
              p.active = p.manifest.id === "chinese_chess";
            }
          });
          return Response.json({ ok: true });
        }
        if (url.endsWith("/api/v1/live/plugins/chinese_chess/action") && method === "POST") {
          return Response.json({ spoken_text: "马走日，先手出击！" });
        }
        if (url.endsWith("/api/v1/live/gifts/catalog") && method === "GET") {
          return Response.json(giftCatalog);
        }
        if (url.endsWith("/api/v1/live/gifts/catalog") && method === "PUT") {
          giftCatalog = { ...giftCatalog, ...(body as typeof giftCatalog) };
          return Response.json(giftCatalog);
        }
        if (url.endsWith("/api/v1/live/games/status")) {
          return Response.json({
            active_game_id: "chinese_chess",
            owner: "studio",
            active_status: { display_name: "中国象棋", summary: "对弈准备中" },
          });
        }
        if (url.endsWith("/api/v1/live/games/device/stardew")) {
          return Response.json({ configured: false, online: false, state: null });
        }
        return Response.json({});
      })
    );

    render(<LiveInteractionPage visible initialTab="plugins" onFeedback={vi.fn()} />);

    // 1. Plugins loaded & conflict validation displayed when enabling conflicting plugins
    await waitFor(() => {
      expect(document.querySelector('[data-plugin-card="chinese_chess"]')).not.toBeNull();
    });
    fireEvent.click(document.querySelector('[data-plugin-toggle="chinese_chess"]') as HTMLInputElement);
    fireEvent.click(document.querySelector('[data-plugin-toggle="stardew_valley"]') as HTMLInputElement);

    await waitFor(() => {
      const conflictsBox = document.querySelector("[data-plugin-conflicts]");
      expect(conflictsBox).not.toBeNull();
      expect(conflictsBox?.textContent).toContain("中国象棋与星露谷物语不可同时启用");
    });

    // Uncheck stardew_valley, enable rotation & save
    fireEvent.click(document.querySelector('[data-plugin-toggle="stardew_valley"]') as HTMLInputElement);
    fireEvent.click(document.getElementById("plugin-rotation-enabled") as HTMLInputElement);
    fireEvent.change(document.getElementById("plugin-rotation-trigger") as HTMLSelectElement, {
      target: { value: "round_end" },
    });
    fireEvent.click(document.getElementById("plugins-save-btn") as HTMLButtonElement);

    await waitFor(() => {
      expect(document.getElementById("plugins-save-state")?.textContent).toBe("插件组合配置已保存。");
    });
    const pluginPut = writes.find((w) => w.url.endsWith("/api/v1/live/plugins/config") && w.method === "PUT");
    expect(pluginPut?.body).toMatchObject({
      enabled_plugins: expect.arrayContaining(["draw_and_guess", "chinese_chess"]),
      rotation_enabled: true,
      rotation_trigger: "round_end",
    });

    // Activate chinese_chess
    fireEvent.click(document.querySelector('[data-plugin-activate="chinese_chess"]') as HTMLButtonElement);
    await waitFor(() => {
      expect(
        writes.some((w) => w.url.endsWith("/api/v1/live/plugins/chinese_chess/activate") && w.method === "POST")
      ).toBe(true);
    });

    // 2. Wind-down timeout in schedules tab
    fireEvent.click(document.getElementById("interaction-tab-schedules") as HTMLButtonElement);
    const wdInput = document.getElementById("schedule-wind-down-timeout") as HTMLInputElement;
    expect(wdInput.value).toBe("0");
    fireEvent.change(wdInput, { target: { value: "10" } });
    fireEvent.submit(document.getElementById("wind-down-options-form") as HTMLFormElement);
    await waitFor(() => {
      expect(document.getElementById("wind-down-timeout-state")?.textContent).toBe("下播收尾超时设置已保存。");
    });
    const optPut = writes.find((w) => w.url.endsWith("/api/v1/live/options") && w.method === "PUT");
    expect((optPut?.body as { wind_down_timeout_minutes: number }).wind_down_timeout_minutes).toBe(10);

    // 3. Gift semantics catalog editor in rules tab
    fireEvent.click(document.getElementById("interaction-tab-rules") as HTMLButtonElement);
    await waitFor(() => {
      expect(document.querySelector('[data-gift-rule="rule_ot"]')).not.toBeNull();
    });
    fireEvent.change(document.getElementById("gift-unmatched-meaning") as HTMLInputElement, {
      target: { value: "路过支持心意" },
    });
    fireEvent.click(document.getElementById("gift-rule-add-btn") as HTMLButtonElement);
    const ruleCards = document.querySelectorAll("[data-gift-rule]");
    expect(ruleCards).toHaveLength(2);
    const newRuleId = ruleCards[1].getAttribute("data-gift-rule") as string;
    fireEvent.change(document.querySelector(`[data-gift-rule-names="${newRuleId}"]`) as HTMLInputElement, {
      target: { value: "小花, 荧光棒" },
    });
    fireEvent.change(document.querySelector(`[data-gift-rule-effect="${newRuleId}"]`) as HTMLSelectElement, {
      target: { value: "plugin_action" },
    });
    fireEvent.change(document.querySelector(`[data-gift-rule-plugin="${newRuleId}"]`) as HTMLSelectElement, {
      target: { value: "chinese_chess" },
    });
    fireEvent.change(document.querySelector(`[data-gift-rule-action="${newRuleId}"]`) as HTMLSelectElement, {
      target: { value: "move_piece" },
    });
    fireEvent.change(document.querySelector(`[data-gift-rule-meaning="${newRuleId}"]`) as HTMLInputElement, {
      target: { value: "送小花触发象棋走棋" },
    });
    fireEvent.change(document.querySelector(`[data-gift-rule-label="${newRuleId}"]`) as HTMLInputElement, {
      target: { value: "rule_chess_move" },
    });
    fireEvent.click(document.getElementById("gift-catalog-save-btn") as HTMLButtonElement);
    await waitFor(() => {
      expect(document.getElementById("gift-catalog-state")?.textContent).toBe("礼物语义目录已保存。");
    });
    const giftPut = writes.find((w) => w.url.endsWith("/api/v1/live/gifts/catalog") && w.method === "PUT");
    expect(giftPut?.body).toMatchObject({
      unmatched_default_meaning: "路过支持心意",
      rules: expect.arrayContaining([
        expect.objectContaining({
          id: "rule_chess_move",
          meaning: "送小花触发象棋走棋",
          gift_names: ["小花", "荧光棒"],
          effect_kind: "plugin_action",
          target_plugin_id: "chinese_chess",
          action: "move_piece",
        }),
      ]),
    });

    // 4. Dynamic manifest.actions on games sub-tab
    fireEvent.click(document.getElementById("interaction-tab-games") as HTMLButtonElement);
    await waitFor(() => {
      expect(document.querySelector('[data-game-action="move_piece"]')).not.toBeNull();
    });
    fireEvent.click(document.querySelector('[data-game-action="move_piece"]') as HTMLButtonElement);
    await waitFor(() => {
      expect(
        writes.some(
          (w) =>
            w.url.endsWith("/api/v1/live/plugins/chinese_chess/action") &&
            (w.body as { action?: string })?.action === "move_piece"
        )
      ).toBe(true);
    });
  });
});
