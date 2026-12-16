import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { parseHashRoute } from "@/shell/navigation";
import { operationsStore } from "@/shared/operations/operationsStore";
import { CommentsPage } from "./CommentsPage";
import { formatRelationshipSummary } from "./relationshipSummary";
import { UserMemoryModal } from "./UserMemoryModal";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("formatRelationshipSummary & discrete relationship UI", () => {
  beforeEach(() => {
    operationsStore.reset();
    if (!HTMLDialogElement.prototype.showModal) {
      HTMLDialogElement.prototype.showModal = function showModal(this: HTMLDialogElement) {
        this.setAttribute("open", "");
      };
    }
    if (!HTMLDialogElement.prototype.close) {
      HTMLDialogElement.prototype.close = function close(this: HTMLDialogElement) {
        this.removeAttribute("open");
      };
    }
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    operationsStore.reset();
  });

  it("formats discrete fields cleanly and tolerates missing optional fields", () => {
    expect(formatRelationshipSummary(null)).toBe("");
    expect(formatRelationshipSummary({})).toBe("");
    expect(formatRelationshipSummary({ stage: "熟悉", tier: "FAMILIAR" })).toBe("熟悉 (FAMILIAR)");
    expect(formatRelationshipSummary({ stage: "认识" })).toBe("认识");
    expect(
      formatRelationshipSummary({
        tier: "CLOSE",
        stage: "亲近",
        verified_sessions: 12,
        verified_beliefs: [
          { belief_id: "b1", subject: "speaker", claim: "常驻老粉", status: "verified" },
        ],
        strategy_hint: "高度信赖、松弛坦诚地配合与接梗",
      })
    ).toBe("亲近 (CLOSE) · 已核实会话 12 次 · 已核实认知 1 条 · 策略：高度信赖、松弛坦诚地配合与接梗");
  });

  it("renders discrete relationship summary in UserMemoryModal without affinity / 100", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.startsWith("/api/v1/persona/user-memory/bilibili/u-1")) {
          return jsonResponse({
            personalization_enabled: true,
            nickname: "小鱼",
            preferences: [],
            important_events: [],
            tier: "ACQUAINTANCE",
            stage: "认识",
            verified_sessions: 3,
            strategy_hint: "温和熟稔、轻度傲娇接梗",
            verified_beliefs: [],
            last_interaction_at: 1700000000,
          });
        }
        return jsonResponse({});
      })
    );

    const { container } = render(
      <UserMemoryModal
        target={{
          platform: "bilibili",
          userId: "u-1",
          accountId: "acc-1",
          characterId: "feiyu",
          characterName: "大肥鱼",
          name: "测试粉丝",
        }}
        onClose={vi.fn()}
      />
    );

    await waitFor(() => {
      const summary = container.querySelector("[data-summary]")?.textContent || "";
      expect(summary).toContain("关系阶段 认识 (ACQUAINTANCE)");
      expect(summary).toContain("已核实会话 3 次");
      expect(summary).toContain("策略：温和熟稔、轻度傲娇接梗");
      expect(summary).not.toContain("/ 100");
      expect(summary).not.toContain("好感度");
    });
  });

  it("renders discrete relationship in CommentsPage and falls back when empty", async () => {
    const user = userEvent.setup();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === "/api/v1/operations/automation") {
          return jsonResponse({ state: "off", character: { id: "feiyu", name: "大肥鱼" } });
        }
        if (url.startsWith("/api/v1/operations/comments/workbench")) {
          return jsonResponse({ items: [], total: 0 });
        }
        if (url.startsWith("/api/v1/operations/comments/tasks")) {
          return jsonResponse([]);
        }
        if (url.startsWith("/api/v1/operations/comments")) {
          return jsonResponse([
            {
              id: 1,
              comment_id: "c-1",
              video_id: "BV1rel",
              platform: "bilibili",
              platform_user_id: "u-1",
              display_name: "老粉",
              content: "支持大肥鱼",
              relationship: {
                tier: "FAMILIAR",
                stage: "熟悉",
                verified_sessions: 6,
                strategy_hint: "像老友般松弛接梗自嘲",
              },
              relationship_account_id: "acc-1",
              draft: null,
            },
            {
              id: 2,
              comment_id: "c-2",
              video_id: "BV1rel",
              platform: "bilibili",
              platform_user_id: "u-2",
              display_name: "关闭个性化粉丝",
              content: "路过看看",
              relationship: {},
              relationship_account_id: "acc-1",
              draft: null,
            },
          ]);
        }
        return jsonResponse({});
      })
    );

    render(<CommentsPage route={parseHashRoute("#comments/sources")} />);

    const commentBtn = await screen.findByRole("button", { name: "支持大肥鱼" });
    await user.click(commentBtn);

    expect(await screen.findByText(/老粉：支持大肥鱼/)).toBeInTheDocument();
    expect(
      screen.getByText("熟悉 (FAMILIAR) · 已核实会话 6 次 · 策略：像老友般松弛接梗自嘲")
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "路过看看" }));
    expect(await screen.findByText(/关闭个性化粉丝：路过看看/)).toBeInTheDocument();
    expect(screen.getByText("个性化未启用")).toBeInTheDocument();
  });
});
