import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { BackupRotationPanel } from "./BackupRotationPanel";

const path = "/api/v1/system/backup-rotation";
const policy = { enabled: false, latest: 2, daily: 7, weekly: 4, monthly: 3 };
const policy_fields = [
  { key: "latest", label: "最近备份份数", minimum: 2, maximum: 20 },
  { key: "daily", label: "每日回退点（天）", minimum: 0, maximum: 31 },
  { key: "weekly", label: "每周回退点（周）", minimum: 0, maximum: 12 },
  { key: "monthly", label: "每月回退点（月）", minimum: 0, maximum: 12 },
];
const backup = {
  id: "01234567-20260101T100000Z",
  created_at: 1767261600, revision: "01234567", size: 1048576,
  compressed: false, verified: true, pinned: false, problem: "",
  action: "remove", reason: "已超过保留期",
};
const protectedBackup = {
  ...backup, id: "abcd1234-20260102T100000Z",
  revision: "abcd1234", created_at: backup.created_at + 86400,
  pinned: true, action: "keep", reason: "号主保护", compressed: true, size: 2048,
};
const status = {
  available: true, name: "部署回退点", policy, policy_fields, items: [backup, protectedBackup],
  total_bytes: 1050624, busy: false, last_run: null, report: "", error: null, revision: "initial",
};

const json = (value: unknown, code = 200) => new Response(JSON.stringify(value), { status: code });
const preview = (overrides = {}) => ({
  token: "plan", expires_at: Date.now() / 1000 + 30, description: "按照当前策略进行操作。",
  remove_ids: [], reclaimable_bytes: 0, ...overrides,
});

function mockPanel(initial = status) {
  const fetch = vi.fn(async (_url: RequestInfo | URL, _init?: RequestInit) => json(initial));
  vi.stubGlobal("fetch", fetch);
  render(<BackupRotationPanel />);
  return fetch;
}

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("previews the persistent policy and reads back the applied state", async () => {
  const fetch = mockPanel();
  const latest = await screen.findByRole("spinbutton", { name: "最近备份份数" });
  const automatic = screen.getByRole("checkbox", { name: "启用自动轮转" });
  const policyButton = screen.getByRole("button", { name: "预览策略变更" });
  const rotation = screen.getByRole("button", { name: "预览轮转与清理" });
  expect(policyButton).toBeDisabled();
  expect(automatic).not.toBeChecked();
  fireEvent.change(latest, { target: { value: "3" } });
  fireEvent.click(automatic);
  expect(rotation).toBeDisabled();
  fetch.mockClear();
  fetch.mockResolvedValueOnce(json(preview({ remove_ids: [backup.id], reclaimable_bytes: backup.size }))).mockResolvedValueOnce(json({
    ...status, policy: { ...policy, latest: 3, enabled: true }, revision: "policy-saved",
  }));
  fireEvent.click(policyButton);
  const confirmation = await screen.findByRole("group", { name: "备份操作确认" });
  expect(confirmation).toHaveTextContent("自动轮转 启用");
  expect(confirmation).toHaveTextContent("最近备份份数 3");
  expect(confirmation).toHaveTextContent(backup.id);
  expect(confirmation).toHaveTextContent("保存时不会删除");
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(latest).toBeDisabled();
  fireEvent.click(within(confirmation).getByRole("button", { name: "确认保存策略" }));
  expect(await screen.findByText("备份策略已保存。")).toBeVisible();
  expect(screen.getByText(/自动轮转已启用/)).toBeVisible();
  expect(latest).toHaveValue(3);
  expect(automatic).toBeChecked();
  expect(rotation).toBeEnabled();
  expect(policyButton).toBeDisabled();
  expect(fetch.mock.calls.map(([url, init]) => [url, JSON.parse(String(init?.body))])).toEqual([
    [path + "/preview", { action: "policy", revision: "initial", policy: { ...policy, latest: 3, enabled: true } }],
    [path + "/apply", { token: "plan", confirm: true }],
  ]);
});

