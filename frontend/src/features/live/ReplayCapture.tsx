import { useEffect, useSyncExternalStore } from "react";
import { apiRequest } from "@/shared/api/client";
import type { components } from "@/shared/api/schema";
import { errorMessage } from "@/shared/lib/errors";

const base = "/api/v1/live/replays";
type Ticket = components["schemas"]["CaptureTicket"];
type Signal = { recording_id: string; continue_recording: boolean; warning: string };
type State = { phase: "idle" | "starting" | "recording" | "stopping"; message: string; error: boolean };
let state: State = { phase: "idle", message: "", error: false };
const listeners = new Set<() => void>();
const refreshers = new Set<() => void>();
function subscribe(notify: () => void) {
  listeners.add(notify);
  return () => { listeners.delete(notify); };
}
function update(phase: State["phase"], message: string, error = false) {
  state = { phase, message, error };
  listeners.forEach((fn) => fn());
}
function refresh() {
  refreshers.forEach((fn) => fn());
}

// The stream belongs to this signed-in Studio tab. Changing workspaces must not
// tear down a recording or create a second copy of it.
let stopCapture: ((reason?: string) => void) | undefined;
function warnOnExit(event: BeforeUnloadEvent) {
  event.preventDefault();
  event.returnValue = true;
}

function record(stream: MediaStream, ticket: Ticket, anchor: number, mimeType: string) {
  let sequence = 0;
  let pending = 0;
  let queue = Promise.resolve();
  let stopping = false;
  let failure = "";
  let recorder: MediaRecorder | undefined;
  let timer: number;
  let polling = false;
  let finishing = false;

  async function finish() {
    if (finishing) return;
    finishing = true;
    clearTimeout(timer);
    clearInterval(poll);
    stream.getTracks().forEach((track) => track.stop());
    await queue;
    try {
      await apiRequest(base + "/finish", {
        method: "POST", body: { recording_id: ticket.recording_id, interrupted: !!failure },
      });
    } catch (error) {
      failure ||= errorMessage(error);
    } finally {
      stopCapture = undefined;
      window.removeEventListener("beforeunload", warnOnExit);
      update("idle", failure || "已结束录播，可查看回放与高光候选", !!failure);
      refresh();
    }
  }

  function stop(reason = "") {
    failure ||= reason;
    if (stopping) return;
    stopping = true;
    update("stopping", "正在保存最后一段音画");
    if (recorder?.state === "recording") recorder.stop();
    else if (!recorder) void finish();
  }

  function startPart() {
    try {
      // A fresh container header for every segment keeps it decodable after a crash.
      const part = new MediaRecorder(stream, { mimeType, videoBitsPerSecond: 3_200_000, audioBitsPerSecond: 128_000 });
      const begin = performance.now();
      const chunks: Blob[] = [];
      recorder = part;
      part.ondataavailable = ({ data }) => { if (data.size) chunks.push(data); };
      part.onerror = () => stop("当前浏览器录制失败，已保留完成的分段");
      part.onstop = () => {
        clearTimeout(timer);
        const end = performance.now();
        const body = new Blob(chunks, { type: mimeType });
        const duration = Math.max(1, Math.round(end - begin));
        recorder = undefined;
        if (!body.size || body.size > ticket.max_bytes || pending >= 3) {
          failure ||= "录制分段为空、超过大小限制或压缩跟不上，已停止新增录制";
          stopping = true;
        } else {
          const index = sequence++;
          pending++;
          queue = queue.then(async () => {
            const result = await apiRequest<components["schemas"]["SegmentView"]>(base + "/segments", {
              method: "POST", body, query: {
                recording_id: ticket.recording_id, sequence: index,
                start_ms: Math.max(0, Math.round(begin - anchor)), duration_ms: duration,
              },
            });
            if (result.state === "isolated") {
              update(stopping ? "stopping" : "recording", result.reason);
              refresh();
              return;
            }
            if (result.state !== "ready") throw new Error(result.reason || "分段不可用");
            update(stopping ? "stopping" : "recording", "已保存第 " + (index + 1) + " 段音画");
            refresh();
          }).catch((error) => stop(errorMessage(error))).finally(() => { pending--; });
        }
        if (stopping) void finish();
        else startPart();
      };
      part.start();
      timer = window.setTimeout(() => { if (part.state === "recording") part.stop(); }, ticket.segment_seconds * 1000);
    } catch (error) {
      recorder = undefined;
      stop(errorMessage(error));
    }
  }

  const poll = window.setInterval(async () => {
    if (polling || stopping) return;
    polling = true;
    try {
      const signal = await apiRequest<Signal>(base + "/signal");
      if (signal.recording_id !== ticket.recording_id || !signal.continue_recording) stop(signal.warning);
    } catch (error) {
      stop(errorMessage(error));
    } finally {
      polling = false;
    }
  }, 1000);
  stopCapture = stop;
  window.addEventListener("beforeunload", warnOnExit);
  stream.getTracks().forEach((track) => track.addEventListener("ended", () => stop("共享中断，已保留可用的分段")));
  update("recording", "正在录制所选标签页的画面和原声");
  startPart();
  refresh();
}

