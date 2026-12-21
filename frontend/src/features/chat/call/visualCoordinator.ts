/**
 * Pure state machine coordinating camera & screen visual frames with duplex voice.
 *
 * Responsibilities:
 * - Track camera and screen capture states, labels, source IDs, and monotonic visual epochs.
 * - Bound pending frame backlog to at most 1 latest frame per live source and expire stale frames.
 * - Drop visual payloads under WebSocket backpressure so audio never disconnects.
 * - Coordinate silent-user proactive visual triggers vs quiet observation mode.
 * - Enforce barge-in interruption and prevent stale/stopped sources or late server frames
 *   from triggering or playing responses after stop, switch, disconnect, or hangup.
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
  frameSeq: number;
  dataUrl: string;
  diffScore: number;
}

export interface VisualFrameMeta {
  source: VisualSourceKind;
  source_id: string;
  label: string;
  captured_at_ms: number;
  visual_epoch: number;
  frame_seq: number;
  diff_score: number;
  active_sources: VisualSourceKind[];
}

export interface VisualAppendPayload {
  video_frames?: string[];
  video_frame_meta?: VisualFrameMeta[];
  video_clear?: boolean;
  visual_epoch?: number;
}

export interface VisualClearEvent {
  type: "input_video_buffer.clear";
  source: VisualSourceKind | "all";
  visual_epoch: number;
  reason: string;
}

export interface VisualResponseTriggerEvent {
  type: "response.create";
  response: {
    modalities: ["audio", "text"];
    metadata: {
      trigger: "visual_change";
      source: VisualSourceKind;
      source_id: string;
      label: string;
      captured_at_ms: number;
      visual_epoch: number;
      frame_seq: number;
      diff_score: number;
    };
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
  silentMode: SilentVisualMode;
  camera: VisualSourceSlot;
  screen: VisualSourceSlot;
  activeSources: VisualSourceKind[];
  hasLiveVisual: boolean;
  droppedForBacklog: number;
  droppedForBackpressure: number;
  droppedForStale: number;
  lastClearedReason: string;
  serverVideoClearSupported: boolean;
}

interface InFlightVisualResponse {
  visualEpoch: number;
  source: VisualSourceKind;
  sourceId: string;
  triggeredAtMs: number;
  responseId: string | null;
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

export class VisualCoordinator {
  private readonly maxFrameAgeMs: number;
  private readonly backpressureBytes: number;
  private readonly changeDiffThreshold: number;
  private readonly silenceWindowMs: number;
  private readonly proactiveCooldownMs: number;

  private visualEpoch = 0;
  private frameSeq = 0;
  private silentMode: SilentVisualMode = "proactive";
  private readonly slots: Record<VisualSourceKind, VisualSourceSlot> = {
    camera: initialSlot("camera"),
    screen: initialSlot("screen"),
  };
  private readonly pendingFrames: Partial<Record<VisualSourceKind, CapturedVisualFrame>> = {};
  private lastSentSource: VisualSourceKind | null = null;
  private pendingServerClear = false;
  private serverVideoClearSupported = false;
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

  setServerCapabilities(caps: { supports_video_clear?: boolean } | null | undefined): void {
    this.serverVideoClearSupported = Boolean(caps?.supports_video_clear);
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

  snapshot(): VisualCoordinatorSnapshot {
    const activeSources: VisualSourceKind[] = [];
    if (this.slots.camera.enabled && this.slots.camera.status === "live") activeSources.push("camera");
    if (this.slots.screen.enabled && this.slots.screen.status === "live") activeSources.push("screen");
    return {
      visualEpoch: this.visualEpoch,
      silentMode: this.silentMode,
      camera: { ...this.slots.camera },
      screen: { ...this.slots.screen },
      activeSources,
      hasLiveVisual: activeSources.length > 0,
      droppedForBacklog: this.droppedForBacklog,
      droppedForBackpressure: this.droppedForBackpressure,
      droppedForStale: this.droppedForStale,
      lastClearedReason: this.lastClearedReason,
      serverVideoClearSupported: this.serverVideoClearSupported,
    };
  }

  beginRequest(source: VisualSourceKind): void {
    this.slots[source] = {
      ...this.slots[source],
      status: "requesting",
      lastError: "",
    };
  }

  activateSource(
    source: VisualSourceKind,
    sourceId: string,
    label: string
  ): { visualEpoch: number; clearEvent: VisualClearEvent | null; cancelInFlight: boolean } {
    const hadPrevious = this.slots[source].enabled || this.slots[source].sourceId !== null;
    this.visualEpoch += 1;
    delete this.pendingFrames[source];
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
    const cancelInFlight = this.invalidateInFlightVisual();
    if (hadPrevious) {
      this.pendingServerClear = true;
      this.lastClearedReason = `${source}_switched`;
    }
    return {
      visualEpoch: this.visualEpoch,
      clearEvent: hadPrevious
        ? {
            type: "input_video_buffer.clear",
            source,
            visual_epoch: this.visualEpoch,
            reason: `${source}_switched`,
          }
        : null,
      cancelInFlight,
    };
  }

  failSource(
    source: VisualSourceKind,
    status: "denied" | "disconnected" | "error",
    errorMessage: string
  ): { visualEpoch: number; clearEvent: VisualClearEvent; cancelInFlight: boolean } {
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
    this.pendingServerClear = true;
    this.lastClearedReason = `${source}_${status}`;
    const cancelInFlight = this.invalidateInFlightVisual();
    return {
      visualEpoch: this.visualEpoch,
      clearEvent: {
        type: "input_video_buffer.clear",
        source,
        visual_epoch: this.visualEpoch,
        reason: `${source}_${status}`,
      },
      cancelInFlight,
    };
  }

  stopSource(
    source: VisualSourceKind,
    reason = "owner_stopped"
  ): { visualEpoch: number; clearEvent: VisualClearEvent; cancelInFlight: boolean } {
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
    this.pendingServerClear = true;
    this.lastClearedReason = `${source}_${reason}`;
    const cancelInFlight = this.invalidateInFlightVisual();
    return {
      visualEpoch: this.visualEpoch,
      clearEvent: {
        type: "input_video_buffer.clear",
        source,
        visual_epoch: this.visualEpoch,
        reason: `${source}_${reason}`,
      },
      cancelInFlight,
    };
  }

  stopAll(reason = "hangup"): { visualEpoch: number; clearEvent: VisualClearEvent; cancelInFlight: boolean } {
    this.visualEpoch += 1;
    delete this.pendingFrames.camera;
    delete this.pendingFrames.screen;
    this.slots.camera = { ...initialSlot("camera"), epoch: this.visualEpoch };
    this.slots.screen = { ...initialSlot("screen"), epoch: this.visualEpoch };
    this.pendingServerClear = true;
    this.lastClearedReason = reason;
    const cancelInFlight = this.invalidateInFlightVisual();
    return {
      visualEpoch: this.visualEpoch,
      clearEvent: {
        type: "input_video_buffer.clear",
        source: "all",
        visual_epoch: this.visualEpoch,
        reason,
      },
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
    const slot = this.slots[input.source];
    const now = input.nowMs ?? input.capturedAtMs;
    if (!slot.enabled || slot.status !== "live" || slot.sourceId !== input.sourceId) {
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
   * Respects WebSocket backpressure and drops stale frames before sending.
   */
  consumeForAudioAppend(options: { nowMs: number; bufferedAmount: number }): {
    payload: VisualAppendPayload;
    sentFrame: CapturedVisualFrame | null;
  } {
    const activeSources = this.snapshot().activeSources;
    if (activeSources.length === 0) {
      delete this.pendingFrames.camera;
      delete this.pendingFrames.screen;
      if (this.pendingServerClear) {
        this.pendingServerClear = false;
        return {
          payload: {
            video_frames: [],
            video_clear: true,
            visual_epoch: this.visualEpoch,
          },
          sentFrame: null,
        };
      }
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
      if (this.pendingServerClear) {
        this.pendingServerClear = false;
        return {
          payload: {
            video_frames: [],
            video_clear: true,
            visual_epoch: this.visualEpoch,
          },
          sentFrame: null,
        };
      }
      return { payload: {}, sentFrame: null };
    }

    // When both camera and screen have fresh frames, prioritize whichever changed more
    // or alternate fairly so neither source starves.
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
    this.pendingServerClear = false;

    return {
      payload: {
        video_frames: [chosen.dataUrl],
        video_frame_meta: [
          {
            source: chosen.source,
            source_id: chosen.sourceId,
            label: chosen.label,
            captured_at_ms: chosen.capturedAtMs,
            visual_epoch: chosen.visualEpoch,
            frame_seq: chosen.frameSeq,
            diff_score: Number(chosen.diffScore.toFixed(4)),
            active_sources: activeSources,
          },
        ],
        visual_epoch: this.visualEpoch,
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
    if (!frame || this.silentMode !== "proactive") return null;
    if (frame.visualEpoch !== this.visualEpoch) return null;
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
    };

    return {
      type: "response.create",
      response: {
        modalities: ["audio", "text"],
        metadata: {
          trigger: "visual_change",
          source: frame.source,
          source_id: frame.sourceId,
          label: frame.label,
          captured_at_ms: frame.capturedAtMs,
          visual_epoch: frame.visualEpoch,
          frame_seq: frame.frameSeq,
          diff_score: Number(frame.diffScore.toFixed(4)),
        },
      },
    };
  }

  /**
   * Inspect an incoming gateway event to detect late responses from a stopped/switched visual source.
   */
  acceptServerEvent(event: {
    type?: string;
    response_id?: string;
    response?: { id?: string; status?: string; metadata?: Record<string, unknown> };
    metadata?: Record<string, unknown>;
  }): { allow: boolean; staleResponseId?: string } {
    const responseId = event.response_id || event.response?.id || null;
    const meta = event.metadata || event.response?.metadata;
    const eventVisualEpoch =
      typeof meta?.visual_epoch === "number" && Number.isInteger(meta.visual_epoch)
        ? meta.visual_epoch
        : null;
    const isVisualTrigger = meta?.trigger === "visual_change" || eventVisualEpoch !== null;

    if (responseId && this.staleResponseIds.has(responseId)) {
      if (event.type === "response.done") {
        this.staleResponseIds.delete(responseId);
      }
      return { allow: false, staleResponseId: responseId };
    }

    if (isVisualTrigger && eventVisualEpoch !== null && eventVisualEpoch < this.visualEpoch) {
      if (responseId) this.staleResponseIds.add(responseId);
      return { allow: false, staleResponseId: responseId ?? undefined };
    }

    if (this.inFlightVisual) {
      if (event.type === "response.created" && responseId && !this.inFlightVisual.responseId) {
        if (this.inFlightVisual.visualEpoch < this.visualEpoch) {
          this.staleResponseIds.add(responseId);
          this.inFlightVisual = null;
          return { allow: false, staleResponseId: responseId };
        }
        this.inFlightVisual.responseId = responseId;
      } else if (
        event.type === "response.done" &&
        responseId &&
        this.inFlightVisual.responseId === responseId
      ) {
        this.inFlightVisual = null;
      }
    }

    if (
      event.type === "output_audio_buffer.cleared" ||
      event.type === "barge_in" ||
      (event.type === "response.done" && event.response?.status && event.response.status !== "completed")
    ) {
      if (this.inFlightVisual && (!responseId || this.inFlightVisual.responseId === responseId)) {
        this.inFlightVisual = null;
      }
    }

    return { allow: true };
  }

  private invalidateInFlightVisual(): boolean {
    if (!this.inFlightVisual) return false;
    if (this.inFlightVisual.responseId) {
      this.staleResponseIds.add(this.inFlightVisual.responseId);
    }
    this.inFlightVisual = null;
    return true;
  }
}
