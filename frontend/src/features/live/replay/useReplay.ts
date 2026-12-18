import { useCallback, useEffect, useRef, useState } from "react";
import type { components } from "@/shared/api/schema";
import { apiGet, apiPost, apiPut } from "@/shared/api/client";
import { errorMessage } from "@/shared/lib/errors";
import { spaceBytes, type ReplayStatus, type Policy } from "./model";

export function useReplay() {
  const [status, setStatus] = useState<ReplayStatus>();
  const [busy, setBusy] = useState("");
  const [notice, setNotice] = useState("");
  const [readError, setReadError] = useState("");
  const [writeError, setWriteError] = useState("");
  const reading = useRef<AbortController | null>(null);
  const writing = useRef(false);
  const mounted = useRef(false);

  const refresh = useCallback(async () => {
    if (writing.current || !mounted.current) return;
    reading.current?.abort();
    const request = new AbortController();
    reading.current = request;
    try {
      const latest = await apiGet("/api/v1/live/replays", { signal: request.signal });
      if (request.signal.aborted) return;
      setStatus(latest);
      setReadError("");
    } catch (err) {
      if (!request.signal.aborted) setReadError(errorMessage(err));
    } finally {
      if (request === reading.current) reading.current = null;
    }
  }, []);

  useEffect(() => {
    mounted.current = true;
    void refresh();
    const check = () => {
      if (!document.hidden && !reading.current) void refresh();
    };
    const timer = window.setInterval(check, 10_000);
    document.addEventListener("visibilitychange", check);
    return () => {
      mounted.current = false;
      reading.current?.abort();
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", check);
    };
  }, [refresh]);

  async function change(
    progress: string,
    action: () => Promise<{ status?: ReplayStatus; message: string; jobId?: string }>,
  ) {
    if (writing.current) return null;
    writing.current = true;
    reading.current?.abort();
    setBusy(progress);
    setWriteError("");
    setNotice("");
    try {
      const result = await action();
      if (!mounted.current) return null;
      if (result.status) {
        setStatus(result.status);
        setReadError("");
      }
      setNotice(result.message);
      return result;
    } catch (err) {
      if (mounted.current) setWriteError(errorMessage(err));
      return null;
    } finally {
      writing.current = false;
      if (mounted.current) {
        setBusy("");
        await refresh();
      }
    }
  }

  return {
    status, busy, notice, readError, writeError, refresh,
    clearFeedback: () => { setNotice(""); setWriteError(""); },
    update: (revision: string, policy: Policy) => change("保存设置中", async () => ({
      status: await apiPut("/api/v1/live/replays/policy", { body: { revision, policy } }),
      message: "录播设置已保存",
    })),
    extract: (body: components["schemas"]["ClipCreate"]) => change("正在提取原声画面并校验切片", async () => ({
      status: await apiPost("/api/v1/live/replays/clips", { body }),
      message: "高光切片已独立保存",
    })),
    createVideo: (clip_id: string) => change("正在创建原声视频工程", async () => {
      const result = await apiPost<"/api/v1/operations/videos/from-highlight", { job: { id: string } }>(
        "/api/v1/operations/videos/from-highlight", {
        body: { clip_id, title: "" },
      });
      return { message: "已创建原声视频工程", jobId: result.job.id };
    }),
    discard: (recording_id: string, candidate_id: string) => change("正在舍弃候选", async () => ({
      status: await apiPost("/api/v1/live/replays/discard", { body: { recording_id, candidate_id } }),
      message: "已舍弃候选",
    })),
    protect: (revision: string, asset_id: string, protect: boolean) => change("更新保护状态中", async () => ({
      status: await apiPost("/api/v1/live/replays/protect", { body: { revision, asset_id, protected: protect } }),
      message: protect ? "资产已保护" : "已解除保护",
    })),
    cleanup: (revision: string, asset_ids: string[]) => change("正在核对引用和清理范围", async () => {
      const result = await apiPost("/api/v1/live/replays/cleanup", { body: { revision, asset_ids, confirm: true } });
      const skipped = result.skipped.length ? "。跳过 " + result.skipped.join("、") : "";
      return { message: "实际释放 " + spaceBytes(result.freed_bytes) + skipped };
    }),
  };
}

export type ReplayActions = ReturnType<typeof useReplay>;
