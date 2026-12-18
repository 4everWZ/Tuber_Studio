import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ResourceProposalCard, type ResourceProposal } from "./ResourceProposalCard";

const preview: ResourceProposal = {
  id: "proposal-1",
  plugin_id: "sample",
  resource_id: "one",
  title: "示例资源",
  status: "pending",
  goal: "修改一项内容",
  rationale: "使内容更加清楚",
  changes: [{ path: "text", label: "内容", before: "原内容", after: "新内容" }],
  impacts: ["下一次读取时生效"],
  revision: "",
  expected_revision: "r1",
  created_at: 1730000000,
  origin: "chat",
  feedback: "",
  undo_revision: "",
  batch_id: "",
};

describe("ResourceProposalCard", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("renders an unpersisted suggestion without asking for a grant", () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    render(<ResourceProposalCard initial={{ ...preview, status: "suggestion" }} />);
    expect(screen.getByText("原内容")).toBeVisible();
    expect(screen.getByText("新内容")).toBeVisible();
    expect(screen.getByText("设计建议")).toBeVisible();
    expect(screen.queryByRole("button", { name: "确认执行修改" })).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("uses the service for confirmation and feedback", async () => {
    const user = userEvent.setup();
    let stored = { ...preview };
    const updated = vi.fn();
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/confirm")) stored = { ...stored, status: "applied", revision: "r2" };
      if (url.endsWith("/feedback")) stored = { ...stored, feedback: JSON.parse(String(init?.body)).text };
      return Response.json(stored);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<ResourceProposalCard initial={preview} onUpdated={updated} />);
    const confirm = screen.getByRole("button", { name: "确认执行修改" });
    await user.click(confirm);
    await screen.findByText("已执行");
    expect(screen.queryByRole("button", { name: "确认执行修改" })).toBeNull();
    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith("/proposals/proposal-1/confirm"))).toBe(true);
    await user.type(screen.getByLabelText("效果反馈"), "读起来更自然");
    await user.click(screen.getByRole("button", { name: "记录反馈" }));
    await waitFor(() => expect(updated).toHaveBeenLastCalledWith(expect.objectContaining({ feedback: "读起来更自然" })));
  });
});
