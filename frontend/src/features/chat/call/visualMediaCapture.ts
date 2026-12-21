/**
 * Browser camera and screen-share media capture with independent track release
 * and deterministic frame change detection.
 */

import type { VisualSourceKind } from "./visualCoordinator";

export interface SampledVisualFrame {
  source: VisualSourceKind;
  sourceId: string;
  label: string;
  capturedAtMs: number;
  dataUrl: string;
  diffScore: number;
}

export interface VisualCaptureCallbacks {
  onFrame: (frame: SampledVisualFrame) => void;
  onTrackEnded: (source: VisualSourceKind, reason: "browser_stopped" | "device_disconnected") => void;
  onStreamChange: (source: VisualSourceKind, stream: MediaStream | null) => void;
}

interface ActiveMediaCapture {
  source: VisualSourceKind;
  sourceId: string;
  label: string;
  stream: MediaStream;
  track: MediaStreamTrack;
  video: HTMLVideoElement;
  timer: ReturnType<typeof setInterval>;
  lastLuma: Uint8Array | null;
  stopped: boolean;
}

const MAX_CAPTURE_WIDTH = 640;
const MAX_CAPTURE_HEIGHT = 360;
const DIFF_GRID_W = 32;
const DIFF_GRID_H = 18;
const JPEG_QUALITY = 0.72;
const DEFAULT_SAMPLE_INTERVAL_MS = 1000;

let sourceSeq = 0;

function nextSourceId(source: VisualSourceKind): string {
  sourceSeq += 1;
  return `${source}_${Date.now()}_${sourceSeq}`;
}

export function classifyMediaError(error: unknown, source: VisualSourceKind): {
  status: "denied" | "disconnected" | "error";
  message: string;
} {
  const name = error instanceof Error ? error.name : "";
  const label = source === "camera" ? "摄像头" : "屏幕共享";
  if (name === "NotAllowedError" || name === "PermissionDeniedError" || name === "SecurityError") {
    return { status: "denied", message: `未获得${label}权限，语音通话仍可继续` };
  }
  if (name === "NotFoundError" || name === "NotReadableError" || name === "OverconstrainedError") {
    return { status: "disconnected", message: `未找到可用${label}设备或设备已断开` };
  }
  if (name === "AbortError") {
    return { status: "denied", message: `已取消${label}选择` };
  }
  return { status: "error", message: `${label}采集启动失败，语音通话仍可继续` };
}

export class VisualMediaCaptureManager {
  private readonly callbacks: VisualCaptureCallbacks;
  private readonly sampleIntervalMs: number;
  private readonly active: Partial<Record<VisualSourceKind, ActiveMediaCapture>> = {};
  private captureCanvas: HTMLCanvasElement | null = null;
  private diffCanvas: HTMLCanvasElement | null = null;

  constructor(callbacks: VisualCaptureCallbacks, sampleIntervalMs = DEFAULT_SAMPLE_INTERVAL_MS) {
    this.callbacks = callbacks;
    this.sampleIntervalMs = sampleIntervalMs;
  }

  getStream(source: VisualSourceKind): MediaStream | null {
    return this.active[source]?.stream ?? null;
  }

  async startCamera(): Promise<{ sourceId: string; label: string }> {
    if (typeof navigator === "undefined" || typeof navigator.mediaDevices?.getUserMedia !== "function") {
      throw Object.assign(new Error("Camera API unavailable"), { name: "NotFoundError" });
    }
    const stream = await navigator.mediaDevices.getUserMedia({
      video: { width: { ideal: 640 }, height: { ideal: 360 }, frameRate: { ideal: 10, max: 15 } },
      audio: false,
    });
    return this.attachStream("camera", stream);
  }

  async startScreen(): Promise<{ sourceId: string; label: string }> {
    if (typeof navigator === "undefined" || typeof navigator.mediaDevices?.getDisplayMedia !== "function") {
      throw Object.assign(new Error("DisplayMedia API unavailable"), { name: "NotFoundError" });
    }
    const stream = await navigator.mediaDevices.getDisplayMedia({
      video: { frameRate: { ideal: 5, max: 15 } },
      audio: false,
    });
    return this.attachStream("screen", stream);
  }

  /**
   * Switch screen share window/surface cleanly: acquire the new stream before
   * stopping the old one so cancelling the browser picker does not break the current share.
   */
  async switchScreen(): Promise<{ sourceId: string; label: string }> {
    if (typeof navigator === "undefined" || typeof navigator.mediaDevices?.getDisplayMedia !== "function") {
      throw Object.assign(new Error("DisplayMedia API unavailable"), { name: "NotFoundError" });
    }
    const nextStream = await navigator.mediaDevices.getDisplayMedia({
      video: { frameRate: { ideal: 5, max: 15 } },
      audio: false,
    });
    return this.attachStream("screen", nextStream);
  }

