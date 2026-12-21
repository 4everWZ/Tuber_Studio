/**
 * Pure state machine coordinating camera & screen visual frames with duplex voice
 * against the real Omni realtime gateway protocol.
 *
 * Wire protocol:
 * - Capability negotiation via `session.created.session.capabilities`:
 *   requires BOTH `supports_video_frames === true` AND `supports_video_source_switch === true`.
 *   Legacy gateways without both flags fail closed (voice stays available; visual sharing disabled).
 * - Visual frames ride on `input_audio_buffer.append` with `video_frames: [dataUrl]` and a stable
 *   combined `video_source` string representing the current visual generation + active source set,
 *   so alternating camera & screen frames share one `video_source` and never cancel each other,
 *   while any start/stop/switch/disconnect changes `video_source` and cancels old visual generations.
 * - Clearing cached frames and cancelling stale visual generations sends an immediate
 *   `input_audio_buffer.append` with `audio: ""`, `format: "pcm16"`, `sample_rate_hz: 16000`,
 *   and `video_frames: []`.
 * - Silent proactive visual responses use plain `response.create` (no custom metadata) and are
 *   tracked strictly by the `response.id` returned in `response.created`.
 */

export type VisualSourceKind = "camera" | "screen";

export type VisualCaptureStatus =
  | "off"
  | "requesting"
  | "live"
  | "stopped"
  | "denied"
  | "disconnected"
  | "error";

export type SilentVisualMode = "proactive" | "quiet";

export interface GatewayVisualCapabilities {
  supports_video_frames?: boolean;
  supports_video_source_switch?: boolean;
}

export interface VisualSourceSlot {
  source: VisualSourceKind;
  enabled: boolean;
  status: VisualCaptureStatus;
  sourceId: string | null;
  label: string;
  epoch: number;
  lastFrameAt: number | null;
  lastError: string;
}

export interface CapturedVisualFrame {
  source: VisualSourceKind;
  sourceId: string;
  label: string;
  capturedAtMs: number;
  visualEpoch: number;
  videoSourceKey: string;
  frameSeq: number;
  dataUrl: string;
  diffScore: number;
}

export interface VisualAppendPayload {
  video_frames?: string[];
  video_source?: string;
}

export interface VisualClearAppendEvent {
  type: "input_audio_buffer.append";
  audio: "";
  format: "pcm16";
  sample_rate_hz: 16000;
  video_frames: [];
}

export interface VisualResponseTriggerEvent {
  type: "response.create";
  response: {
    modalities: ["audio", "text"];
  };
}

export interface VisualCoordinatorConfig {
  maxFrameAgeMs?: number;
  backpressureBytes?: number;
  changeDiffThreshold?: number;
  silenceWindowMs?: number;
  proactiveCooldownMs?: number;
}

export interface VisualCoordinatorSnapshot {
  visualEpoch: number;
  videoSourceKey: string;
  silentMode: SilentVisualMode;
  camera: VisualSourceSlot;
  screen: VisualSourceSlot;
  activeSources: VisualSourceKind[];
  hasLiveVisual: boolean;
  supportsVideoFrames: boolean;
  supportsVideoSourceSwitch: boolean;
  visualSharingSupported: boolean;
  droppedForBacklog: number;
  droppedForBackpressure: number;
  droppedForStale: number;
  lastClearedReason: string;
}

interface InFlightVisualResponse {
  visualEpoch: number;
  source: VisualSourceKind;
  sourceId: string;
  triggeredAtMs: number;
  responseId: string | null;
  invalidated: boolean;
}

const DEFAULT_MAX_FRAME_AGE_MS = 2500;
const DEFAULT_BACKPRESSURE_BYTES = 64_000;
const DEFAULT_CHANGE_DIFF_THRESHOLD = 0.08;
const DEFAULT_SILENCE_WINDOW_MS = 1500;
const DEFAULT_PROACTIVE_COOLDOWN_MS = 8000;

function initialSlot(source: VisualSourceKind): VisualSourceSlot {
  return {
    source,
    enabled: false,
    status: "off",
    sourceId: null,
    label: "",
    epoch: 0,
    lastFrameAt: null,
    lastError: "",
  };
}

export function buildVisualClearAppend(): VisualClearAppendEvent {
  return {
    type: "input_audio_buffer.append",
    audio: "",
    format: "pcm16",
    sample_rate_hz: 16000,
    video_frames: [],
  };
}