it("retains draft on refresh and detects a competing policy edit", async () => {
  const fetch = mockPanel();
  const latest = await screen.findByRole("spinbutton", { name: "最近备份份数" });
  const save = screen.getByRole("button", { name: "预览策略变更" });
  fireEvent.change(latest, { target: { value: "3" } });
  fetch.mockResolvedValueOnce(json({
    ...status, policy: { ...policy, latest: 4 }, revision: "changed",
  }));
  fireEvent.click(screen.getByRole("button", { name: "刷新备份" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("策略已由其他入口更新");
  expect(latest).toHaveValue(3);
  expect(save).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "恢复当前策略" }));
  expect(latest).toHaveValue(4);
  expect(screen.queryByRole("alert")).toBeNull();
});

it("uses current service field metadata for both controls and submission validation", async () => {
  const fetch = mockPanel({
    ...status,
    policy_fields: policy_fields.map((field) => field.key === "latest"
      ? { ...field, label: "服务端最近备份", maximum: 3 }
      : field),
  });
  const latest = await screen.findByRole("spinbutton", { name: "服务端最近备份" });
  expect(latest).toHaveAttribute("max", "3");
  expect(latest).toHaveAttribute("min", "2");
  fireEvent.change(latest, { target: { value: "4" } });
  expect(latest).not.toBeValid();
  fireEvent.submit(latest.closest("form")!);
  expect(screen.getByRole("alert")).toHaveTextContent("请为服务端最近备份填写 2–3 范围内的整数");
  expect(fetch.mock.calls.map(([url]) => url)).toEqual([path]);
  fireEvent.change(latest, { target: { value: "3" } });
  fetch.mockResolvedValueOnce(json(preview()));
  fireEvent.click(screen.getByRole("button", { name: "预览策略变更" }));
  const confirmation = await screen.findByRole("group", { name: "备份操作确认" });
  expect(confirmation).toHaveTextContent("服务端最近备份 3");
  expect(fetch.mock.calls.at(-1)?.[1]?.body).toContain('"latest":3');
});

it("requires complete policy metadata before enabling backup actions", async () => {
  const fetch = mockPanel({ ...status, policy_fields: policy_fields.slice(1) });
  expect(await screen.findByRole("alert")).toHaveTextContent("未收到完整的备份策略字段");
  expect(screen.queryByRole("button", { name: "预览轮转与清理" })).toBeNull();
  fetch.mockResolvedValueOnce(json(status));
  fireEvent.click(screen.getByRole("button", { name: "刷新备份" }));
  expect(await screen.findByRole("button", { name: "预览轮转与清理" })).toBeEnabled();
});

it("protects through a versioned plan and requests explicit confirmation to unprotect", async () => {
  const fetch = mockPanel();
  const row = within(await screen.findByRole("region", { name: backup.id }));
  expect(screen.getByText(/占用/)).toHaveTextContent("1.0 MiB");
  expect(within(screen.getByRole("region", { name: protectedBackup.id })).getByText(/已压缩/)).toHaveTextContent("已保护");
  fetch.mockClear();
  fetch.mockResolvedValueOnce(json(preview())).mockResolvedValueOnce(json({
    ...status, items: [{ ...backup, pinned: true, action: "keep" }, protectedBackup], revision: "pinned",
  }));
  fireEvent.click(row.getByRole("button", { name: "保护回退点" }));
  expect(await row.findByRole("button", { name: "取消保护" })).toBeEnabled();
  expect(fetch.mock.calls.map(([url, init]) => [url, JSON.parse(String(init?.body))])).toEqual([
    [path + "/preview", { action: "pin", id: backup.id, revision: "initial" }],
    [path + "/apply", { token: "plan", confirm: true }],
  ]);
  fetch.mockClear();
  fetch.mockResolvedValueOnce(json(preview({ token: "unpin" })));
  fireEvent.click(row.getByRole("button", { name: "取消保护" }));
  let confirmation = await screen.findByRole("group", { name: "备份操作确认" });
  expect(confirmation).toHaveTextContent("将按保留策略参与后续轮转");
  expect(fetch).toHaveBeenCalledTimes(1);
  fireEvent.click(within(confirmation).getByRole("button", { name: "取消" }));
  expect(fetch).toHaveBeenCalledTimes(1);
  fetch.mockResolvedValueOnce(json(preview({ token: "retry" }))).mockResolvedValueOnce(json(status));
  fireEvent.click(row.getByRole("button", { name: "取消保护" }));
  confirmation = await screen.findByRole("group", { name: "备份操作确认" });
  fireEvent.click(within(confirmation).getByRole("button", { name: "确认取消保护" }));
  expect(await row.findByRole("button", { name: "保护回退点" })).toBeEnabled();
  expect(fetch.mock.calls[1]?.[1]?.body).toContain('"revision":"pinned"');
  expect(fetch.mock.calls[2]?.[1]?.body).toBe('{"token":"retry","confirm":true}');
});