async function begin(sessionId: string) {
  if (state.phase !== "idle") return;
  update("starting", "请选择公开演出标签页并共享该标签页的音频");
  let stream: MediaStream | undefined;
  try {
    if (!navigator.mediaDevices?.getDisplayMedia || typeof MediaRecorder === "undefined") {
      throw new Error("请在支持共享标签页音画的安全浏览器环境中开启录播");
    }
    const mime = ["video/webm;codecs=vp8,opus", "video/webm;codecs=vp9,opus"].find((type) => MediaRecorder.isTypeSupported(type));
    if (!mime) throw new Error("当前浏览器不支持 WebM 双轨录制");
    const options = {
      video: { displaySurface: "browser", frameRate: { ideal: 30, max: 30 } },
      audio: true, selfBrowserSurface: "exclude", systemAudio: "exclude",
      surfaceSwitching: "exclude", monitorTypeSurfaces: "exclude",
    };
    stream = await navigator.mediaDevices.getDisplayMedia(options);
    if (stream.getVideoTracks()[0]?.getSettings().displaySurface !== "browser" || !stream.getAudioTracks().length) {
      throw new Error("请选择公开演出标签页并勾选共享标签页音频");
    }
    const before = performance.now();
    const ticket = await apiRequest<Ticket>(base + "/capture", { method: "POST", body: { session_id: sessionId } });
    record(stream, ticket, (before + performance.now()) / 2, mime);
  } catch (error) {
    stream?.getTracks().forEach((track) => track.stop());
    update("idle", errorMessage(error), true);
    refresh();
  }
}

export function ReplayCapture({ enabled, sessionId, liveState, onChange }: {
  enabled: boolean; sessionId: string; liveState: string; onChange: () => void;
}) {
  const current = useSyncExternalStore(subscribe, () => state);
  useEffect(() => {
    refreshers.add(onChange);
    return () => { refreshers.delete(onChange); };
  }, [onChange]);
  const ready = enabled && !!sessionId && liveState === "live";
  const hint = !enabled ? "在录播设置中启用录播" : !ready ? "本地开播后可录制" : "请仅共享公开演出标签页和该页原声。切换工作区可继续录制。";
  return <div className="form-actions">
    {current.phase === "idle" ? <button type="button" className="win-btn" disabled={!ready}
      onClick={() => void begin(sessionId)}>开始录播</button>
      : <button type="button" className="win-btn" disabled={current.phase !== "recording"}
        onClick={() => stopCapture?.()}>结束录播</button>}
    <span className="hint" role={current.error ? "alert" : "status"}>{current.message || hint}</span>
  </div>;
}

export function ActiveReplayGuard() {
  const current = useSyncExternalStore(subscribe, () => state);
  const replayPage = useSyncExternalStore((notify) => {
    window.addEventListener("hashchange", notify);
    return () => window.removeEventListener("hashchange", notify);
  }, () => location.hash.startsWith("#videos/replay"));
  if (replayPage || current.phase !== "recording") return null;
  return <button type="button" className="win-btn" style={{ position:"fixed", bottom:16, left:16, zIndex:30 }}
    onClick={() => stopCapture?.()}>录播中 · 结束录播</button>;
}