export class VisualCoordinator {
  private readonly maxFrameAgeMs: number;
  private readonly backpressureBytes: number;
  private readonly changeDiffThreshold: number;
  private readonly silenceWindowMs: number;
  private readonly proactiveCooldownMs: number;

  private visualEpoch = 0;
  private videoSourceKey = "";
  private frameSeq = 0;
  private silentMode: SilentVisualMode = "proactive";
  private readonly slots: Record<VisualSourceKind, VisualSourceSlot> = {
    camera: initialSlot("camera"),
    screen: initialSlot("screen"),
  };
  private readonly pendingFrames: Partial<Record<VisualSourceKind, CapturedVisualFrame>> = {};
  private lastSentSource: VisualSourceKind | null = null;
  private supportsVideoFrames = false;
  private supportsVideoSourceSwitch = false;
  private lastClearedReason = "";

  private userSpeaking = false;
  private lastUserSpeechAtMs = 0;
  private lastProactiveTriggerAtMs = 0;
  private inFlightVisual: InFlightVisualResponse | null = null;
  private readonly staleResponseIds = new Set<string>();

  private droppedForBacklog = 0;
  private droppedForBackpressure = 0;
  private droppedForStale = 0;

  constructor(config: VisualCoordinatorConfig = {}) {
    this.maxFrameAgeMs = config.maxFrameAgeMs ?? DEFAULT_MAX_FRAME_AGE_MS;
    this.backpressureBytes = config.backpressureBytes ?? DEFAULT_BACKPRESSURE_BYTES;
    this.changeDiffThreshold = config.changeDiffThreshold ?? DEFAULT_CHANGE_DIFF_THRESHOLD;
    this.silenceWindowMs = config.silenceWindowMs ?? DEFAULT_SILENCE_WINDOW_MS;
    this.proactiveCooldownMs = config.proactiveCooldownMs ?? DEFAULT_PROACTIVE_COOLDOWN_MS;
  }

  setServerCapabilities(caps: GatewayVisualCapabilities | null | undefined): void {
    this.supportsVideoFrames = caps?.supports_video_frames === true;
    this.supportsVideoSourceSwitch = caps?.supports_video_source_switch === true;
  }

  isVisualSharingSupported(): boolean {
    return this.supportsVideoFrames && this.supportsVideoSourceSwitch;
  }

  setSilentMode(mode: SilentVisualMode): void {
    this.silentMode = mode;
  }

  getSilentMode(): SilentVisualMode {
    return this.silentMode;
  }

  getVisualEpoch(): number {
    return this.visualEpoch;
  }

  getVideoSourceKey(): string {
    return this.videoSourceKey;
  }

  private recomputeVideoSourceKey(): string {
    const activeParts: string[] = [];
    for (const kind of ["camera", "screen"] as const) {
      const slot = this.slots[kind];
      if (slot.enabled && slot.status === "live" && slot.sourceId) {
        activeParts.push(`${kind}=${slot.sourceId}`);
      }
    }
    this.videoSourceKey = activeParts.length > 0 ? `v${this.visualEpoch}:${activeParts.join("+")}` : "";
    return this.videoSourceKey;
  }

  snapshot(): VisualCoordinatorSnapshot {
    const activeSources: VisualSourceKind[] = [];
    if (this.slots.camera.enabled && this.slots.camera.status === "live") activeSources.push("camera");
    if (this.slots.screen.enabled && this.slots.screen.status === "live") activeSources.push("screen");
    return {
      visualEpoch: this.visualEpoch,
      videoSourceKey: this.videoSourceKey,
      silentMode: this.silentMode,
      camera: { ...this.slots.camera },
      screen: { ...this.slots.screen },
      activeSources,
      hasLiveVisual: activeSources.length > 0,
      supportsVideoFrames: this.supportsVideoFrames,
      supportsVideoSourceSwitch: this.supportsVideoSourceSwitch,
      visualSharingSupported: this.isVisualSharingSupported(),
      droppedForBacklog: this.droppedForBacklog,
      droppedForBackpressure: this.droppedForBackpressure,
      droppedForStale: this.droppedForStale,
      lastClearedReason: this.lastClearedReason,
    };
  }

  beginRequest(source: VisualSourceKind): boolean {
    if (!this.isVisualSharingSupported()) {
      return false;
    }
    this.slots[source] = {
      ...this.slots[source],
      status: "requesting",
      lastError: "",
    };
    return true;
  }