it("shows exact cleanup candidates, expires plans and refreshes through background rotation", async () => {
  const fetch = mockPanel();
  const rotate = await screen.findByRole("button", { name: "预览轮转与清理" });
  await screen.findByText(/占用/);
  vi.useFakeTimers();
  fetch.mockClear();
  const plan = { remove_ids: [backup.id], reclaimable_bytes: backup.size };
  fetch.mockResolvedValueOnce(json(preview(plan)));
  await act(async () => { fireEvent.click(rotate); });
  let confirmation = screen.getByRole("group", { name: "备份操作确认" });
  expect(confirmation).toHaveTextContent(backup.id);
  expect(confirmation).not.toHaveTextContent(protectedBackup.id);
  expect(confirmation).toHaveTextContent("预计清理 1 份备份，可释放 1.0 MiB");
  expect(confirmation).toHaveTextContent("备份清理后无法撤销");
  expect(rotate).toBeDisabled();
  await act(async () => { await vi.advanceTimersByTimeAsync(31_000); });
  expect(screen.queryByRole("group", { name: "备份操作确认" })).toBeNull();
  expect(screen.getByRole("alert")).toHaveTextContent("预览已过期");
  expect(fetch).toHaveBeenCalledTimes(1);
  fetch.mockResolvedValueOnce(json(preview({ ...plan, token: "new" })))
    .mockResolvedValueOnce(json({ ...status, busy: true, revision: "rotating" }))
    .mockResolvedValueOnce(json({
      ...status, items: [protectedBackup], total_bytes: protectedBackup.size,
      report: "已清理 1 份备份", revision: "rotated",
    }));
  await act(async () => { fireEvent.click(rotate); });
  confirmation = screen.getByRole("group", { name: "备份操作确认" });
  const confirm = within(confirmation).getByRole("button", { name: "确认轮转" });
  await act(async () => { fireEvent.click(confirm); fireEvent.click(confirm); });
  expect(screen.getByRole("status")).toHaveTextContent("后台正在轮转");
  expect(rotate).toBeDisabled();
  await act(async () => { await vi.advanceTimersByTimeAsync(2500); });
  expect(screen.getByText("已清理 1 份备份")).toBeVisible();
  expect(screen.queryByRole("region", { name: backup.id })).toBeNull();
  expect(rotate).toBeEnabled();
  expect(fetch.mock.calls.filter(([url]) => url === path + "/apply")).toHaveLength(1);
  expect(fetch.mock.calls.at(-1)?.[0]).toBe(path);
});

it("rejects stale confirmations and disables operations when status is unavailable", async () => {
  const fetch = mockPanel();
  const rotate = await screen.findByRole("button", { name: "预览轮转与清理" });
  await screen.findByText(/占用/);
  fetch.mockClear();
  fetch.mockResolvedValueOnce(json(preview())).mockResolvedValueOnce(json({ detail: "范围已变化" }, 409))
    .mockRejectedValueOnce(new Error("读取中断"));
  fireEvent.click(rotate);
  const confirmation = await screen.findByRole("group", { name: "备份操作确认" });
  fireEvent.click(within(confirmation).getByRole("button", { name: "确认轮转" }));
  expect(await screen.findByText(/读取中断/)).toBeVisible();
  expect(screen.getByText(/范围已变化/)).toBeVisible();
  expect(rotate).toBeDisabled();
  expect(fetch.mock.calls.filter(([url]) => url === path + "/apply")).toHaveLength(1);
  expect(screen.queryByRole("group", { name: "备份操作确认" })).toBeNull();
  fetch.mockResolvedValueOnce(json({ ...status, available: false, policy_fields: [], items: [], error: "备份目录未配置" }));
  fireEvent.click(screen.getByRole("button", { name: "刷新备份" }));
  expect(await screen.findByText("工作站备份目录当前不可用。")).toBeVisible();
  expect(screen.getByRole("alert")).toHaveTextContent("备份目录未配置");
  expect(screen.queryByRole("button", { name: "预览轮转与清理" })).toBeNull();
});
