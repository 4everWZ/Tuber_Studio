import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AppSessionProvider, type AppSessionValue } from "@/shared/hooks/useAppSession";
import { characterDisplayStore } from "@/shared/hooks/useCharacterDisplay";
import { ChatPage } from "./ChatPage";
import { WorkbenchCompanion } from "./WorkbenchCompanion";
import { type AlwaysOnGoalItem } from "./types";

function sseResponse(frames: string[]): Response {
  const encoder = new TextEncoder();
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const frame of frames) {
        controller.enqueue(encoder.encode(frame));
      }
      controller.close();
    },
  });
  return new Response(stream, {
    status: 200,
    headers: { "Content-Type": "text/event-stream" },
  });
}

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

function installDialogPolyfill() {
  if (!HTMLDialogElement.prototype.showModal) {
    HTMLDialogElement.prototype.showModal = function showModal(this: HTMLDialogElement) {
      this.open = true;
    };
  }
  if (!HTMLDialogElement.prototype.close) {
    HTMLDialogElement.prototype.close = function close(this: HTMLDialogElement) {
      this.open = false;
      this.dispatchEvent(new Event("close"));
    };
  }
}

describe("ChatPage", () => {
  beforeEach(() => {
    installDialogPolyfill();
    characterDisplayStore.reset();
    characterDisplayStore.publish({ pets_enabled: true, avatar_enabled: false });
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

  it("uploads an actual image with private default, submits its media identity, and reuses it", async () => {
    const uploadBodies: Array<Record<string, unknown>> = [];
    const chatBodies: Array<Record<string, unknown>> = [];
    const attachment = { asset_id: "meme_test", sha256: "a".repeat(64), name: "sample.png", visibility: "conversation" };
    const jsonResponse = (body: unknown) => new Response(JSON.stringify(body), {
      status: 200, headers: { "Content-Type": "application/json" },
    });
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.startsWith("/api/v1/agent/chat?limit=")) return jsonResponse({
        character: "Aqua", character_id: "whale", character_version: 1, turns: [], next_cursor: null,
      });
      if (url === "/api/v1/agent/chat/attachments") {
        uploadBodies.push(JSON.parse(String(init?.body)));
        return jsonResponse({ ...attachment, title: attachment.name });
      }
      if (url === "/api/v1/agent/chat/stream") {
        const body = JSON.parse(String(init?.body));
        chatBodies.push(body);
        return sseResponse([`event: done\ndata: ${JSON.stringify({ request_id: body.request_id,
          reply_text: "已看图", image_attachments: [attachment] })}\n\n`]);
      }
      if (url === "/api/v1/agent/attention") return jsonResponse({ count: 0 });
      if (url === "/api/v1/agent/private-call") return jsonResponse({ configured: false });
      return new Response("", { status: 404 });
    }));
    const { container } = render(<AppSessionProvider value={makeSession()}><ChatPage /></AppSessionProvider>);
    const input = container.querySelector<HTMLInputElement>('input[type="file"]')!;
    fireEvent.change(input, { target: { files: [new File(["actual bytes"], "sample.png", { type: "image/png" })] } });
    await screen.findByText("sample.png（本会话） ×");
    expect(uploadBodies).toEqual([{ name: "sample.png", content_base64: btoa("actual bytes"), visibility: "conversation" }]);
    fireEvent.click(screen.getByRole("button", { name: "发送" }));
    await screen.findByText("已看图");
    expect(chatBodies[0].image_attachments).toEqual([{ asset_id: attachment.asset_id, sha256: attachment.sha256 }]);
    fireEvent.click(screen.getByRole("button", { name: "sample.png · 再用此图" }));
    await screen.findByText("sample.png（本会话） ×");
    expect(uploadBodies).toHaveLength(1);
  });

  it("streams stage/delta/done SSE replies, falls back on 405, and preserves request_id on incomplete EOF retry", async () => {
    const chatStreamRequests: Array<{ request_id: string; message: string }> = [];
    let streamBehavior: "sse" | "405" | "eof" | "retry_ok" = "sse";

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.startsWith("/api/v1/agent/chat?limit=")) {
        return new Response(
          JSON.stringify({
            character: "Aqua",
            character_id: "whale",
            character_version: 1,
            avatar: "/assets/whale/idle.gif",
            turns: [
              {
                request_id: "initial-1",
                message: "之前聊到哪了",
                reply_text: "之前在看评论区。",
                reply_format: "markdown",
              },
            ],
            next_cursor: null,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url === "/api/v1/agent/attention") {
        return new Response(JSON.stringify({ count: 0 }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url === "/api/v1/agent/private-call") {
        return new Response(JSON.stringify({ configured: false }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url === "/api/v1/agent/chat/events") {
        return new Response(JSON.stringify({ message: "not streaming in this test" }), {
          status: 404,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url === "/api/v1/agent/chat/stream") {
        const body = JSON.parse(String(init?.body)) as { request_id: string; message: string };
        chatStreamRequests.push(body);
        if (streamBehavior === "sse") {
          return sseResponse([
            'event: stage\ndata: "generating"\n\n',
            'event: delta\ndata: "你好"\n\n',
            'event: delta\ndata: "世界"\n\n',
            `event: done\ndata: ${JSON.stringify({
              request_id: body.request_id,
              reply_text: "你好世界",
              reply_format: "markdown",
            })}\n\n`,
          ]);
        }
        if (streamBehavior === "405") {
          return new Response(JSON.stringify({ message: "Method Not Allowed" }), {
            status: 405,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (streamBehavior === "eof") {
          streamBehavior = "retry_ok";
          return sseResponse(['event: delta\ndata: "半截"\n\n']);
        }
        return sseResponse([
          `event: done\ndata: ${JSON.stringify({
            request_id: body.request_id,
            reply_text: "重试成功",
            reply_format: "plain",
          })}\n\n`,
        ]);
      }
      if (url === "/api/v1/agent/chat" && init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as { request_id: string; message: string };
        return new Response(
          JSON.stringify({
            request_id: body.request_id,
            reply_text: "同步降级回复",
            reply_format: "plain",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      throw new Error(`Unexpected request: ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    const { container } = render(
      <AppSessionProvider value={makeSession()}>
        <ChatPage />
      </AppSessionProvider>
    );

    await waitFor(() => {
      expect(container.querySelector('[data-request-id="initial-1"]')).not.toBeNull();
    });

    // Initial render must not perform unrequested meme, pet gallery, automation, or bilibili account fetches
    const extraHomeUrls = fetchMock.mock.calls
      .map(([u]) => String(u))
      .filter(
        (u) =>
          u.includes("/memes") ||
          u.includes("/pets/") ||
          u.includes("/operations/automation") ||
          u.includes("/operations/account/bilibili")
      );
    expect(extraHomeUrls).toEqual([]);

    // 1. Streaming SSE turn
    const input = container.querySelector<HTMLTextAreaElement>("#operator-chat-input")!;
    const form = container.querySelector<HTMLFormElement>("#operator-chat-form")!;
    fireEvent.change(input, { target: { value: "早上好" } });
    fireEvent.submit(form);

    await waitFor(() => {
      expect(screen.getByText("你好世界")).toBeInTheDocument();
    });

    // 2. Fallback to POST /api/v1/agent/chat ONLY on HTTP 405
    streamBehavior = "405";
    fireEvent.change(input, { target: { value: "走同步接口" } });
    fireEvent.submit(form);

    await waitFor(() => {
      expect(screen.getByText("同步降级回复")).toBeInTheDocument();
    });

    // 3. Incomplete EOF shows "回复连接已中断" and preserves request_id on retry
    streamBehavior = "eof";
    fireEvent.change(input, { target: { value: "重发同一条" } });
    fireEvent.submit(form);

    await waitFor(() => {
      expect(container.querySelector("#operator-chat-status")!.textContent).toContain("回复连接已中断");
    });
    const retryBtn = container.querySelector<HTMLButtonElement>(".operator-chat-retry")!;
    expect(retryBtn).not.toBeNull();

    fireEvent.click(retryBtn);
    await waitFor(() => {
      expect(screen.getByText("重试成功")).toBeInTheDocument();
    });

    const retried = chatStreamRequests.filter((r) => r.message === "重发同一条");
    expect(retried).toHaveLength(2);
    expect(retried[0].request_id).toBe(retried[1].request_id);
  });

  it("renders tool_activity capsules, clickable memory_updated pill dispatching aqua:open-manage-memories, and calm delegation statuses", async () => {
    const memoryEvents: Array<Record<string, unknown>> = [];
    const onMemoryOpen = (event: Event) => {
      memoryEvents.push((event as CustomEvent<Record<string, unknown>>).detail);
    };
    window.addEventListener("aqua:open-manage-memories", onMemoryOpen);

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.startsWith("/api/v1/agent/chat?limit=")) {
          return new Response(
            JSON.stringify({
              character: "Aqua",
              character_id: "whale",
              turns: [
                {
                  request_id: "calm-task-1",
                  message: "整理一下材料",
                  reply_text: "先停在这里。",
                  reply_format: "plain",
                  card: {
                    type: "agent_task",
                    data: {
                      id: "task-calm",
                      status: "failed",
                      message: "并行委派只允许独立读取。工坊号主请补充说明。",
                      steps: [],
                    },
                  },
                },
              ],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        if (url === "/api/v1/agent/attention") {
          return new Response(JSON.stringify({ count: 0 }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url === "/api/v1/agent/private-call") {
          return new Response(JSON.stringify({ configured: false }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url === "/api/v1/agent/chat/events") {
          return new Response("{}", { status: 404, headers: { "Content-Type": "application/json" } });
        }
        if (url === "/api/v1/agent/chat/stream") {
          const body = JSON.parse(String(init?.body)) as { request_id: string };
          return sseResponse([
            'event: stage\ndata: "working"\n\n',
            `event: tool_activity\ndata: ${JSON.stringify({
              id: `act:${body.request_id}:save_memory`,
              tool: "save_memory",
              action: "save_memory",
              label: "更新长期记忆",
              status: "running",
            })}\n\n`,
            `event: memory_updated\ndata: ${JSON.stringify({
              action: "created",
              scope: "owner",
              character_id: "whale",
              memory_id: 42,
              snippet: "喜欢喝无糖乌龙茶",
              count: 12,
              limit: 100,
              soft_limit_reached: false,
            })}\n\n`,
            `event: tool_activity\ndata: ${JSON.stringify({
              id: `act:${body.request_id}:save_memory`,
              tool: "save_memory",
              action: "save_memory",
              label: "更新长期记忆",
              status: "completed",
              summary: "好，这件事我已经记下来了。",
            })}\n\n`,
            `event: done\ndata: ${JSON.stringify({
              request_id: body.request_id,
              reply_text: "好，我已经记下你喜欢无糖乌龙茶啦。",
              reply_format: "markdown",
              card: {
                type: "memory_change",
                data: { target: "已保存记忆", text: "喜欢喝无糖乌龙茶" },
              },
            })}\n\n`,
          ]);
        }
        throw new Error(`Unexpected request: ${url}`);
      })
    );

    try {
      const { container } = render(
        <AppSessionProvider value={makeSession()}>
          <ChatPage />
        </AppSessionProvider>
      );

      // Calm task card sanitizes raw internal guard & "工坊号主" and never shows raw "失败"
      await waitFor(() => {
        expect(container.querySelector('[data-request-id="calm-task-1"]')).not.toBeNull();
      });
      const calmCard = container.querySelector('[data-request-id="calm-task-1"] .operator-chat-card')!;
      expect(calmCard.textContent).toContain("暂未完成");
      expect(calmCard.textContent).toContain("这几步不能同时改动状态");
      expect(calmCard.textContent).not.toContain("工坊号主");
      expect(calmCard.textContent).not.toContain("失败");

      // Stream turn with tool_activity + memory_updated
      const input = container.querySelector<HTMLTextAreaElement>("#operator-chat-input")!;
      fireEvent.change(input, { target: { value: "记住我喜欢无糖乌龙茶" } });
      fireEvent.submit(container.querySelector<HTMLFormElement>("#operator-chat-form")!);

      await waitFor(() => {
        expect(screen.getByText("好，我已经记下你喜欢无糖乌龙茶啦。")).toBeInTheDocument();
      });

      // Progressive disclosure "思考与工具" capsule
      expect(screen.getByText(/思考与工具 · 更新长期记忆/)).toBeInTheDocument();
      expect(screen.getByText("更新长期记忆")).toBeInTheDocument();

      // Clickable "已更新记忆" pill under assistant message (and suppressed duplicate memory_change card)
      const memPill = screen.getByRole("button", { name: "已更新记忆" });
      expect(memPill.getAttribute("title")).toContain("喜欢喝无糖乌龙茶");
      expect(document.querySelectorAll(".chat-memory-pill")).toHaveLength(1);
      expect(document.querySelector(".chat-memory-fallback-link")?.getAttribute("href")).toBe("#personalization");

      fireEvent.click(memPill);
      expect(memoryEvents).toEqual([
        {
          memoryId: 42,
          snippet: "喜欢喝无糖乌龙茶",
          scope: "owner",
        },
      ]);
    } finally {
      window.removeEventListener("aqua:open-manage-memories", onMemoryOpen);
    }
  });

  it("syncs 开始/停止运营 quick controls cleanly with live starting and running states", async () => {
    const submittedActions: string[] = [];
    const syncEvents: Array<Record<string, unknown>> = [];
    const onSync = (event: Event) => {
      syncEvents.push((event as CustomEvent<Record<string, unknown>>).detail);
    };
    window.addEventListener("aqua:automation-status", onSync);

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.startsWith("/api/v1/agent/chat?limit=")) {
          return new Response(
            JSON.stringify({ character: "Aqua", character_id: "whale", turns: [] }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        if (url === "/api/v1/agent/attention") {
          return new Response(JSON.stringify({ count: 0 }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url === "/api/v1/agent/private-call") {
          return new Response(JSON.stringify({ configured: false }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url === "/api/v1/agent/chat/events") {
          return new Response("{}", { status: 404, headers: { "Content-Type": "application/json" } });
        }
        if (url === "/api/v1/agent/chat/stream") {
          const body = JSON.parse(String(init?.body)) as {
            request_id: string;
            intent?: { action?: string };
          };
          const action = body.intent?.action || "";
          submittedActions.push(action);
          if (action === "start_operations") {
            return sseResponse([
              `event: tool_activity\ndata: ${JSON.stringify({
                id: `act:${body.request_id}:start_operations`,
                tool: "start_operations",
                label: "开启自主运营",
                status: "completed",
                data: { automation_state: "running" },
              })}\n\n`,
              `event: done\ndata: ${JSON.stringify({
                request_id: body.request_id,
                reply_text: "自主运营已经开启，状态已同步。",
                card: {
                  type: "operation_control",
                  data: { state: "running", policy: { enabled: true } },
                },
              })}\n\n`,
            ]);
          }
          return sseResponse([
            `event: done\ndata: ${JSON.stringify({
              request_id: body.request_id,
              reply_text: "已请求自主运营收尾。",
              card: {
                type: "operation_control",
                data: { state: "off", policy: { enabled: false } },
              },
            })}\n\n`,
          ]);
        }
        throw new Error(`Unexpected request: ${url}`);
      })
    );

    try {
      const { container, rerender } = render(
        <AppSessionProvider
          value={makeSession({
            status: {
              character: { id: "whale", version: 1, name: "Aqua" },
              context: { capacity_source: "model_card", verified: true },
              automation: { state: "starting", enabled: false },
            },
          })}
        >
          <ChatPage />
        </AppSessionProvider>
      );

      // While automation is "starting", quick control shows "运营启动中…" and stays disabled
      const quickBtn = container.querySelector<HTMLButtonElement>("#operator-chat-ops-quick")!;
      await waitFor(() => {
        expect(quickBtn.textContent).toBe("运营启动中…");
      });
      expect(quickBtn.disabled).toBe(true);
      expect(quickBtn.dataset.state).toBe("starting");

      // When live session updates to "off", quick control offers "开始运营"
      rerender(
        <AppSessionProvider
          value={makeSession({
            status: {
              character: { id: "whale", version: 1, name: "Aqua" },
              context: { capacity_source: "model_card", verified: true },
              automation: { state: "off", enabled: false },
            },
          })}
        >
          <ChatPage />
        </AppSessionProvider>
      );

      await waitFor(() => {
        expect(quickBtn.textContent).toBe("开始运营");
        expect(quickBtn.disabled).toBe(false);
      });

      fireEvent.click(quickBtn);
      await waitFor(() => {
        expect(quickBtn.textContent).toBe("停止运营");
      });
      expect(submittedActions).toEqual(["start_operations"]);
      expect(syncEvents.some((d) => (d.automation as { state?: string })?.state === "running")).toBe(true);
      expect(screen.getByRole("button", { name: "停止自主运营" })).toBeInTheDocument();

      // Clicking "停止运营" sends stop intent
      fireEvent.click(quickBtn);
      await waitFor(() => {
        expect(quickBtn.textContent).toBe("开始运营");
      });
      expect(submittedActions).toEqual(["start_operations", "stop"]);
    } finally {
      window.removeEventListener("aqua:automation-status", onSync);
    }
  });

  it("renders calm constrained tool_activity and sanitizes TaskActivityDrawer step errors", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.startsWith("/api/v1/agent/chat?limit=")) {
          return new Response(
            JSON.stringify({ character: "Aqua", character_id: "whale", turns: [] }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        if (url === "/api/v1/agent/attention") {
          return new Response(JSON.stringify({ count: 0 }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url === "/api/v1/agent/private-call") {
          return new Response(JSON.stringify({ configured: false }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url === "/api/v1/agent/chat/events") {
          return new Response("{}", { status: 404, headers: { "Content-Type": "application/json" } });
        }
        if (url === "/api/v1/agent/chat/stream") {
          const body = JSON.parse(String(init?.body)) as { request_id: string };
          return sseResponse([
            'event: stage\ndata: "constrained"\n\n',
            `event: tool_activity\ndata: ${JSON.stringify({
              id: `act:${body.request_id}:web_lookup`,
              tool: "web_search",
              label: "联网检索",
              status: "constrained",
              summary: "ValidationError: pydantic schema mismatch",
            })}\n\n`,
            `event: done\ndata: ${JSON.stringify({
              request_id: body.request_id,
              reply_text: "这一步需要调整条件，请补充说明后再试。",
              reply_format: "plain",
            })}\n\n`,
          ]);
        }
        if (url === "/api/v1/agent/tasks") {
          return new Response(
            JSON.stringify({
              tasks: [
                {
                  id: "task-drawer-1",
                  goal: "检查视频片段",
                  status: "failed",
                  revision: 1,
                  steps: [],
                },
              ],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        if (url === "/api/v1/agent/tasks/task-drawer-1") {
          return new Response(
            JSON.stringify({
              id: "task-drawer-1",
              goal: "检查视频片段",
              status: "failed",
              revision: 1,
              message: "Traceback (most recent call last): internal",
              steps: [
                {
                  id: "step-1",
                  tool: "workshop_lookup",
                  result: { error: "工坊号主请求超出本轮委派范围" },
                },
              ],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        if (url === "/api/v1/operations/account/bilibili") {
          return new Response(JSON.stringify({ state: "logged_in", profile: { name: "测试" } }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        throw new Error(`Unexpected request: ${url}`);
      })
    );

    const { container } = render(
      <AppSessionProvider value={makeSession()}>
        <ChatPage />
      </AppSessionProvider>
    );

    const input = container.querySelector<HTMLTextAreaElement>("#operator-chat-input")!;
    fireEvent.change(input, { target: { value: "查一下今天新闻" } });
    fireEvent.submit(container.querySelector<HTMLFormElement>("#operator-chat-form")!);

    await waitFor(() => {
      expect(screen.getByText("这一步需要调整条件，请补充说明后再试。")).toBeInTheDocument();
    });
    expect(screen.getByText(/思考与工具 · 联网检索/)).toBeInTheDocument();
    expect(screen.getByText("已暂缓")).toBeInTheDocument();
    expect(screen.getByText("操作参数没能匹配当前要求，可以调整说法后再试。")).toBeInTheDocument();
    expect(container.textContent).not.toContain("ValidationError");

    fireEvent.click(container.querySelector("#chat-activity-toggle")!);
    await waitFor(() => {
      expect(screen.getByText("任务与权限")).toBeInTheDocument();
      expect(screen.getByText("检查视频片段")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("检查视频片段"));
    await waitFor(() => {
      expect(screen.getByText("查询历史记录 · 暂未取得有效结果")).toBeInTheDocument();
    });
    const drawer = container.querySelector("#chat-activity")!;
    expect(drawer.textContent).toContain("未完成");
    expect(drawer.textContent).toContain("操作参数没能匹配当前要求，可以调整说法后再试。");
    expect(drawer.textContent).not.toContain("工坊面板");
    expect(drawer.textContent).not.toContain("Traceback");
  });

  it("stops generation on demand via stop-generation endpoint", async () => {
    let finishStream: (() => void) | null = null;
    let stoppedRequestId: string | null = null;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.startsWith("/api/v1/agent/chat?limit=")) {
          return new Response(
            JSON.stringify({ character: "oc-mira", character_id: "oc-mira", turns: [] }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        if (url === "/api/v1/agent/attention") {
          return new Response(JSON.stringify({ count: 0 }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url === "/api/v1/agent/private-call") {
          return new Response(JSON.stringify({ configured: false }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url === "/api/v1/agent/chat/events") {
          return new Response("{}", { status: 404, headers: { "Content-Type": "application/json" } });
        }
        if (url === "/api/v1/agent/chat/stream") {
          const encoder = new TextEncoder();
          const stream = new ReadableStream<Uint8Array>({
            start(controller) {
              controller.enqueue(encoder.encode('event: stage\ndata: "generating"\n\n'));
              finishStream = () => {
                controller.enqueue(encoder.encode(`event: done\ndata: ${JSON.stringify({ stopped: true })}\n\n`));
                controller.close();
              };
            },
          });
          return new Response(stream, {
            status: 200,
            headers: { "Content-Type": "text/event-stream" },
          });
        }
        const match = /^\/api\/v1\/agent\/chat\/turns\/([^/]+)\/stop-generation$/.exec(url);
        if (match) {
          stoppedRequestId = match[1];
          setTimeout(() => finishStream?.(), 0);
          return new Response(JSON.stringify({ stopping: true }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        throw new Error(`Unexpected request: ${url}`);
      })
    );

    const { container } = render(
      <AppSessionProvider value={makeSession({ status: { character: { id: "oc-mira", version: 1, name: "Mira" } } })}>
        <ChatPage />
      </AppSessionProvider>
    );

    expect(container.querySelector("#operator-chat-title")!.textContent).toBe("Mira");
    await waitFor(() => {
      expect(container.querySelector("#operator-chat-title")!.textContent).toBe("Mira");
    });

    const input = container.querySelector<HTMLTextAreaElement>("#operator-chat-input")!;
    fireEvent.change(input, { target: { value: "生成一条长回复" } });
    fireEvent.submit(container.querySelector<HTMLFormElement>("#operator-chat-form")!);

    const sendBtn = container.querySelector<HTMLButtonElement>("#operator-chat-send")!;
    await waitFor(() => {
      expect(sendBtn.dataset.generating).toBe("true");
    });

    fireEvent.click(sendBtn);

    await waitFor(() => {
      expect(container.querySelector("#operator-chat-progress")!.textContent).toBe("已停止生成。");
    });
    expect(stoppedRequestId).toBeTruthy();
  });

  it("delivers shared background/voice-call task completions via /chat/events SSE and displays them in TaskActivityDrawer", async () => {
    let pushDelivery: ((frame: string) => void) | null = null;
    let eventConnections = 0;
    const closeStreamRef = { close: () => {} };

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.startsWith("/api/v1/agent/chat?limit=")) {
          return new Response(
            JSON.stringify({ character: "Aqua", character_id: "whale", turns: [] }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        if (url === "/api/v1/agent/attention") {
          return new Response(JSON.stringify({ count: 1 }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url === "/api/v1/agent/private-call") {
          return new Response(JSON.stringify({ configured: false }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url === "/api/v1/agent/chat/events") {
          eventConnections++;
          const encoder = new TextEncoder();
          const stream = new ReadableStream<Uint8Array>({
            start(controller) {
              controller.enqueue(encoder.encode('event: ready\ndata: {"ok":true}\n\n'));
              pushDelivery = (frame: string) => controller.enqueue(encoder.encode(frame));
              closeStreamRef.close = () => {
                try {
                  controller.close();
                } catch {
                  // Already closed.
                }
              };
            },
          });
          return new Response(stream, {
            status: 200,
            headers: { "Content-Type": "text/event-stream" },
          });
        }
        if (url === "/api/v1/agent/tasks") {
          return new Response(
            JSON.stringify({
              tasks: [
                {
                  id: "task-9b-call",
                  goal: "通话交办：核对粉丝热评",
                  status: "completed",
                  revision: 2,
                  steps: [],
                },
              ],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        if (url === "/api/v1/operations/account/bilibili") {
          return new Response(JSON.stringify({ state: "logged_in", profile: { name: "主人" } }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        throw new Error(`Unexpected request: ${url}`);
      })
    );

    const { container, unmount } = render(
      <AppSessionProvider value={makeSession()}>
        <WorkbenchCompanion chatVisible>
          <ChatPage />
        </WorkbenchCompanion>
      </AppSessionProvider>
    );

    await waitFor(() => {
      expect(pushDelivery).not.toBeNull();
    });

    act(() => {
      pushDelivery!(
        `event: delivery\ndata: ${JSON.stringify({
          request_id: "bg-delivery-9b",
          assistant_only: true,
          reply_text: "通话中交办的热评统计已完成。",
          card: {
            type: "task_delivery",
            data: {
              task_id: "task-9b-call",
              revision: 2,
              status: "completed",
              goal: "通话交办：核对粉丝热评",
            },
          },
        })}\n\n`
      );
    });

    await waitFor(() => {
      expect(container.querySelector('[data-request-id="bg-delivery-9b"]')).not.toBeNull();
      expect(screen.getByText("通话中交办的热评统计已完成。")).toBeInTheDocument();
    });

    fireEvent.click(container.querySelector("#chat-activity-toggle")!);
    await waitFor(() => {
      expect(screen.getByText("通话交办：核对粉丝热评")).toBeInTheDocument();
    });
    expect(eventConnections).toBe(1);

    closeStreamRef.close();
    unmount();
  });

  it("opens #private-call-dialog with zero WHEP/avatar downloads or video/canvas when avatar profiles=[]", async () => {
    const rtcSpy = vi.fn();
    vi.stubGlobal("isSecureContext", true);
    vi.stubGlobal("RTCPeerConnection", rtcSpy);
    vi.stubGlobal("AudioWorkletNode", vi.fn());
    vi.stubGlobal("AudioContext", vi.fn());
    Object.defineProperty(window.navigator, "mediaDevices", {
      configurable: true,
      value: { getUserMedia: vi.fn() },
    });

    const requestedUrls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        requestedUrls.push(url);
        if (url.startsWith("/api/v1/agent/chat?limit=")) {
          return new Response(
            JSON.stringify({
              character: "Aqua",
              character_id: "whale",
              avatar: "/assets/whale/idle.gif",
              turns: [],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        if (url === "/api/v1/agent/attention") {
          return new Response(JSON.stringify({ count: 0 }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url === "/api/v1/agent/chat/events") {
          return new Response("{}", { status: 404, headers: { "Content-Type": "application/json" } });
        }
        if (url === "/api/v1/agent/private-call") {
          return new Response(JSON.stringify({ configured: true, character: "Aqua" }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url === "/api/v1/agent/private-call/avatars") {
          return new Response(JSON.stringify({ profiles: [] }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        throw new Error(`Unexpected request: ${url}`);
      })
    );

    const session = makeSession();
    const workspace = (chatVisible: boolean) => (
      <AppSessionProvider value={session}>
        <WorkbenchCompanion chatVisible={chatVisible}>
          {chatVisible ? <ChatPage /> : <h1>设置</h1>}
        </WorkbenchCompanion>
      </AppSessionProvider>
    );
    const { container, rerender } = render(workspace(true));

    const openCallBtn = container.querySelector<HTMLButtonElement>("#private-call-open")!;
    await waitFor(() => {
      expect(openCallBtn.hidden).toBe(false);
      expect(openCallBtn.disabled).toBe(false);
    });

    fireEvent.click(openCallBtn);

    const dialog = container.querySelector<HTMLDialogElement>("#private-call-dialog")!;
    await waitFor(() => {
      expect(dialog.open).toBe(true);
      expect(requestedUrls).toContain("/api/v1/agent/private-call/avatars");
    });

    expect(openCallBtn.getAttribute("aria-label")).toBe("私有语音通话");
    expect(container.querySelector("#private-call-title")!.textContent).toBe("与 Aqua 通话");
    expect(container.querySelector("#private-call-start")!.textContent).toBe("开始通话");
    expect(container.querySelector("#private-call-review summary")!.textContent).toBe("查看通话转写");
    expect(container.querySelector("#private-call-pet-slot #chat-pet")).not.toBeNull();
    expect(document.querySelectorAll("#chat-pet")).toHaveLength(1);

    // Zero avatar rendering & zero WHEP/avatar downloads on baseline voice-only response
    expect(dialog.querySelector("video")).toBeNull();
    expect(dialog.querySelector("canvas")).toBeNull();
    expect(rtcSpy).not.toHaveBeenCalled();
    expect(
      requestedUrls.some((u) => u.includes("/whep") || u.includes("/private-call/avatars/"))
    ).toBe(false);

    const pet = container.querySelector("#chat-pet");
    fireEvent.click(container.querySelector("#private-call-end")!);
    rerender(workspace(false));
    expect(screen.getByRole("heading", { name: "设置" })).toBeInTheDocument();
    expect(container.querySelector('aside[aria-label="工作台宠物与通话"] #chat-pet')).toBe(pet);
    rerender(workspace(true));
    expect(container.querySelector("#chat-pet")).toBe(pet);
    expect(document.querySelectorAll("#chat-pet")).toHaveLength(1);
  });

  it("renders OperationControlCard in Chat without T2 auto-publish toggles and links to #automation", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.startsWith("/api/v1/agent/chat?limit=")) {
          return new Response(
            JSON.stringify({
              character: "Aqua",
              character_id: "whale",
              avatar: "/assets/whale/idle.gif",
              turns: [
                {
                  request_id: "op-card-turn-1",
                  message: "自主运营",
                  reply_text: "可以在这里查看或调整自主运营权限。",
                  card: {
                    type: "operation_control",
                    data: {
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
                      },
                      base: {
                        messages: { enabled: true, auto_send: false },
                        dynamics: { enabled: false, auto_publish: false },
                      },
                    },
                  },
                },
              ],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        if (url === "/api/v1/agent/attention") {
          return new Response(JSON.stringify({ count: 0 }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url === "/api/v1/agent/private-call") {
          return new Response(JSON.stringify({ configured: false }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url === "/api/v1/agent/chat/events") {
          return new Response("{}", { status: 404, headers: { "Content-Type": "application/json" } });
        }
        if (url === "/api/v1/operations/automation") {
          return new Response(
            JSON.stringify({
              account_id: "100",
              character: { id: "whale", version: 1 },
              state: "off",
              policy: { enabled: false, emergency: false },
              settings: { discovery_enabled: true, top_level_enabled: true, top_level_auto_publish: false },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        throw new Error(`Unexpected request: ${url}`);
      })
    );

    render(
      <AppSessionProvider value={makeSession()}>
        <ChatPage />
      </AppSessionProvider>
    );

    const autoLink = await screen.findByRole("link", { name: "前往自动化设置页修改自动发布权限" });
    expect(autoLink).toHaveAttribute("href", "#automation");
    expect(screen.queryByRole("option", { name: /自动执行|自动发布|自动发送/ })).toBeNull();
    expect(screen.getByText("自动发布（设置页管理）")).toBeInTheDocument();
  });

  it("clears composer immediately on submit, restores only on genuine error, docks pet outside log, syncs drawer toggle, and hides sibling loading status in TaskBrowserPanel", async () => {
    let finishFirstStream!: () => void;
    let failNextStream = false;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.startsWith("/api/v1/agent/chat?limit=")) {
          return new Response(
            JSON.stringify({
              character: "Aqua",
              character_id: "whale",
              avatar: "/assets/whale/idle.gif",
              turns: [],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        if (url === "/api/v1/agent/attention") {
          return new Response(JSON.stringify({ count: 0 }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url === "/api/v1/agent/private-call") {
          return new Response(JSON.stringify({ configured: false }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url === "/api/v1/agent/chat/events") {
          return new Response("{}", { status: 404, headers: { "Content-Type": "application/json" } });
        }
        if (url === "/api/v1/agent/chat/stream") {
          if (failNextStream) {
            return new Response(JSON.stringify({ message: "网关超时" }), {
              status: 503,
              headers: { "Content-Type": "application/json" },
            });
          }
          const encoder = new TextEncoder();
          const stream = new ReadableStream<Uint8Array>({
            start(controller) {
              controller.enqueue(encoder.encode('event: stage\ndata: "generating"\n\n'));
              finishFirstStream = () => {
                controller.enqueue(
                  encoder.encode('event: done\ndata: {"request_id":"req-clear","reply_text":"收到啦"}\n\n')
                );
                controller.close();
              };
            },
          });
          return new Response(stream, {
            status: 200,
            headers: { "Content-Type": "text/event-stream" },
          });
        }
        if (url === "/api/v1/agent/tasks") {
          return new Response(
            JSON.stringify({
              tasks: [
                {
                  id: "task-browser-1",
                  goal: "阅读网页文档",
                  status: "running",
                  revision: 1,
                  steps: [{ id: "s1", tool: "owner_browser_grant" }],
                },
              ],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        if (url === "/api/v1/agent/tasks/task-browser-1") {
          return new Response(
            JSON.stringify({
              id: "task-browser-1",
              goal: "阅读网页文档",
              status: "running",
              revision: 1,
              steps: [{ id: "s1", tool: "owner_browser_grant" }],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        if (url === "/api/v1/agent/tasks/task-browser-1/browser") {
          return new Promise<Response>(() => {});
        }
        if (url === "/api/v1/operations/account/bilibili") {
          return new Response(JSON.stringify({ state: "logged_in", profile: { name: "测试" } }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        throw new Error(`Unexpected request: ${url}`);
      })
    );

    const { container } = render(
      <AppSessionProvider value={makeSession()}>
        <ChatPage />
      </AppSessionProvider>
    );

    const timeline = container.querySelector("#operator-chat-timeline")!;
    const petFloat = container.querySelector(".chat-pet-float")!;
    expect(timeline.contains(petFloat)).toBe(false);

    // 1. Composer clears immediately during 思考中…
    const input = container.querySelector<HTMLTextAreaElement>("#operator-chat-input")!;
    const form = container.querySelector<HTMLFormElement>("#operator-chat-form")!;
    fireEvent.change(input, { target: { value: "马上清空输入框" } });
    fireEvent.submit(form);

    expect(input.value).toBe("");
    await waitFor(() => {
      expect(finishFirstStream).toBeTypeOf("function");
    });
    expect(input.value).toBe("");
    act(() => {
      finishFirstStream();
    });
    await waitFor(() => {
      expect(screen.getByText("收到啦")).toBeInTheDocument();
    });
    expect(input.value).toBe("");

    // 2. Genuine failure restores composer input
    failNextStream = true;
    fireEvent.change(input, { target: { value: "失败后恢复这段话" } });
    fireEvent.submit(form);
    expect(input.value).toBe("");
    await waitFor(() => {
      expect(input.value).toBe("失败后恢复这段话");
    });

    // 3. Drawer toggle syncs active attributes + hides sibling 正在读取活动… in TaskBrowserPanel
    const toggle = container.querySelector<HTMLButtonElement>("#chat-activity-toggle")!;
    expect(toggle.getAttribute("aria-pressed")).toBe("false");
    expect(toggle.getAttribute("data-active")).toBe("false");
    fireEvent.click(toggle);
    expect(toggle.getAttribute("aria-pressed")).toBe("true");
    expect(toggle.getAttribute("data-active")).toBe("true");

    fireEvent.click(await screen.findByText("阅读网页文档"));
    const openBrowserBtn = await screen.findByRole("button", { name: "查看阅读浏览器" });
    fireEvent.click(openBrowserBtn);

    const siblingStatus = container.querySelector<HTMLElement>("#chat-activity-status")!;
    expect(siblingStatus.hidden).toBe(true);
  });

  it("displays Always-On Goals (active/waiting_approval/paused/completed) in #chat-activity and wires pause/resume/approve/cancel", async () => {
    const goalCalls: Array<{ url: string; method: string; body?: Record<string, unknown> }> = [];
    let rejectNextPause = true;
    let goalsStore: AlwaysOnGoalItem[] = [
      {
        id: "g-active",
        title: "追踪星露谷春季任务",
        domain: "game",
        status: "active",
        risk_tier: "T0",
        checkpoint: { step_index: 1 },
      },
      {
        id: "g-wait",
        title: "准备发布科普动态",
        domain: "bilibili",
        status: "waiting_approval",
        risk_tier: "T2",
        checkpoint: { step_index: 2, last_step_id: "step-pub-1" },
      },
      {
        id: "g-paused",
        title: "整理评论区关键词",
        domain: "research",
        status: "paused",
        risk_tier: "T0",
      },
      {
        id: "g-done",
        title: "昨日热评汇总",
        domain: "general",
        status: "completed",
        risk_tier: "T0",
      },
    ];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method ?? "GET").toUpperCase();
        const body =
          typeof init?.body === "string"
            ? (JSON.parse(init.body) as Record<string, unknown>)
            : undefined;
        goalCalls.push({ url, method, body });

        if (url.startsWith("/api/v1/agent/chat?limit=")) {
          return Response.json({ character: "Aqua", character_id: "whale", turns: [] });
        }
        if (url === "/api/v1/agent/attention") {
          return Response.json({ count: 0 });
        }
        if (url === "/api/v1/agent/private-call") {
          return Response.json({ configured: false });
        }
        if (url === "/api/v1/agent/chat/events") {
          return Response.json({}, { status: 404 });
        }
        if (url === "/api/v1/agent/tasks") {
          return Response.json({ tasks: [], goals: [], attention: [] });
        }
        if (url === "/api/v1/agent/goals" && method === "GET") {
          return Response.json({ goals: goalsStore, active_summary: "active=1" });
        }
        if (url === "/api/v1/operations/account/bilibili") {
          return Response.json({ state: "logged_in", profile: { name: "主人" } });
        }
        const actionMatch = /^\/api\/v1\/agent\/goals\/([^/]+)\/(pause|resume|approve|cancel)$/.exec(url);
        if (actionMatch && method === "POST") {
          const [, goalId, act] = actionMatch;
          if (act === "pause" && rejectNextPause) {
            rejectNextPause = false;
            return Response.json({ detail: "目标已更新，请再试" }, { status: 409 });
          }
          const nextStatus =
            act === "pause"
              ? "paused"
              : act === "resume" || act === "approve"
                ? "active"
                : "cancelled";
          goalsStore = goalsStore.map((g) => g.id === goalId
            ? { ...g, status: nextStatus, pending_task_control: act === "pause" ? "pause" : null }
            : g);
          return Response.json({ goal: goalsStore.find((g) => g.id === goalId) });
        }
        throw new Error(`Unexpected request: ${url}`);
      })
    );

    const { container } = render(
      <AppSessionProvider value={makeSession()}>
        <ChatPage />
      </AppSessionProvider>
    );

    fireEvent.click(container.querySelector("#chat-activity-toggle")!);

    await waitFor(() => {
      const goalsBox = container.querySelector("#chat-always-on-goals");
      expect(goalsBox).not.toBeNull();
      expect(goalsBox?.textContent).toContain("追踪星露谷春季任务");
      expect(goalsBox?.textContent).toContain("准备发布科普动态");
      expect(goalsBox?.textContent).toContain("整理评论区关键词");
      expect(goalsBox?.textContent).toContain("昨日热评汇总");
    });

    const activeCard = container.querySelector('[data-always-on-goal-id="g-active"]')!;
    const pause = activeCard.querySelector<HTMLButtonElement>('[data-goal-action="pause"]')!;
    fireEvent.click(pause);
    await waitFor(() => {
      expect(container.querySelector("#chat-activity-status")?.textContent).toContain("目标已更新，请再试");
      expect(activeCard.getAttribute("data-goal-status")).toBe("active");
      expect(pause.disabled).toBe(false);
    });
    fireEvent.click(pause);
    await waitFor(() => {
      expect(activeCard.textContent).toContain("等待原任务暂停");
      expect(activeCard.querySelector<HTMLButtonElement>('[data-goal-action="resume"]')?.disabled).toBe(true);
    });
    // The server preserves this status across reads and eventually settles the bound task.
    await act(async () => { document.dispatchEvent(new Event("operator-chat-changed")); });
    expect(activeCard.textContent).toContain("等待原任务暂停");
    goalsStore = goalsStore.map((goal) => goal.id === "g-active" ? { ...goal, pending_task_control: null } : goal);
    await act(async () => { document.dispatchEvent(new Event("operator-chat-changed")); });
    await waitFor(() => {
      expect(activeCard.textContent).toContain("已暂停");
      expect(activeCard.querySelector<HTMLButtonElement>('[data-goal-action="resume"]')?.disabled).toBe(false);
    });

    // Approve waiting_approval goal
    const waitCard = container.querySelector('[data-always-on-goal-id="g-wait"]')!;
    fireEvent.click(waitCard.querySelector('[data-goal-action="approve"]')!);
    await waitFor(() => {
      const approveCall = goalCalls.find(
        (c) => c.url === "/api/v1/agent/goals/g-wait/approve" && c.method === "POST"
      );
      expect(approveCall).toBeDefined();
      expect(approveCall?.body).toMatchObject({
        step_id: "step-pub-1",
        approved: true,
        resume: true,
      });
    });

    // Resume paused goal
    const pausedCard = container.querySelector('[data-always-on-goal-id="g-paused"]')!;
    fireEvent.click(pausedCard.querySelector('[data-goal-action="resume"]')!);
    await waitFor(() => {
      expect(
        goalCalls.some((c) => c.url === "/api/v1/agent/goals/g-paused/resume" && c.method === "POST")
      ).toBe(true);
      expect(container.querySelector('[data-always-on-goal-id="g-paused"]')?.getAttribute("data-goal-status")).toBe("active");
    });

    // Cancel resumed goal
    const resumedCard = container.querySelector('[data-always-on-goal-id="g-paused"]')!;
    fireEvent.click(resumedCard.querySelector('[data-goal-action="cancel"]')!);
    await waitFor(() => {
      expect(
        goalCalls.some((c) => c.url === "/api/v1/agent/goals/g-paused/cancel" && c.method === "POST")
      ).toBe(true);
      expect(container.querySelector('[data-always-on-goal-id="g-paused"]')?.getAttribute("data-goal-status")).toBe("cancelled");
    });

    // Completed goal renders read-only without action buttons
    const doneCard = container.querySelector('[data-always-on-goal-id="g-done"]')!;
    expect(doneCard.querySelectorAll("[data-goal-action]")).toHaveLength(0);
  });
});