  private async attachStream(
    source: VisualSourceKind,
    stream: MediaStream
  ): Promise<{ sourceId: string; label: string }> {
    const track = stream.getVideoTracks()[0];
    if (!track) {
      stream.getTracks().forEach((item) => item.stop());
      throw Object.assign(new Error("Missing video track"), { name: "NotFoundError" });
    }

    // Release any previous capture on the same source before attaching the replacement.
    this.stop(source);

    const sourceId = nextSourceId(source);
    const label = track.label?.trim() || (source === "camera" ? "默认摄像头" : "共享屏幕");
    const video = document.createElement("video");
    video.muted = true;
    video.playsInline = true;
    video.autoplay = true;
    video.srcObject = stream;
    try {
      await video.play();
    } catch {
      // Headless/mock streams may still expose drawable frames without play() resolving.
    }

    const capture: ActiveMediaCapture = {
      source,
      sourceId,
      label,
      stream,
      track,
      video,
      timer: setInterval(() => this.sample(capture), this.sampleIntervalMs),
      lastLuma: null,
      stopped: false,
    };

    track.onended = () => {
      if (capture.stopped || this.active[source] !== capture) return;
      this.cleanupCapture(capture);
      delete this.active[source];
      this.callbacks.onStreamChange(source, null);
      this.callbacks.onTrackEnded(
        source,
        source === "screen" ? "browser_stopped" : "device_disconnected"
      );
    };

    this.active[source] = capture;
    this.callbacks.onStreamChange(source, stream);

    // Sample once immediately after metadata/first frame becomes available.
    setTimeout(() => {
      if (!capture.stopped && this.active[source] === capture) {
        this.sample(capture);
      }
    }, 80);

    return { sourceId, label };
  }

  stop(source: VisualSourceKind): void {
    const capture = this.active[source];
    if (!capture) return;
    delete this.active[source];
    this.cleanupCapture(capture);
    this.callbacks.onStreamChange(source, null);
  }

  stopAll(): void {
    this.stop("camera");
    this.stop("screen");
  }

  private cleanupCapture(capture: ActiveMediaCapture): void {
    if (capture.stopped) return;
    capture.stopped = true;
    clearInterval(capture.timer);
    capture.track.onended = null;
    capture.stream.getTracks().forEach((track) => {
      try {
        track.stop();
      } catch {
        // Ignore already-ended tracks.
      }
    });
    capture.video.pause();
    capture.video.srcObject = null;
  }

  private sample(capture: ActiveMediaCapture): void {
    if (capture.stopped || capture.track.readyState !== "live") return;
    const width = capture.video.videoWidth;
    const height = capture.video.videoHeight;
    if (!width || !height) return;

    const scale = Math.min(1, MAX_CAPTURE_WIDTH / width, MAX_CAPTURE_HEIGHT / height);
    const outW = Math.max(16, Math.round(width * scale));
    const outH = Math.max(16, Math.round(height * scale));

    if (!this.captureCanvas) {
      this.captureCanvas = document.createElement("canvas");
    }
    this.captureCanvas.width = outW;
    this.captureCanvas.height = outH;
    const ctx = this.captureCanvas.getContext("2d");
    if (!ctx) return;
    ctx.drawImage(capture.video, 0, 0, outW, outH);

    let dataUrl = "";
    try {
      dataUrl = this.captureCanvas.toDataURL("image/jpeg", JPEG_QUALITY);
    } catch {
      return;
    }
    if (!dataUrl) return;

    const diffScore = this.computeDiffScore(capture);
    this.callbacks.onFrame({
      source: capture.source,
      sourceId: capture.sourceId,
      label: capture.label,
      capturedAtMs: Date.now(),
      dataUrl,
      diffScore,
    });
  }

  private computeDiffScore(capture: ActiveMediaCapture): number {
    if (!this.diffCanvas) {
      this.diffCanvas = document.createElement("canvas");
      this.diffCanvas.width = DIFF_GRID_W;
      this.diffCanvas.height = DIFF_GRID_H;
    }
    const diffCtx = this.diffCanvas.getContext("2d", { willReadFrequently: true });
    if (!diffCtx) return 1;
    diffCtx.drawImage(capture.video, 0, 0, DIFF_GRID_W, DIFF_GRID_H);
    const { data } = diffCtx.getImageData(0, 0, DIFF_GRID_W, DIFF_GRID_H);
    const pixelCount = DIFF_GRID_W * DIFF_GRID_H;
    const luma = new Uint8Array(pixelCount);
    for (let i = 0; i < pixelCount; i++) {
      const idx = i * 4;
      luma[i] = Math.round(data[idx] * 0.299 + data[idx + 1] * 0.587 + data[idx + 2] * 0.114);
    }
    if (!capture.lastLuma) {
      capture.lastLuma = luma;
      return 1;
    }
    let totalDiff = 0;
    for (let i = 0; i < pixelCount; i++) {
      totalDiff += Math.abs(luma[i] - capture.lastLuma[i]);
    }
    capture.lastLuma = luma;
    return totalDiff / (pixelCount * 255);
  }
}
