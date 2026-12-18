import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AgendaSummary } from "@/shared/operations/AgendaSummary";
import { agendaFixture } from "@/shared/operations/agenda.fixture";
import { refreshAgenda, type AgendaStatus, type AgendaUpdate } from "@/shared/operations/agenda";
import { operationsStore } from "@/shared/operations/operationsStore";
import { dispatchControlSync } from "@/shared/ui/SessionOverrideBanner";
import { AgendaPanel } from "./AgendaPanel";

function setup() {
  let current = agendaFixture();
  const writes: { url: string; body: unknown }[] = [];
  let rejectNext = false;
  const fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url === "/api/v1/operations/automation") return Response.json({ state: "running" });
    if (init?.method === "PUT" || init?.method === "POST") {
      const body = JSON.parse(String(init.body));
      writes.push({ url, body });
      if (rejectNext) {
        rejectNext = false;
        return Response.json({ detail: "场次时间重叠" }, { status: 409 });
      }
      if (url.endsWith("/skip")) {
        current = { ...current, revision: "r3", windows: [], current: "", reason: "已让出时间" };
      } else {
        const update = body as AgendaUpdate;
        current = {
          ...current, revision: "r2", policy: update.policy, paused: update.policy.paused,
          activities: current.activities.map((item) => ({ ...item, mode: update.policy.modes?.[item.id] ?? item.mode })),
          windows: (update.policy.windows ?? []).map((slot) => ({
            ...slot, status: "待执行", occurrence: slot.id + "-1", reason: "", source: "agenda", start_at: null, end_at: null,
          })),
        };
      }
    }
    return Response.json(current);
  });
  vi.stubGlobal("fetch", fetcher);
  const result = render(<><AgendaSummary /><AgendaPanel /></>);
  return {
    ...result,
    fetcher,
    writes,
    update: (patch: Partial<AgendaStatus>) => { current = { ...current, ...patch }; },
    fail: () => { rejectNext = true; },
  };
}

afterEach(() => {
  cleanup();
  operationsStore.reset();
  vi.unstubAllGlobals();
});

describe("共享日程", () => {
  it("shares one read, uses plugin offers and server bounds, saves and skips a dated slot", async () => {
    const user = userEvent.setup();
    const { fetcher, writes, container } = setup();
    expect(await screen.findByText("恢复点 草图")).toBeInTheDocument();
    expect(screen.getByText("资源 画板")).toBeInTheDocument();
    expect(screen.getByText("频道未启用")).toBeInTheDocument();
    expect(fetcher).toHaveBeenCalledTimes(1);
    const summary = container.querySelector("[data-agenda-summary]");
    expect(summary).toHaveTextContent("绘画 · 停止探索，继续收件");
    await user.click(screen.getByRole("button", { name: "编辑日程" }));
    const late = screen.getByLabelText("system.agenda.late_minutes");
    expect(late).toHaveAttribute("min", "2");
    expect(late).toHaveAttribute("max", "75");
    fireEvent.change(late, { target: { value: "42" } });
    await user.selectOptions(screen.getByLabelText("闲聊"), "auto");
    await user.click(screen.getByRole("button", { name: "添加固定场次" }));
    expect(screen.getByLabelText("system.agenda_window.start_time")).toHaveValue("21:10");
    expect(screen.getByText("本场将在次日结束。")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "周三" }));
    await user.type(screen.getByLabelText("system.agenda_window.label"), "夜间创作");
    await user.selectOptions(screen.getByLabelText("场次类型"), "once");
    expect(screen.getByLabelText("system.agenda_window.date")).toHaveValue("2026-12-02");
    await user.click(screen.getByRole("button", { name: "保存日程" }));
    expect(await screen.findByText("日程已保存")).toBeInTheDocument();
    const id = (writes[0].body as AgendaUpdate).policy.windows?.[0].id;
    expect(id).toBeTruthy();
    expect(id).not.toEqual("new");
    expect(writes[0]).toEqual({
      url: "/api/v1/operations/automation/agenda",
      body: {
        revision: "r1",
        policy: {
          ...agendaFixture().policy, late_minutes: 42, modes: { painting: "auto", chat: "auto" },
          windows: [{ ...agendaFixture().window_defaults, id, label: "夜间创作", date: "2026-12-02", weekdays: [] }],
        },
      },
    });
    expect(screen.getByText("夜间创作")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "跳过本次" }));
    expect(await screen.findByText("已让出时间")).toBeInTheDocument();
    expect(writes[1]).toEqual({
      url: "/api/v1/operations/automation/agenda/skip", body: { revision: "r2", occurrence: id + "-1" },
    });
    expect(summary).toHaveTextContent("空闲");
  });

  it("keeps failed changes editable, discards them on cancel, then blocks a stale revision", async () => {
    const user = userEvent.setup();
    const { fail, writes, update, container } = setup();
    await user.click(await screen.findByRole("button", { name: "编辑日程" }));
    const sleep = screen.getByLabelText("system.agenda.sleep_start");
    fireEvent.change(sleep, { target: { value: "21:45" } });
    fail();
    await user.click(screen.getByRole("button", { name: "保存日程" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("场次时间重叠");
    expect(sleep).toHaveValue("21:45");
    await user.click(screen.getByRole("button", { name: "取消编辑" }));
    expect(screen.getByText(/22:30 就寝/)).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    await user.click(screen.getByRole("button", { name: "编辑日程" }));
    update({ revision: "r2", operations_enabled: false, policy: { ...agendaFixture().policy, sleep_start: "23:40" } });
    await user.click(screen.getByRole("button", { name: "刷新日程" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("已在别处修改");
    expect(screen.getByRole("button", { name: "保存日程" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "取消编辑" }));
    expect(screen.getByText(/23:40 就寝/)).toBeInTheDocument();
    expect(container.querySelector("[data-agenda-summary]")).toHaveTextContent("运营已停止");
    expect(writes).toHaveLength(1);
  });

  it("preserves weekly slots while disabled and reconciles chat updates without a stale GET winning", async () => {
    const user = userEvent.setup();
    const { fetcher, writes, update, container } = setup();
    await user.click(await screen.findByRole("button", { name: "编辑日程" }));
    await user.click(screen.getByRole("button", { name: "添加固定场次" }));
    await user.click(screen.getByRole("button", { name: "周四" }));
    await user.click(screen.getByLabelText("system.agenda_window.enabled"));
    await user.click(screen.getByLabelText("system.agenda.paused"));
    let resolve!: (res: Response) => void;
    fetcher.mockImplementationOnce(() => new Promise<Response>((done) => { resolve = done; }));
    let oldRead!: Promise<void>;
    act(() => { oldRead = refreshAgenda(); });
    await user.click(screen.getByRole("button", { name: "保存日程" }));
    expect(await screen.findByText("日程已保存")).toBeInTheDocument();
    expect((writes[0].body as AgendaUpdate).policy.windows?.[0]).toMatchObject({ weekdays: [3], enabled: false });
    await act(async () => {
      resolve(Response.json(agendaFixture()));
      await oldRead;
    });
    const summary = container.querySelector("[data-agenda-summary]");
    expect(summary).toHaveTextContent("日程已暂停");
    update({ discovery: true, inbox: true });
    act(() => dispatchControlSync({ domain: "operations", refresh: true }));
    await waitFor(() => expect(summary).toHaveTextContent("探索与收件"));
  });
});
