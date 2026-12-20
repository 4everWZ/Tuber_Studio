import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { TaskSubagentPanel } from "./TaskSubagentPanel";
import type { AgentTask, SubagentBudget } from "./types";

afterEach(() => vi.unstubAllGlobals());

it("configures a parent budget, creates a scoped child and opens its activity", async () => {
  const caps = { model_calls: 8, input_tokens: 1000, output_tokens: 600 };
  const empty = { model_calls: 0, input_tokens: 0, output_tokens: 0 };
  const budget: SubagentBudget = { caps, used: empty, reserved: empty, available: caps,
    read_tools: ["web_page"], source_steps: [{id: "s1", tool: "web_page", label: "Original page"}], children: [] };
  const parent: AgentTask = { id: "root", revision: 1, status: "waiting", goal: "核对公开信息", steps: [] };
  const allocation = { model_calls: 2, input_tokens: 300, output_tokens: 120 };
  const calls: Array<{ url: string; body: unknown }> = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    calls.push({ url: String(input), body: JSON.parse(String(init?.body)) });
    return Response.json({ ...parent, subagent_budget: String(input).endsWith("/subagents") ? {
      ...budget, reserved: allocation, children: [{ id: "child", goal: "核对原页", status: "queued", revision: 1,
        budget: allocation, used: empty, released: false, read_tools: ["web_page"] }],
    } : budget });
  }));
  const updated = vi.fn<(task: AgentTask) => void>();
  const opened = vi.fn();
  const { rerender } = render(<TaskSubagentPanel task={parent} onUpdated={updated} onOpenTask={opened} />);
  fireEvent.click(screen.getByRole("button", { name: "分配子代理预算" }));
  for (const [label, value] of [["模型调用", 8], ["输入 Token", 1000], ["输出 Token", 600]] as const) {
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  }
  fireEvent.click(screen.getByRole("button", { name: "保存父任务总预算" }));
  await waitFor(() => expect(updated).toHaveBeenCalledTimes(1));
  expect(calls[0].body).toEqual({ revision: 1, budget: caps });
  rerender(<TaskSubagentPanel task={updated.mock.calls[0][0]} onUpdated={updated} onOpenTask={opened} />);
  fireEvent.click(screen.getByRole("button", { name: "新增子代理" }));
  fireEvent.change(screen.getByLabelText("子任务目标"), { target: { value: "核对原页" } });
  for (const [label, value] of [["模型调用", 2], ["输入 Token", 300], ["输出 Token", 120]] as const) {
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  }
  fireEvent.click(screen.getByLabelText("web_page"));
  fireEvent.click(screen.getByLabelText("Original page"));
  fireEvent.click(screen.getByRole("button", { name: "创建子代理" }));
  await waitFor(() => expect(updated).toHaveBeenCalledTimes(2));
  expect(calls[1].body).toMatchObject({ revision: 1, child: { goal: "核对原页", budget: allocation,
    read_tools: ["web_page"], source_steps: ["s1"] } });
  rerender(<TaskSubagentPanel task={updated.mock.calls[1][0]} onUpdated={updated} onOpenTask={opened} />);
  fireEvent.click(screen.getByRole("button", { name: "核对原页 · 等待执行" }));
  expect(opened).toHaveBeenCalledWith("child");
});