  activateSource(
    source: VisualSourceKind,
    sourceId: string,
    label: string
  ): {
    visualEpoch: number;
    videoSourceKey: string;
    clearEvent: VisualClearAppendEvent | null;
    cancelInFlight: boolean;
  } {
    const hadAnyLive = this.snapshot().hasLiveVisual;
    const hadPreviousOnSlot = this.slots[source].enabled || this.slots[source].sourceId !== null;
    this.visualEpoch += 1;
    delete this.pendingFrames.camera;
    delete this.pendingFrames.screen;
    this.slots[source] = {
      source,
      enabled: true,
      status: "live",
      sourceId,
      label,
      epoch: this.visualEpoch,
      lastFrameAt: null,
      lastError: "",
    };
    const videoSourceKey = this.recomputeVideoSourceKey();
    const cancelInFlight = this.invalidateInFlightVisual();
    const shouldClear = hadPreviousOnSlot || hadAnyLive;
    if (shouldClear) {
      this.lastClearedReason = hadPreviousOnSlot ? `${source}_switched` : `${source}_composition_changed`;
    }
    return {
      visualEpoch: this.visualEpoch,
      videoSourceKey,
      clearEvent: shouldClear ? buildVisualClearAppend() : null,
      cancelInFlight,
    };
  }

  failSource(
    source: VisualSourceKind,
    status: "denied" | "disconnected" | "error",
    errorMessage: string
  ): {
    visualEpoch: number;
    videoSourceKey: string;
    clearEvent: VisualClearAppendEvent | null;
    cancelInFlight: boolean;
  } {
    const hadVisual = this.slots[source].enabled || this.snapshot().hasLiveVisual;
    this.visualEpoch += 1;
    delete this.pendingFrames[source];
    this.slots[source] = {
      source,
      enabled: false,
      status,
      sourceId: null,
      label: "",
      epoch: this.visualEpoch,
      lastFrameAt: null,
      lastError: errorMessage,
    };
    const videoSourceKey = this.recomputeVideoSourceKey();
    this.lastClearedReason = `${source}_${status}`;
    const cancelInFlight = this.invalidateInFlightVisual();
    return {
      visualEpoch: this.visualEpoch,
      videoSourceKey,
      clearEvent: hadVisual && this.isVisualSharingSupported() ? buildVisualClearAppend() : null,
      cancelInFlight,
    };
  }

  stopSource(
    source: VisualSourceKind,
    reason = "owner_stopped"
  ): {
    visualEpoch: number;
    videoSourceKey: string;
    clearEvent: VisualClearAppendEvent | null;
    cancelInFlight: boolean;
  } {
    this.visualEpoch += 1;
    delete this.pendingFrames[source];
    this.slots[source] = {
      source,
      enabled: false,
      status: reason === "device_disconnected" ? "disconnected" : "stopped",
      sourceId: null,
      label: "",
      epoch: this.visualEpoch,
      lastFrameAt: null,
      lastError: reason === "device_disconnected" ? "采集设备已断开" : "",
    };
    const videoSourceKey = this.recomputeVideoSourceKey();
    this.lastClearedReason = `${source}_${reason}`;
    const cancelInFlight = this.invalidateInFlightVisual();
    return {
      visualEpoch: this.visualEpoch,
      videoSourceKey,
      clearEvent: this.isVisualSharingSupported() ? buildVisualClearAppend() : null,
      cancelInFlight,
    };
  }

  stopAll(reason = "hangup"): {
    visualEpoch: number;
    videoSourceKey: string;
    clearEvent: VisualClearAppendEvent | null;
    cancelInFlight: boolean;
  } {
    const hadLive = this.snapshot().hasLiveVisual;
    this.visualEpoch += 1;
    delete this.pendingFrames.camera;
    delete this.pendingFrames.screen;
    this.slots.camera = { ...initialSlot("camera"), epoch: this.visualEpoch };
    this.slots.screen = { ...initialSlot("screen"), epoch: this.visualEpoch };
    const videoSourceKey = this.recomputeVideoSourceKey();
    this.lastClearedReason = reason;
    const cancelInFlight = this.invalidateInFlightVisual();
    return {
      visualEpoch: this.visualEpoch,
      videoSourceKey,
      clearEvent: hadLive && this.isVisualSharingSupported() ? buildVisualClearAppend() : null,
      cancelInFlight,
    };
  }

