import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CONTROL_SYNC_EVENT } from "@/shared/ui/SessionOverrideBanner";
import { ControlBatchCard } from "./ControlBatchCard";

describe("ControlBatchCard", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("renders control_receipt with diff table, T2 links, and undo -> 已撤销 + tuber:control-sync", async () => {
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
        if (url === "/api/v1/control/audit/batch-1/undo" && method === "POST") {
          return Response.json({
            batch_id: "batch-1",
            status: "undone",
            restored_ops: ["op-1"],
            conflicts: [],
          });
        }
        return new Response("Not Found", { status: 404 });
      })
    );

    render(
      <ControlBatchCard
        requestId="req-1"
        type="control_receipt"
        initial={{
          batch_id: "batch-1",
          request_id: "req-1",
          scope: "session",
          status: "applied",
          undoable: true,
          undone: false,
          applied_ops: [
            {
              op_id: "op-1",
              domain: "live",
              target: "scene.oc_variant",
              title: "OC 形象",
              before: "mature",
              after: "q",
            },
          ],
          blocked_t2: [
            {
              op_id: "op-t2",
              domain: "system",
              target: "system.bilibili_login",
              title: "B 站登录",
              settings_href: "#accounts",
              reason: "登录凭据仅限账号页操作",
            },
          ],
        }}
      />
    );

    expect(screen.getByText("仅本次有效")).toBeInTheDocument();
    expect(screen.getByText("OC 形象")).toBeInTheDocument();
    expect(screen.getByText("mature")).toBeInTheDocument();
    expect(screen.getByText("q")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "打开账号与权限" })).toHaveAttribute("href", "#accounts");

    fireEvent.click(screen.getByRole("button", { name: "撤销本次改动" }));

    await waitFor(() => {
      expect(screen.getAllByText("已撤销").length).toBeGreaterThanOrEqual(1);
    });
    expect(syncEvents.length).toBe(1);
    window.removeEventListener(CONTROL_SYNC_EVENT, onSync);
  });

  it("displays 409 conflict message on undo drift", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(
          JSON.stringify({
            code: "CONTROL_UNDO_CONFLICT",
            message: "配置已被后续修改，无法撤销",
            details: { conflicts: [{ target: "scene.oc_variant", title: "OC 形象" }] },
          }),
          { status: 409, headers: { "Content-Type": "application/json" } }
        )
      )
    );

    render(
      <ControlBatchCard
        requestId="req-2"
        type="control_receipt"
        initial={{
          batch_id: "batch-2",
          scope: "persistent",
          status: "applied",
          undoable: true,
          applied_ops: [
            {
              op_id: "op-1",
              domain: "live",
              target: "scene.oc_variant",
              title: "OC 形象",
              before: "mature",
              after: "q",
            },
          ],
        }}
      />
    );

    expect(screen.getByText("永久设置")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "撤销本次改动" }));

    await waitFor(() => {
      expect(screen.getByRole("alert")).toHaveTextContent(/配置已被后续修改，无法撤销.*OC 形象/);
    });
    expect(screen.getByRole("button", { name: "撤销本次改动" })).toBeInTheDocument();
  });

  it("renders control_confirmation with scope toggle, checkboxes, confirm & refresh", async () => {
    const confirmPayloads: unknown[] = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method || "GET";
        if (url === "/api/v1/agent/chat/turns/req-3/control-confirm" && method === "POST") {
          confirmPayloads.push(JSON.parse(String(init?.body)));
          return Response.json({
            request_id: "req-3",
            card: {
              type: "control_receipt",
              data: {
                batch_id: "batch-3",
                request_id: "req-3",
                scope: "persistent",
                status: "applied",
                undoable: false,
                applied_ops: [
                  {
                    op_id: "op-start",
                    domain: "live",
                    target: "session.start",
                    title: "开启直播",
                    before: "stopped",
                    after: "live",
                  },
                ],
              },
            },
          });
        }
        return new Response("Not Found", { status: 404 });
      })
    );

    render(
      <ControlBatchCard
        requestId="req-3"
        type="control_confirmation"
        initial={{
          request_id: "req-3",
          scope: "session",
          dual_scope: true,
          allowed_scopes: ["session", "persistent"],
          diffs: [
            {
              op_id: "op-preset",
              domain: "live",
              target: "preset",
              title: "场次预设",
              risk_tier: "T0",
              before: "custom",
              after: "chat_only",
            },
            {
              op_id: "op-start",
              domain: "live",
              target: "session.start",
              title: "开启直播",
              risk_tier: "T1",
              before: "stopped",
              after: "live",
            },
          ],
          blocked_t2: [
            {
              domain: "operations",
              target: "operations.auto_publish",
              title: "自动发布",
              settings_href: "#automation",
              reason: "自动发布需在运营设置手动开启",
            },
          ],
        }}
      />
    );

    expect(screen.getByRole("button", { name: "确认执行所选项" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "刷新状态" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "打开运营设置" })).toHaveAttribute("href", "#automation");

    // Toggle scope to persistent and uncheck first op
    fireEvent.click(screen.getByRole("button", { name: "永久设置" }));
    const checkboxes = screen.getAllByRole("checkbox");
    expect(checkboxes).toHaveLength(2);
    fireEvent.click(checkboxes[0]);

    fireEvent.click(screen.getByRole("button", { name: "确认执行所选项" }));

    await waitFor(() => {
      expect(screen.getByText("控制执行回执")).toBeInTheDocument();
    });
    expect(confirmPayloads).toEqual([
      {
        selected_op_ids: ["op-start"],
        scope_override: "persistent",
      },
    ]);
  });

  it("renders control_t2_blocked card with settings links", () => {
    render(
      <ControlBatchCard
        requestId="req-4"
        type="control_t2_blocked"
        initial={{
          scope: "persistent",
          reason: "以下受保护操作不可通过对话执行。",
          blocked_t2: [
            {
              domain: "system",
              target: "system.provider_credentials",
              title: "网关凭据",
              settings_href: "#settings",
              reason: "需在设置页维护",
            },
          ],
        }}
      />
    );

    expect(screen.getByText("受保护设置未执行")).toBeInTheDocument();
    expect(screen.getByText("T2 · 仅限手动操作")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "打开设置" })).toHaveAttribute("href", "#settings");
  });

  it("cancels control_confirmation via control-cancel and renders cancelled card state", async () => {
    const cancelCalls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method || "GET";
        if (url === "/api/v1/agent/chat/turns/req-cancel/control-cancel" && method === "POST") {
          cancelCalls.push(url);
          return Response.json({
            request_id: "req-cancel",
            card: {
              type: "control_confirmation",
              data: {
                request_id: "req-cancel",
                status: "cancelled",
                cancelled: true,
                message: "已取消本次控制调整。",
                diffs: [
                  {
                    op_id: "op-1",
                    domain: "operations",
                    target: "pipelines.inbox_enabled",
                    title: "消息响应管道开关",
                    before: "未运行（总开关关闭）",
                    after: true,
                  },
                ],
              },
            },
          });
        }
        return new Response("Not Found", { status: 404 });
      })
    );

    const { container } = render(
      <ControlBatchCard
        requestId="req-cancel"
        type="control_confirmation"
        initial={{
          request_id: "req-cancel",
          scope: "schedule",
          diffs: [
            {
              op_id: "op-1",
              domain: "operations",
              target: "pipelines.inbox_enabled",
              title: "消息响应管道开关",
              before: "未运行（总开关关闭）",
              after: true,
            },
          ],
        }}
      />
    );

    const actions = container.querySelector(".actions") as HTMLElement;
    expect(actions).not.toBeNull();
    expect(actions.style.marginTop).not.toBe("");
    const cancelBtn = screen.getByRole("button", { name: "取消" });
    expect(cancelBtn).toBeInTheDocument();

    fireEvent.click(cancelBtn);

    await waitFor(() => {
      expect(screen.getByText("已取消")).toBeInTheDocument();
    });
    expect(cancelCalls).toEqual(["/api/v1/agent/chat/turns/req-cancel/control-cancel"]);
    expect(screen.getByText("已取消本次控制调整。")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "确认执行所选项" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "取消" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "刷新状态" })).not.toBeInTheDocument();
  });

  it("formats schedule objects, plain dicts, health summaries, and unchanged diffs without raw JSON", () => {
    const { container } = render(
      <ControlBatchCard
        requestId="req-fmt"
        type="control_confirmation"
        initial={{
          request_id: "req-fmt",
          scope: "schedule",
          diffs: [
            {
              op_id: "op-noop",
              domain: "operations",
              target: "pipelines.inbox_enabled",
              title: "消息响应管道开关",
              before: true,
              after: true,
            },
            {
              op_id: "op-sched-once",
              domain: "operations",
              target: "schedules.create",
              title: "创建定时自主运营",
              before: null,
              after: {
                kind: "once_window",
                label: "今晚私信时段",
                start_local: "2026-12-01 22:00",
                end_local: "2026-12-01 23:00",
                timezone: "Asia/Taipei",
                scope_inbox: true,
                scope_discovery: false,
                stop_on_end: false,
                session_override: { pipelines: { inbox_enabled: true } },
              },
            },
            {
              op_id: "op-sched-daily",
              domain: "operations",
              target: "schedules.create",
              title: "每日运营排班",
              before: null,
              after: {
                kind: "daily_window",
                label: "晚间运营",
                start_time: "20:00",
                end_time: "22:00",
                weekdays: [0, 4],
              },
            },
            {
              op_id: "op-sched-dur",
              domain: "operations",
              target: "schedules.create",
              title: "限时运营",
              before: null,
              after: {
                kind: "duration",
                duration_minutes: 45,
                timezone: "Asia/Taipei",
              },
            },
            {
              op_id: "op-health",
              domain: "system",
              target: "system.health",
              title: "系统健康与运行摘要",
              before: {
                model: { chat_model: "qwen3-omni", background_model: "qwen3-27b" },
                gateway: { connected: true, latency_ms: 15 },
                operations: { quotas: { used_per_hour: 1, max_per_hour: 5, used_per_day: 2, max_per_day: 20 } },
              },
              after: {
                model: { chat_model: "qwen3-omni", background_model: "qwen3-27b" },
                gateway: { connected: true, latency_ms: 15 },
                operations: { quotas: { used_per_hour: 1, max_per_hour: 5, used_per_day: 2, max_per_day: 20 } },
              },
            },
          ],
        }}
      />
    );

    const text = container.textContent || "";
    expect(text).not.toContain("{");
    expect(text).not.toContain("}");
    expect(text).not.toContain("开启 → 开启");
    expect(text).toContain("保持 开启");
    expect(text).toContain("今晚私信时段");
    expect(text).toContain("继续按基础设置运营");
    expect(text).toContain("2026-12-01 22:00 至 2026-12-01 23:00");
    expect(text).toContain("仅私信");
    expect(text).toContain("周一、周五 20:00–22:00");
    expect(text).toContain("持续 45 分钟");
    expect(text).toContain("网关正常 (15 ms)");
  });

  it("renders control_t2_confirmation capsule and requires explicit two-step confirmation", async () => {
    const confirmedBodies: unknown[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === "/api/v1/control/t2-approvals/apv-t2-1/challenge" && init?.method === "POST") {
          return Response.json({
            approval_id: "apv-t2-1",
            preview_version: "pv1234567890abcdef",
            after: true,
            second_confirm_token: "T2-FRESH-CHALLENGE",
          });
        }
        if (url === "/api/v1/control/t2-approvals/apv-t2-1/confirm" && init?.method === "POST") {
          confirmedBodies.push(JSON.parse(String(init.body)));
          return Response.json({
            approval_id: "apv-t2-1",
            status: "applied",
            domain: "operations",
            target: "browsing.top_level_auto_publish",
            title: "主评自动发布",
            risk_tier: "T2",
            scope: "persistent",
            before: false,
            after: true,
            preview_version: "pv1234567890abcdef",
            expires_at: Math.floor(Date.now() / 1000) + 180,
          });
        }
        return new Response("Not Found", { status: 404 });
      })
    );

    render(
      <ControlBatchCard
        requestId="req-t2-1"
        type="control_t2_confirmation"
        initial={{
          approval_id: "apv-t2-1",
          status: "pending",
          domain: "operations",
          target: "browsing.top_level_auto_publish",
          title: "主评自动发布",
          risk_tier: "T2",
          scope: "persistent",
          before: false,
          after: true,
          preview_version: "pv1234567890abcdef",
          expires_at: Math.floor(Date.now() / 1000) + 180,
          second_confirm_token: "",
        }}
      />
    );

    expect(screen.getByText("高风险开关二次确认")).toBeInTheDocument();
    expect(screen.getByText("风险 T2 · 永久设置")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "确认执行高风险变更" })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "进入高危二次确认" }));
    const confirmBtn = screen.getByRole("button", { name: "确认执行高风险变更" });
    expect(confirmBtn).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox", { name: /我已核对目标与风险/ }));
    expect(confirmBtn).toBeEnabled();
    fireEvent.click(confirmBtn);

    expect(await screen.findByText("已二次确认生效")).toBeInTheDocument();
    expect(confirmedBodies).toEqual([
      {
        preview_version: "pv1234567890abcdef",
        expected_value: true,
        confirm_token: "T2-FRESH-CHALLENGE",
      },
    ]);
  });
});
