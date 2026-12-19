import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatPage } from "@/features/chat/ChatPage";
import { ProvidersPanel } from "@/features/settings/ProvidersPanel";
import { AppSessionProvider, type AppSessionValue } from "@/shared/hooks/useAppSession";
import { characterDisplayStore } from "@/shared/hooks/useCharacterDisplay";
import { dispatchControlSync } from "@/shared/ui/SessionOverrideBanner";

function makeSession(overrides: Partial<AppSessionValue> = {}): AppSessionValue {
  return {
    authenticated: true,
    localAccess: true,
    wsConnected: true,
    status: {
      character: { id: "whale", version: 1, name: "Aqua" },
      context: { capacity_source: "model_card", verified: true },
    },
    settings: { omni: { model: "qwen3-omni" } },
    refreshStatus: async () => null,
    refreshSettings: async () => null,
    navigate: vi.fn(),
    logout: async () => {},
    onUnauthorized: vi.fn(),
    ...overrides,
  };
}

describe("Reasoning settings across workbench routes", () => {
  beforeEach(() => {
    characterDisplayStore.reset();
    characterDisplayStore.publish({ pets_enabled: false, avatar_enabled: false });
    vi.stubGlobal("matchMedia", () => ({
      matches: false,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }));
  });

  afterEach(() => {
    characterDisplayStore.reset();
    vi.unstubAllGlobals();
  });

  it("uses the same independent reasoning efforts in Chat and Settings, including external refresh and failed saves", async () => {
    const efforts = ["medium", "high", "xhigh"];
    let reasoning = { chat_effort: "high", subagent_effort: "high", efforts, available: true };
    let rejectSave = false;
    const updates: Array<Record<string, string>> = [];
    function json(value: unknown, status = 200) {
      return new Response(JSON.stringify(value), { status, headers: { "Content-Type": "application/json" } });
    }
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      if (path === "/api/v1/control/reasoning") {
        if (init?.method === "PATCH") {
          const patch = JSON.parse(String(init.body));
          updates.push(patch);
          if (rejectSave) return json({ message: "暂时无法保存" }, 503);
          reasoning = { ...reasoning, ...patch };
        }
        return json(reasoning);
      }
      if (path.endsWith("/events")) return json({}, 404);
      if (path.startsWith("/api/v1/agent/chat?")) return json({ turns: [], next_cursor: null });
      return json({});
    }));
    const session = makeSession({ settings: { omni: { model: "test", responses_model: "agent" } } });
    const { rerender } = render(<AppSessionProvider value={session}><ChatPage /></AppSessionProvider>);
    fireEvent.click(screen.getByLabelText("推理强度"));
    const chatSelect = () => screen.getByLabelText<HTMLSelectElement>("前台 Chat");
    const subagentSelect = () => screen.getByLabelText<HTMLSelectElement>("子代理 Subagents");
    await waitFor(() => expect(chatSelect()).toHaveValue("high"));
    expect(subagentSelect()).toHaveValue("high");
    expect(Array.from(chatSelect().options).map((option) => option.value)).toEqual(efforts);
    fireEvent.change(chatSelect(), { target: { value: "medium" } });
    await waitFor(() => expect(chatSelect()).toHaveValue("medium"));
    expect(subagentSelect()).toHaveValue("high");
    expect(updates).toEqual([{ chat_effort: "medium" }]);

    rerender(<AppSessionProvider value={session}><ProvidersPanel /></AppSessionProvider>);
    await waitFor(() => expect(chatSelect()).toHaveValue("medium"));
    const modelInput = screen.getByLabelText("前台模型别名");
    fireEvent.change(modelInput, { target: { value: "unsaved-model" } });
    fireEvent.change(subagentSelect(), { target: { value: "xhigh" } });
    await waitFor(() => expect(subagentSelect()).toHaveValue("xhigh"));
    expect(chatSelect()).toHaveValue("medium");
    expect(modelInput).toHaveValue("unsaved-model");
    expect(updates.at(-1)).toEqual({ subagent_effort: "xhigh" });

    rejectSave = true;
    fireEvent.change(chatSelect(), { target: { value: "high" } });
    await waitFor(() => expect(screen.getByText(/保存失败：暂时无法保存/)).toBeInTheDocument());
    expect(chatSelect()).toHaveValue("medium");
    expect(modelInput).toHaveValue("unsaved-model");
    rejectSave = false;
    reasoning = { ...reasoning, chat_effort: "high" };
    act(() => dispatchControlSync({ domains: ["system"], refresh: true }));
    await waitFor(() => expect(chatSelect()).toHaveValue("high"));
    expect(modelInput).toHaveValue("unsaved-model");

    rerender(<AppSessionProvider value={session}><ChatPage /></AppSessionProvider>);
    fireEvent.click(screen.getByLabelText("推理强度"));
    await waitFor(() => expect(chatSelect()).toHaveValue("high"));
    expect(subagentSelect()).toHaveValue("xhigh");
  });
});
