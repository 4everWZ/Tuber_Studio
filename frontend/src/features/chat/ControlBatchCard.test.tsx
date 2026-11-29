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
});