  /**
   * Queue at most 1 freshest frame per live source. Stale or unmatching epochs are discarded.
   */
  enqueueFrame(input: {
    source: VisualSourceKind;
    sourceId: string;
    label: string;
    capturedAtMs: number;
    dataUrl: string;
    diffScore: number;
    nowMs?: number;
  }): CapturedVisualFrame | null {
    if (!this.isVisualSharingSupported()) {
      this.droppedForStale += 1;
      return null;
    }
    const slot = this.slots[input.source];
    const now = input.nowMs ?? input.capturedAtMs;
    if (!slot.enabled || slot.status !== "live" || slot.sourceId !== input.sourceId || !this.videoSourceKey) {
      this.droppedForStale += 1;
      return null;
    }
    if (now - input.capturedAtMs > this.maxFrameAgeMs) {
      this.droppedForStale += 1;
      return null;
    }
    if (this.pendingFrames[input.source]) {
      this.droppedForBacklog += 1;
    }
    const frame: CapturedVisualFrame = {
      source: input.source,
      sourceId: input.sourceId,
      label: input.label || slot.label,
      capturedAtMs: input.capturedAtMs,
      visualEpoch: this.visualEpoch,
      videoSourceKey: this.videoSourceKey,
      frameSeq: ++this.frameSeq,
      dataUrl: input.dataUrl,
      diffScore: Math.max(0, Math.min(1, input.diffScore)),
    };
    this.pendingFrames[input.source] = frame;
    slot.lastFrameAt = input.capturedAtMs;
    return frame;
  }

  /**
   * Build the visual fields to merge onto an outgoing `input_audio_buffer.append` frame.
   * Respects capability gate, WebSocket backpressure, and frame freshness.
   */
  consumeForAudioAppend(options: { nowMs: number; bufferedAmount: number }): {
    payload: VisualAppendPayload;
    sentFrame: CapturedVisualFrame | null;
  } {
    if (!this.isVisualSharingSupported()) {
      delete this.pendingFrames.camera;
      delete this.pendingFrames.screen;
      return { payload: {}, sentFrame: null };
    }

    const activeSources = this.snapshot().activeSources;
    if (activeSources.length === 0 || !this.videoSourceKey) {
      delete this.pendingFrames.camera;
      delete this.pendingFrames.screen;
      return { payload: {}, sentFrame: null };
    }

    if (options.bufferedAmount > this.backpressureBytes) {
      if (this.pendingFrames.camera || this.pendingFrames.screen) {
        this.droppedForBackpressure += 1;
        delete this.pendingFrames.camera;
        delete this.pendingFrames.screen;
      }
      return { payload: {}, sentFrame: null };
    }

    const candidates: CapturedVisualFrame[] = [];
    for (const source of activeSources) {
      const frame = this.pendingFrames[source];
      if (!frame) continue;
      if (
        frame.visualEpoch !== this.visualEpoch ||
        frame.videoSourceKey !== this.videoSourceKey ||
        options.nowMs - frame.capturedAtMs > this.maxFrameAgeMs ||
        this.slots[source].sourceId !== frame.sourceId
      ) {
        delete this.pendingFrames[source];
        this.droppedForStale += 1;
        continue;
      }
      candidates.push(frame);
    }

    if (candidates.length === 0) {
      return { payload: {}, sentFrame: null };
    }

    // When both camera and screen have fresh frames, prioritize whichever changed more
    // or alternate fairly so neither source starves; both carry the same stable video_source.
    candidates.sort((a, b) => {
      const aChanged = a.diffScore >= this.changeDiffThreshold ? 1 : 0;
      const bChanged = b.diffScore >= this.changeDiffThreshold ? 1 : 0;
      if (aChanged !== bChanged) return bChanged - aChanged;
      if (this.lastSentSource && a.source !== b.source) {
        return a.source === this.lastSentSource ? 1 : -1;
      }
      return b.capturedAtMs - a.capturedAtMs;
    });

    const chosen = candidates[0];
    delete this.pendingFrames[chosen.source];
    this.lastSentSource = chosen.source;

    return {
      payload: {
        video_frames: [chosen.dataUrl],
        video_source: chosen.videoSourceKey,
      },
      sentFrame: chosen,
    };
  }

