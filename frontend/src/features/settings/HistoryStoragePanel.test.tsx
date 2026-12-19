import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { HistoryStoragePanel } from "./HistoryStoragePanel";

const path = "/api/v1/system/history-storage";
const domain = {
  id: "tasks", name: "任务记录", eligible: 8, archived: 3, prunable: 2,
  original_bytes: 8192, stored_bytes: 2048, error: null,
};
const status = {
  database_bytes: 1048576, reusable_bytes: 4096, wal_bytes: 1024,
  hot_days: 14, automatic: true, last_run: null, busy: false, error: null,
  items: [domain, { ...domain, id: "empty", name: "空记录", eligible: 0, archived: 0, prunable: 0 }],
};
const json = (value: unknown, code = 200) => new Response(JSON.stringify(value), { status: code });
const preview = () => ({
  token: "specific-plan", expires_at: Date.now() / 1000 + 30, count: 2,
  description: "仅删除过期的重复索引，保留来源和回执。",
});

function mockStorage() {
  const fetch = vi.fn(async (_url: RequestInfo | URL, _init?: RequestInit) => json(status));
  vi.stubGlobal("fetch", fetch);
  render(<HistoryStoragePanel />);
  return fetch;
}

async function buttons() {
  const row = within(await screen.findByRole("region", { name: domain.name }));
  return {
    archive: row.getByRole("button", { name: "归档" }),
    restore: row.getByRole("button", { name: "恢复" }),
    prune: row.getByRole("button", { name: "预览清理" }),
  };
}

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("keeps reusable space distinct from the physical file and refreshes both reversible actions", async () => {
  const fetch = mockStorage();
  const { archive, restore } = await buttons();
  expect(screen.getByText(/最近 14 天/)).toHaveTextContent("不自动删除");
  expect(screen.getByText(/最近 14 天/)).toHaveTextContent("暂停自动归档 14 天");
  expect(screen.getByText(/数据库文件/)).toHaveTextContent("数据库文件 1.0 MiB · 其中可复用 4.0 KiB");
  expect(screen.getByText(/归档前/)).toHaveTextContent("归档后 2.0 KiB");
  for (const button of within(screen.getByRole("region", { name: "空记录" })).getAllByRole("button")) {
    expect(button).toBeDisabled();
  }
  for (const [action, button] of [["archive", archive], ["restore", restore]] as const) {
    fetch.mockClear();
    fetch.mockResolvedValueOnce(json(preview())).mockResolvedValueOnce(json({ processed: 1 }))
      .mockResolvedValueOnce(json({ ...status, items: [{ ...domain, eligible: action === "archive" ? 7 : 8 }] }));
    fireEvent.click(button);
    fireEvent.click(button);
    expect(archive).toBeDisabled();
    expect(restore).toBeDisabled();
    expect(await screen.findByText(/本次.*已处理 1 条/)).toBeVisible();
    expect(screen.getByText(action === "archive" ? /可归档 7 条/ : /可归档 8 条/)).toBeVisible();
    expect(fetch.mock.calls.map(([url, init]) => [url, init?.method, init?.body && JSON.parse(String(init.body))]))
      .toEqual([
        [path + "/preview", "POST", { domain: domain.id, action }],
        [path + "/apply", "POST", { token: "specific-plan", confirm: true }],
        [path, "GET", undefined],
      ]);
  }
});

it("requires a fresh scoped preview before pruning and never retries a conflicting submission", async () => {
  const fetch = mockStorage();
  const { archive, prune } = await buttons();
  fetch.mockClear();
  fetch.mockResolvedValueOnce(json(preview()));
  fireEvent.click(prune);
  expect(await screen.findByRole("group", { name: "清理确认" })).toHaveTextContent(preview().description);
  expect(archive).toBeDisabled();
  expect(fetch).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByText("取消"));
  expect(fetch).toHaveBeenCalledTimes(1);
  fetch.mockResolvedValueOnce(json({ ...preview(), token: "new", count: 1 }))
    .mockResolvedValueOnce(json({ detail: "范围已变化" }, 409));
  fireEvent.click(prune);
  expect(await screen.findByText(/将清理任务记录中的 1 条/)).toBeVisible();
  fireEvent.click(screen.getByText("确认清理"));
  expect(await screen.findByRole("alert")).toHaveTextContent("范围已变化");
  expect(screen.queryByText("确认清理")).toBeNull();
  expect(fetch.mock.calls.filter(([url]) => url === path + "/apply").map(([, init]) => JSON.parse(String(init?.body))))
    .toEqual([{ token: "new", confirm: true }]);
  expect(fetch.mock.calls.at(-1)?.[0]).toBe(path);
});

it("expires pending cleanups, skips empty previews and follows a background operation to completion", async () => {
  const fetch = mockStorage();
  const { archive, prune } = await buttons();
  vi.useFakeTimers();
  fetch.mockClear();
  fetch.mockResolvedValueOnce(json(preview()));
  await act(async () => { fireEvent.click(prune); });
  await act(async () => { await vi.advanceTimersByTimeAsync(31_000); });
  expect(screen.queryByText("确认清理")).toBeNull();
  expect(screen.getByRole("alert")).toHaveTextContent("预览已过期");
  fetch.mockResolvedValueOnce(json({ ...preview(), count: 0 }));
  await act(async () => { fireEvent.click(archive); });
  expect(screen.getByRole("status")).toHaveTextContent("暂无可归档");
  expect(fetch.mock.calls.some(([url]) => url === path + "/apply")).toBe(false);
  fetch.mockResolvedValueOnce(json(preview())).mockResolvedValueOnce(json({ processed: 2 }))
    .mockResolvedValueOnce(json({ ...status, busy: true }))
    .mockResolvedValueOnce(json({ ...status, items: [{ ...domain, prunable: 0 }] }));
  await act(async () => { fireEvent.click(prune); });
  await act(async () => { fireEvent.click(screen.getByText("确认清理")); });
  expect(screen.getByRole("status")).toHaveTextContent("后台正在处理");
  expect(archive).toBeDisabled();
  await act(async () => { await vi.advanceTimersByTimeAsync(2500); });
  expect(screen.getByRole("status")).toHaveTextContent("本次清理已处理 2 条");
  expect(archive).toBeEnabled();
  expect(prune).toBeDisabled();
});

it("blocks stale actions after failed refresh and isolates an unavailable domain", async () => {
  const fetch = mockStorage();
  const { archive } = await buttons();
  fetch.mockRejectedValueOnce(new Error("读取中断"));
  fireEvent.click(screen.getByText("刷新存储"));
  expect(await screen.findByRole("alert")).toHaveTextContent("读取中断");
  expect(archive).toBeDisabled();
  fetch.mockResolvedValueOnce(json({ ...status, automatic: false, items: [
    domain, { ...domain, id: "other", name: "其他记录", error: "索引损坏" },
  ] }));
  fireEvent.click(screen.getByText("刷新存储"));
  expect(await screen.findByText(/自动归档已关闭/)).toBeVisible();
  expect(archive).toBeEnabled();
  const other = within(screen.getByRole("region", { name: "其他记录" }));
  expect(other.getByRole("alert")).toHaveTextContent("索引损坏");
  expect(other.getByText("归档")).toBeDisabled();
});
