import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { type ReplayStatus, type Asset, type Clip, type Recording, clipRange, segmentsFor } from "./model";
import { ReplayStudio } from "./ReplayStudio";

const recording: Recording = {
  id: "r", session_id: "night", started_at: 1797601200, expires_at: 1798033200,
  state: "ended", reason: "", duration_ms: 8000,
  segments: [
    { id: "s", asset_id: "a", state: "ready", reason: "", start_ms: 0, end_ms: 4000, url: "/api/v1/live/replays/media/a" },
    { id: "t", asset_id: "b", state: "ready", reason: "", start_ms: 4000, end_ms: 8000, url: "/api/v1/live/replays/media/b" },
  ],
  events: [
    { kind: "barrage", at_ms: 1000, speaker: "池鱼", text: "尾巴怎么这么大", emotion: "" },
    { kind: "speech", at_ms: 2200, speaker: "", text: "划水用呀", emotion: "平静" },
    { kind: "emotion", at_ms: 5100, speaker: "", text: "不耐烦", emotion: "不耐烦" },
    { kind: "speech", at_ms: 6050, speaker: "", text: "你们又问！", emotion: "气鼓鼓" },
  ],
  candidates: [{ id: "c", title: "第四次被问到尾巴", reason: "连续追问", state: "pending", start_ms: 1000, end_ms: 7000 }],
};

const asset: Asset = {
  id: "old", name: "原声高光.mp4", category: "clip", source: "夜场", state: "ready", size_bytes: 1048576,
  protected: true, can_protect: true, can_delete: false, references: [], expires_at: null, reclaimable: false,
};

function fixture(): ReplayStatus {
  return {
    revision: "one", session_id: "", streaming: null, player_connected: false,
    live_state: "stopped", warning: "", clips: [], recordings: [recording],
    max_drift_ms: 200, min_clip_ms: 1000, max_title_chars: 120,
    policy: { enabled: false, retention_days: 5, quota_gib: 50 },
    fields: ["enabled", "retention_days", "quota_gib"].map((key) => ({
      target: "system.replay." + key, title: "字段 " + key, kind: "field", settings_href: "#videos/replay",
      read_only: true, risk_tier: "T1", domain: "system", description: "",
      value_schema: key === "retention_days" ? { minimum: 2, maximum: 25 } : {},
    })),
    space: {
      revision: "space1", quota_bytes: 50 * 1024 ** 3, used_bytes: 1048576, reserved_bytes: 0,
      protected_bytes: 1048576, disk_free_bytes: 100 * 1024 ** 3, available_bytes: 50 * 1024 ** 3 - 1048576,
      over_quota_bytes: 0, missing_count: 0, unclassified_count: 0, reclaimable_bytes: 0,
      assets: [asset, { ...asset, id: "held", name: "源片", references: ["高光引用"], can_protect: false }],
    },
  };
}