  /**
   * Update user voice activity. Returns true if an in-flight visual response must be barged-in/cancelled.
   */
  noteUserSpeech(speaking: boolean, nowMs: number): { bargeIn: boolean } {
    this.userSpeaking = speaking;
    if (speaking) {
      this.lastUserSpeechAtMs = nowMs;
      const bargeIn = this.invalidateInFlightVisual();
      return { bargeIn };
    }
    return { bargeIn: false };
  }

  /**
   * Decide whether a newly sent visual frame should proactively trigger a response while user is silent.
   */
  maybeCreateSilentTrigger(
    frame: CapturedVisualFrame | null,
    options: { nowMs: number; assistantSpeaking: boolean }
  ): VisualResponseTriggerEvent | null {
    if (!frame || !this.isVisualSharingSupported() || this.silentMode !== "proactive") return null;
    if (frame.visualEpoch !== this.visualEpoch || frame.videoSourceKey !== this.videoSourceKey) return null;
    if (!this.slots[frame.source].enabled || this.slots[frame.source].status !== "live") return null;
    if (this.slots[frame.source].sourceId !== frame.sourceId) return null;
    if (frame.diffScore < this.changeDiffThreshold) return null;
    if (this.userSpeaking || options.assistantSpeaking) return null;
    if (this.inFlightVisual !== null) return null;
    if (this.lastUserSpeechAtMs > 0 && options.nowMs - this.lastUserSpeechAtMs < this.silenceWindowMs) {
      return null;
    }
    if (
      this.lastProactiveTriggerAtMs > 0 &&
      options.nowMs - this.lastProactiveTriggerAtMs < this.proactiveCooldownMs
    ) {
      return null;
    }

    this.lastProactiveTriggerAtMs = options.nowMs;
    this.inFlightVisual = {
      visualEpoch: frame.visualEpoch,
      source: frame.source,
      sourceId: frame.sourceId,
      triggeredAtMs: options.nowMs,
      responseId: null,
      invalidated: false,
    };

    return {
      type: "response.create",
      response: {
        modalities: ["audio", "text"],
      },
    };
  }

  /**
   * Track visual responses strictly by `response.created`'s `response.id` and block late
   * events from any stopped, switched, or barged-in visual response.
   */
  acceptServerEvent(event: {
    type?: string;
    response_id?: string;
    response?: { id?: string; status?: string };
    error?: { code?: string };
    item?: { role?: string };
  }): { allow: boolean; staleResponseId?: string; shouldCancel?: boolean } {
    const responseId = event.response_id || event.response?.id || null;

    if (
      (event.type === "error" && event.error?.code === "response_not_active") ||
      event.type === "input_audio_buffer.committed" ||
      (event.type === "conversation.item.added" && event.item?.role === "user")
    ) {
      if (this.inFlightVisual?.invalidated && !this.inFlightVisual.responseId) {
        this.inFlightVisual = null;
      }
      return { allow: true };
    }

    if (responseId && this.staleResponseIds.has(responseId)) {
      if (event.type === "response.done") {
        this.staleResponseIds.delete(responseId);
      }
      return { allow: false, staleResponseId: responseId, shouldCancel: false };
    }

    if (event.type === "response.created" && responseId && this.inFlightVisual && !this.inFlightVisual.responseId) {
      if (this.inFlightVisual.invalidated || this.inFlightVisual.visualEpoch < this.visualEpoch) {
        this.staleResponseIds.add(responseId);
        this.inFlightVisual = null;
        return { allow: false, staleResponseId: responseId, shouldCancel: true };
      }
      this.inFlightVisual.responseId = responseId;
      return { allow: true };
    }

    if (event.type === "response.done" && responseId && this.inFlightVisual?.responseId === responseId) {
      this.inFlightVisual = null;
      return { allow: true };
    }

    if (
      event.type === "output_audio_buffer.cleared" ||
      event.type === "barge_in" ||
      (event.type === "response.done" && event.response?.status && event.response.status !== "completed")
    ) {
      if (
        this.inFlightVisual &&
        (!responseId || this.inFlightVisual.responseId === responseId || this.inFlightVisual.invalidated)
      ) {
        this.inFlightVisual = null;
      }
    }

    return { allow: true };
  }

  private invalidateInFlightVisual(): boolean {
    if (!this.inFlightVisual) return false;
    if (this.inFlightVisual.responseId) {
      this.staleResponseIds.add(this.inFlightVisual.responseId);
      this.inFlightVisual = null;
      return true;
    }
    this.inFlightVisual.invalidated = true;
    return true;
  }
}
