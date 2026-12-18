import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { VideoEvolutionTab } from "./VideoEvolutionTab";
import type { VideoJobRecord } from "./videoStudioTypes";

afterEach(() => vi.restoreAllMocks());

describe("视频反馈与单因素实验", () => {
  it("uses server feedback and one factor, then records a blind comparison choice", async () => {
    const user = userEvent.setup();
    const job: VideoJobRecord = {
      id: "base1", title: "样片", publish_mode: "preview_review", status: "published",
      created_at: 1_760_000_000, updated_at: 1_760_000_000, content_hash: "hash",
    };
    const experiment = {
      id: "ex1", base_job_id: "base1", variant_job_id: "variant1", factor: "duration",
      hypothesis: "缩短等待", note: "", choice: "pending", can_vote: true,
      a_url: "/media/a", b_url: "/media/b", created_at: 1_760_000_000,
    };
    const evolution = {
      can_refresh: true, reason: "", feedback: [], experiments: [experiment],
      factors: [{ id: "duration", label: "镜头停留", min: 1, max: 5, step: 0.5, unit: "秒", value: 2 }],
      applied_notes: [],
    };
    const onVariant = vi.fn();
    const posts = vi.fn();
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (init?.method === "POST") posts(url, JSON.parse(String(init.body)));
      if (url.endsWith("/feedback/refresh")) return Response.json({
        ...evolution, feedback: [{ id: "f1", platform_id: "av1", observed_at: 1_760_000_000,
          metrics: { view: 20, custom_count: 3 }, comments: ["可验证的外部反馈"] }],
      });
      if (url.endsWith("/experiments")) return Response.json({ job: { ...job, id: "variant1" } });
      if (url.endsWith("/vote")) return Response.json({
        ...evolution, experiments: [{ ...experiment, choice: "b", note: "版本 B 的节奏", can_vote: false }],
        applied_notes: ["沿用经审阅的镜头停留"],
      });
      return Response.json(evolution);
    });
    render(<VideoEvolutionTab job={job} disabled={false} onVariant={onVariant} />);
    expect(await screen.findByText(/尚无来自平台原回执/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "刷新真实反馈" }));
    expect(await screen.findByText("可验证的外部反馈")).toBeInTheDocument();
    expect(screen.getByText("播放")).toBeInTheDocument();
    expect(screen.getByText("custom_count")).toBeInTheDocument();
    expect(screen.getByText(/逐秒留存暂无观测/)).toBeInTheDocument();
    await user.selectOptions(screen.getByLabelText("调整因素"), "duration");
    fireEvent.change(screen.getByLabelText("变体值"), { target: { value: "1.5" } });
    fireEvent.change(screen.getByLabelText("实验假设"), { target: { value: "缩短等待" } });
    await user.click(screen.getByRole("button", { name: "创建单因素变体" }));
    await waitFor(() => expect(onVariant).toHaveBeenCalledWith({ ...job, id: "variant1" }));
    expect(posts).toHaveBeenCalledWith("/api/v1/operations/videos/base1/experiments", {
      factor: "duration", value: 1.5, hypothesis: "缩短等待", expected_content_hash: "hash",
    });
    expect(screen.queryByText(/因素 duration/)).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("盲评记录"), { target: { value: "版本 B 的节奏" } });
    await user.click(screen.getByRole("button", { name: "采用版本 B" }));
    expect(await screen.findByText("沿用经审阅的镜头停留")).toBeInTheDocument();
    expect(posts).toHaveBeenCalledWith("/api/v1/operations/videos/base1/experiments/ex1/vote", {
      choice: "b", note: "版本 B 的节奏",
    });
  });
});