function setup(showSpace = false, includeMedia = false) {
  const state = fixture();
  const writes: { url: string; body: unknown }[] = [];
  let failure = "";
  const fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (init?.body) {
      const body = JSON.parse(String(init.body));
      writes.push({ url, body });
      if (failure) {
        const err = failure;
        failure = "";
        return Response.json({ detail: err }, { status: 409 });
      }
      if (url.endsWith("/policy")) {
        state.policy = body.policy;
        state.revision = "two";
      }
      if (url.endsWith("/clips")) {
        const clip: Clip = {
          ...body, id: "clip" + state.clips.length,
          duration_ms: body.ranges
            ? body.ranges.reduce((sum: number, part: Clip) => sum + part.end_ms - part.start_ms, 0)
            : body.end_ms - body.start_ms,
          asset_id: "h", url: "/api/v1/live/replays/media/h", events: [
            { kind: "barrage", at_ms: 0, speaker: "池鱼", text: "切片从零计时", emotion: "" },
          ],
        };
        state.clips.unshift(clip);
      }
      if (url.endsWith("/discard")) {
        state.recordings = [{ ...recording, candidates: [] }];
      }
      if (url.endsWith("/protect")) {
        state.space.revision = "space2";
        state.space.assets[0] = { ...asset, protected: body.protected, can_delete: !body.protected };
      }
      if (url.endsWith("/cleanup")) {
        state.space.assets.shift();
        return Response.json({ removed: ["old"], skipped: [], freed_bytes: 1048576 });
      }
      if (url.endsWith("/from-highlight")) {
        return Response.json({ job: { id: "video_clip" } });
      }
    }
    return Response.json(includeMedia ? {
      ...state,
      recordings: state.recordings.map((item) => ({
        ...item,
        events: [...item.events, { kind: "media", at_ms: 7100, speaker: "", text: "音效：短反应", emotion: "" }],
      })),
    } : state);
  });
  vi.stubGlobal("fetch", fetcher);
  const result = render(<ReplayStudio showSpace={showSpace} />);
  return { ...result, writes, state, fail: (message: string) => { failure = message; } };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("录播与高光", () => {
  it("labels confirmed non-verbal media distinctly from existing spoken lines", async () => {
    const user = userEvent.setup();
    setup(false, true);
    await user.click(await screen.findByRole("button", { name: "查看并调整" }));
    expect(await screen.findByText("媒体播放")).toBeInTheDocument();
    expect(screen.getByText("音效：短反应")).toBeInTheDocument();
    expect(screen.getAllByText("已播台词").length).toBeGreaterThan(0);
  });

  it("creates an editable video from the saved highlight using the registered clip ID", async () => {
    const user = userEvent.setup();
    const { writes } = setup();
    await user.click(await screen.findByRole("button", { name: "查看并调整" }));
    await user.click(screen.getByRole("button", { name: "独立保存切片" }));
    await user.click(await screen.findByRole("button", { name: "转制原声视频工程" }));
    await waitFor(() => expect(window.location.hash).toBe("#videos/video_clip/edit"));
    expect(writes[1]).toEqual({
      url: "/api/v1/operations/videos/from-highlight", body: { clip_id: "clip0", title: "" },
    });
    window.location.hash = "";
  });
  it("uses declared settings, rejects stale edits, and binds capture to the saved value", async () => {
    const user = userEvent.setup();
    const { state, writes } = setup();
    expect(await screen.findByText("推流状态未知")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "录播设置" }));
    const input = screen.getByLabelText("字段 retention_days");
    expect(input).toHaveAttribute("min", "2");
    expect(input).toHaveAttribute("max", "25");
    expect(input).toHaveValue(5);
    fireEvent.change(input, { target: { value: "7" } });
    await user.click(screen.getByLabelText("字段 enabled"));
    await user.click(screen.getByRole("button", { name: "保存设置" }));
    expect(await screen.findByText("整场保留 7 天")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "开始录播" })).toBeDisabled();
    expect(writes).toEqual([{
      url: "/api/v1/live/replays/policy", body: { revision: "one", policy: { enabled: true, retention_days: 7, quota_gib: 50 } },
    }]);
    await user.click(screen.getByRole("button", { name: "录播设置" }));
    state.revision = "three";
    state.policy.retention_days = 8;
    await user.click(screen.getByRole("button", { name: "刷新录播" }));
    expect(await screen.findByText(/录播设置已在别处修改/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "保存设置" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "取消编辑" }));
    expect(screen.getByText("整场保留 8 天")).toBeInTheDocument();
  });

  it("maps absolute event time to local media time, recovers extraction errors and re-cuts a saved clip", async () => {
    const user = userEvent.setup();
    const { writes, fail, state } = setup();
    expect(await screen.findByLabelText("原声播放器")).toHaveAttribute("src", "/api/v1/live/replays/media/a");
    await user.click(screen.getByRole("button", { name: /你们又问/ }));
    const video = screen.getByLabelText("原声播放器") as HTMLVideoElement;
    expect(video).toHaveAttribute("src", "/api/v1/live/replays/media/b");
    fireEvent.loadedMetadata(video);
    expect(video.currentTime).toBeCloseTo(2.05);
    expect(screen.getByText("情绪 · 气鼓鼓")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "查看并调整" }));
    fireEvent.change(screen.getByLabelText("出点（秒）"), { target: { value: "6.751" } });
    fail("来源被占用");
    await user.click(screen.getByRole("button", { name: "独立保存切片" }));
    expect(await screen.findByText("来源被占用")).toBeInTheDocument();
    expect(screen.getByLabelText("出点（秒）")).toHaveValue(6.751);
    await user.click(screen.getByRole("button", { name: "独立保存切片" }));
    expect(await screen.findByText(/切片从零计时/)).toBeInTheDocument();
    expect(writes[1]).toEqual({
      url: "/api/v1/live/replays/clips",
      body: { recording_id: "r", candidate_id: "c", title: "第四次被问到尾巴", start_ms: 1000, end_ms: 6751 },
    });
    expect(screen.getByLabelText("原声播放器")).toHaveAttribute("src", "/api/v1/live/replays/media/h");
    state.recordings = [];
    await user.click(screen.getByRole("button", { name: "刷新录播" }));
    await user.click(screen.getByRole("button", { name: "重新选段" }));
    fireEvent.change(screen.getByLabelText("切片标题"), { target: { value: "复剪" } });
    fireEvent.change(screen.getByLabelText("出点（秒）"), { target: { value: "2.01" } });
    await user.click(screen.getByRole("button", { name: "独立保存切片" }));
    expect(writes[2].body).toEqual({
      recording_id: "clip0", candidate_id: "", title: "复剪", start_ms: 0, end_ms: 2010,
    });
    expect(await screen.findByText("来源切片 · 第四次被问到尾巴")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "查看来源" }));
    expect(screen.getByLabelText("选择录播或切片")).toHaveValue("clip-clip0");
  });

  it("preloads separate moments, checks each cut and preserves the three source times across a re-cut", async () => {
    const user = userEvent.setup();
    const { state, writes } = setup();
    const ranges = [
      { start_ms: 1000, end_ms: 2000 },
      { start_ms: 3400, end_ms: 4600 },
      { start_ms: 6000, end_ms: 7000 },
    ];
    const times = "00:01.000 – 00:02.000、00:03.400 – 00:04.600、00:06.000 – 00:07.000";
    const refresh = await screen.findByRole("button", { name: "刷新录播" });
    state.recordings = [{ ...recording, candidates: [{ ...recording.candidates[0], ranges }] }];
    await user.click(refresh);
    expect(await screen.findByText(times, { exact: false })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "查看并调整" }));
    expect(screen.getByLabelText("时段 2 入点（秒）")).toHaveValue(3.4);
    expect(screen.getByText("时长 00:03.200")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "时段 3 移除时段" }));
    await user.click(screen.getByRole("button", { name: "添加时段" }));
    const start = screen.getByLabelText("时段 3 入点（秒）");
    const end = screen.getByLabelText("时段 3 出点（秒）");
    const submit = screen.getByRole("button", { name: "独立保存切片" });
    fireEvent.change(start, { target: { value: "4" } });
    fireEvent.change(end, { target: { value: "7" } });
    expect(screen.getByText(/时段 3 .*不能重叠/)).toBeInTheDocument();
    expect(submit).toBeDisabled();
    fireEvent.change(start, { target: { value: "6.5" } });
    expect(screen.getByText(/时段 3 .*至少晚 1 秒/)).toBeInTheDocument();
    expect(submit).toBeDisabled();
    fireEvent.change(start, { target: { value: "6" } });
    await user.click(submit);
    expect(writes[0].body).toEqual({
      recording_id: "r", candidate_id: "c", title: "第四次被问到尾巴", start_ms: 1000, end_ms: 7000, ranges,
    });
    expect(await screen.findByText("原片区间 " + times)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "重新选段" }));
    fireEvent.change(screen.getByLabelText("出点（秒）"), { target: { value: "1" } });
    await user.click(screen.getByRole("button", { name: "添加时段" }));
    expect(screen.getByLabelText("时段 2 入点（秒）")).toHaveValue(1);
  });

  it("does not discard candidates without confirmation", async () => {
    const user = userEvent.setup();
    const { writes } = setup();
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
    const discard = await screen.findByRole("button", { name: "舍弃候选" });
    await user.click(discard);
    expect(writes).toHaveLength(0);
    await user.click(discard);
    expect(confirm).toHaveBeenCalledTimes(2);
    await waitFor(() => expect(screen.queryByRole("button", { name: "舍弃候选" })).not.toBeInTheDocument());
    expect(writes[0]).toEqual({
      url: "/api/v1/live/replays/discard", body: { recording_id: "r", candidate_id: "c" },
    });
  });

  it("uses the server's drift tolerance and rejects missing media between the selected boundaries", () => {
    const draft = { start: "0.8", end: "6", title: "test" };
    const parts = segmentsFor(recording);
    parts[1].start_ms += 90;
    expect(clipRange(draft, parts, fixture()).problem).toBe("");
    expect(clipRange(draft, parts, { ...fixture(), max_drift_ms: 80 }).problem).toMatch(/缺段/);
    parts[1].state = "missing";
    expect(clipRange(draft, parts, fixture()).problem).toMatch(/缺段/);
    expect(clipRange({ ...draft, end: "4" }, parts, fixture()).problem).toBe("");
  });

  it("guards referenced assets, invalidates stale selections, and scopes explicit cleanup to the chosen IDs", async () => {
    const user = userEvent.setup();
    const { writes, state } = setup(true);
    const file = await screen.findByLabelText("选择 原声高光.mp4");
    expect(file).toBeDisabled();
    expect(file).toHaveAccessibleDescription("解除保护后才能选择清理。");
    expect(screen.getByLabelText("选择 源片")).toHaveAccessibleDescription("仍有引用，不能清理。");
    expect(screen.getByLabelText("选择 源片")).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "解除保护" }));
    expect(writes[0]).toEqual({
      url: "/api/v1/live/replays/protect", body: { revision: "space1", asset_id: "old", protected: false },
    });
    await waitFor(() => expect(file).toBeEnabled());
    await user.click(file);
    state.space.revision = "space3";
    await user.click(screen.getByRole("button", { name: "刷新录播" }));
    expect(await screen.findByText(/空间状态已更新/)).toBeInTheDocument();
    expect(file).not.toBeChecked();
    await user.click(file);
    const clear = screen.getByRole("button", { name: "清理所选（1）" });
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
    await user.click(clear);
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining("原声高光.mp4"));
    expect(writes).toHaveLength(1);
    await user.click(clear);
    expect(await screen.findByText("实际释放 1 MiB")).toBeInTheDocument();
    expect(writes[1]).toEqual({
      url: "/api/v1/live/replays/cleanup", body: { revision: "space3", asset_ids: ["old"], confirm: true },
    });
    await waitFor(() => expect(screen.queryByLabelText("选择 原声高光.mp4")).not.toBeInTheDocument());
  });

  it("shows an actionable alert and allows retry after a browser capture failure", async () => {
    const user = userEvent.setup();
    const { state, writes } = setup();
    vi.stubGlobal("MediaRecorder", undefined);
    const button = await screen.findByRole("button", { name: "开始录播" });
    expect(button).toBeDisabled();
    state.policy.enabled = true;
    state.live_state = "live";
    state.session_id = "active";
    await user.click(screen.getByRole("button", { name: "刷新录播" }));
    await waitFor(() => expect(button).toBeEnabled());
    await user.click(button);
    expect(await screen.findByRole("alert")).toHaveTextContent("请在支持共享标签页音画的安全浏览器环境中开启录播");
    expect(button).toBeEnabled();
    expect(writes).toHaveLength(0);
  });
});
