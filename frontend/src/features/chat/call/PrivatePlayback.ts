export interface PlaybackSpan {
  node: AudioBufferSourceNode;
  response: string;
  item: string;
  offset: number;
  start: number;
  end: number;
  ack: number;
}

export interface RealtimeAudioEvent {
  type?: string;
  response_id?: string;
  response?: { id?: string; status?: string };
  metadata?: { epoch?: number; model_speak?: boolean };
  content_index?: number;
  transcript?: string;
  epoch?: number;
  item_id?: string;
  sample_rate_hz?: number;
  format?: string;
  delta?: string;
  [key: string]: unknown;
}

export interface CallPlaybackController {
  muted: boolean;
  readonly queue: PlaybackSpan[];
  acknowledge: () => void;
  speaking: () => boolean;
  setMuted: (muted: boolean) => void;
  clear: () => void;
  event: (event: RealtimeAudioEvent) => void;
  activeSubtitle?: () => string;
  rejectResponse?: (responseId: string) => void;
  diagnose?: (action: string, cause: string, code?: string | number | null) => void;
  gateway?: (event: Record<string, unknown>) => Promise<void> | void;
  close?: () => void;
}

export const PRIVATE_SPEECH_RMS_THRESHOLD = 0.012;
const SPEECH_WINDOW_SECONDS = 0.02;

interface PlayedPcm {
  buffer: AudioBuffer;
  start: number;
  end: number;
}

function playedEnergy(span: PlayedPcm, from: number, to: number): number {
  const { buffer, start } = span;
  const samples = buffer.getChannelData(0);
  const secondsPerSample = 1 / buffer.sampleRate;
  const first = Math.max(0, (from - start) * buffer.sampleRate);
  const last = Math.min(samples.length, (to - start) * buffer.sampleRate);
  let energy = 0;
  for (let index = Math.floor(first); index < last; index++) {
    const overlap = Math.min(last, index + 1) - Math.max(first, index);
    energy += samples[index] ** 2 * overlap;
  }
  return energy * secondsPerSample;
}

export interface PresentedSpeech {
  epoch: number;
  response_id: string;
  item_id: string;
  content_index: number;
  segment: number;
  end_ms: number;
  played_ms: number;
  transcript: string;
}

interface SpeechPart {
  response: string;
  item: string;
  index: number;
  epoch: number;
  ms: number;
  end: number;
  paired: boolean;
  pending?: { ms: number; end: number };
  text: string;
  cut: number;
  audioDone: boolean;
  transcript?: string;
  complete: boolean;
  invalid: boolean;
  segments: { ms: number; end: number; text: string }[];
  confirmed: number;
}

export function endsPlayback(event: RealtimeAudioEvent): boolean {
  return event.type === "output_audio_buffer.cleared" || event.type === "barge_in" ||
    (event.type === "turn.signal" && event.event === "barge_in") ||
    (event.type === "response.done" && event.response?.status !== "completed");
}

export function playbackBoundary(event: RealtimeAudioEvent): boolean {
  return event.type === "response.done" ||
    /^response\.(output_)?audio(_transcript)?\.done$/.test(event.type || "") ||
    /^response\.(output_)?audio_transcript\.delta$/.test(event.type || "");
}

interface SubtitleCue {
  response: string;
  start: number;
  end: number;
  text: string;
}

interface SubtitleTrack {
  response: string;
  firstStart: number;
  lastStart: number;
  lastEnd: number;
  clauseText: string;
  hasDelta: boolean;
}

export class PrivatePlayback implements CallPlaybackController {
  private readonly context: AudioContext;
  private readonly send: (event: Record<string, unknown>) => void;
  readonly queue: PlaybackSpan[] = [];
  private readonly recentlyPlayed: PlayedPcm[] = [];
  private readonly cancelled = new Set<string | null>();
  private readonly parts = new Map<string, SpeechPart>();
  private readonly subtitleTracks = new Map<string, SubtitleTrack>();
  private readonly subtitleCues: SubtitleCue[] = [];
  private readonly confirmed?: (speech: PresentedSpeech) => void;
  private readonly onSubtitle?: (text: string) => void;
  private lastSubtitle = "";
  private epoch = -1;
  private tail = 0;
  private response: string | null = null;
  private offset = 0;
  muted = false;

  constructor(
    context: AudioContext,
    send: (event: Record<string, unknown>) => void,
    confirmed?: (speech: PresentedSpeech) => void,
    onSubtitle?: (text: string) => void
  ) {
    this.confirmed = confirmed;
    this.onSubtitle = onSubtitle;
    this.context = context;
    this.send = send;
  }

  rejectResponse(responseId: string): void {
    this.cancelled.add(responseId);
    if (this.response === responseId) {
      this.clear();
    } else {
      for (let i = this.subtitleCues.length - 1; i >= 0; i -= 1) {
        if (this.subtitleCues[i].response === responseId) {
          this.subtitleCues.splice(i, 1);
        }
      }
      this.emitSubtitle(this.activeSubtitle());
    }
  }

  activeSubtitle(): string {
    if (this.muted || this.context.state !== "running") return "";
    const presented = this.context.getOutputTimestamp?.().contextTime;
    if (typeof presented !== "number" || !Number.isFinite(presented)) return "";
    let current = "";
    for (const cue of this.subtitleCues) {
      if (this.cancelled.has(cue.response)) continue;
      if (cue.start <= presented && presented <= cue.end + 0.35) {
        current = cue.text;
      }
    }
    return current;
  }

  private emitSubtitle(next: string): void {
    if (next === this.lastSubtitle) return;
    this.lastSubtitle = next;
    this.onSubtitle?.(next);
  }

  acknowledge(): void {
    if (this.context.state !== "running") {
      this.emitSubtitle("");
      return;
    }
    const presented = this.context.getOutputTimestamp?.().contextTime;
    if (typeof presented !== "number" || !Number.isFinite(presented)) {
      this.emitSubtitle("");
      return;
    }
    for (const [key, part] of this.parts) {
      while (!part.invalid && part.confirmed < part.segments.length) {
        const segment = part.segments[part.confirmed];
        if (presented < segment.end) break;
        const end = Math.ceil(segment.ms);
        this.confirmed?.({
          response_id: part.response, item_id: part.item, content_index: part.index, epoch: part.epoch,
          segment: part.confirmed++, transcript: segment.text, end_ms: end, played_ms: end,
        });
      }
      if (part.complete && (part.invalid || part.confirmed === part.segments.length)) {
        this.parts.delete(key);
      }
    }
    while (this.subtitleCues.length && this.subtitleCues[0].end + 0.35 < presented) {
      this.subtitleCues.shift();
    }
    this.emitSubtitle(this.activeSubtitle());
    const windowStart = presented - SPEECH_WINDOW_SECONDS;
    while (this.recentlyPlayed.length && this.recentlyPlayed[0].end <= windowStart) {
      this.recentlyPlayed.shift();
    }

    while (this.queue.length && this.queue[0].start < presented) {
      const span = this.queue[0];
      const played = Math.floor(span.offset + (Math.min(span.end, presented) - span.start) * 1000);
      if (played > span.ack) {
        this.send({
          type: "playback.ack",
          response_id: span.response,
          item_id: span.item,
          played_ms: played,
          committed_ms: played,
        });
        span.ack = played;
      }
      if (presented < span.end) break;
      if (span.node.buffer && span.end > windowStart) {
        this.recentlyPlayed.push({ buffer: span.node.buffer, start: span.start, end: span.end });
      }
      this.queue.shift()?.node.disconnect();
    }
  }

  speaking(): boolean {
    return this.speechRms() > PRIVATE_SPEECH_RMS_THRESHOLD;
  }

  /** RMS of the last 20 ms of PCM presented by the output device. */
  speechRms(): number {
    if (this.muted || this.context.state !== "running") return 0;
    const time = this.context.getOutputTimestamp?.().contextTime;
    if (typeof time !== "number" || !Number.isFinite(time)) return 0;
    const from = time - SPEECH_WINDOW_SECONDS;
    let energy = 0;
    for (const span of this.recentlyPlayed) {
      if (span.end > from && span.start < time) energy += playedEnergy(span, from, time);
    }
    for (const span of this.queue) {
      if (span.start >= time) break;
      if (span.end > from && span.node.buffer) {
        energy += playedEnergy({ buffer: span.node.buffer, start: span.start, end: span.end }, from, time);
      }
    }
    return Math.sqrt(energy / SPEECH_WINDOW_SECONDS);
  }

  setMuted(muted: boolean): void {
    if (muted) {
      this.clear();
      this.cancelled.add(this.response);
    }
    this.muted = muted;
  }

  clear(): void {
    this.acknowledge();
    for (const span of this.queue) {
      this.cancelled.add(span.response);
      span.node.stop();
      span.node.disconnect();
    }
    this.parts.clear();
    this.subtitleTracks.clear();
    this.subtitleCues.length = 0;
    this.queue.length = 0;
    this.recentlyPlayed.length = 0;
    this.tail = 0;
    this.emitSubtitle("");
  }

  private partKey(response: string, event: RealtimeAudioEvent): string {
    return JSON.stringify([response, event.item_id, event.content_index ?? 0]);
  }

  private trackSubtitlePcm(response: string, event: RealtimeAudioEvent, start: number, end: number): void {
    const key = this.partKey(response, event);
    const existing = this.subtitleTracks.get(key);
    if (existing) {
      existing.lastStart = start;
      existing.lastEnd = end;
    } else {
      this.subtitleTracks.set(key, {
        response,
        firstStart: start,
        lastStart: start,
        lastEnd: end,
        clauseText: "",
        hasDelta: false,
      });
    }
  }

  private trackSubtitleBoundary(response: string, event: RealtimeAudioEvent): void {
    const key = this.partKey(response, event);
    const track = this.subtitleTracks.get(key);
    if (!track) return;
    if (event.type?.endsWith("transcript.delta") && typeof event.delta === "string") {
      track.hasDelta = true;
      const chunk = event.delta;
      if (chunk.trim() && /[。！？!?.][”’」』）]*\s*$/u.test(track.clauseText)) {
        track.clauseText = chunk.trimStart();
      } else {
        track.clauseText += chunk;
      }
      const text = track.clauseText.trim();
      if (text) {
        this.subtitleCues.push({
          response,
          start: track.lastStart,
          end: track.lastEnd,
          text,
        });
      }
    } else if (event.type?.endsWith("transcript.done") && typeof event.transcript === "string") {
      if (!track.hasDelta && event.transcript.trim()) {
        this.subtitleCues.push({
          response,
          start: track.firstStart,
          end: track.lastEnd,
          text: event.transcript.trim(),
        });
      }
    } else if (event.type === "response.done") {
      for (const [trackKey, item] of this.subtitleTracks) {
        if (item.response === response) this.subtitleTracks.delete(trackKey);
      }
    }
  }

  private trackPcm(response: string, event: RealtimeAudioEvent, duration: number): void {
    if (!this.confirmed || !event.item_id) return;
    const key = this.partKey(response, event);
    const part: SpeechPart = this.parts.get(key) ?? {
      response, item: event.item_id, index: event.content_index ?? 0, epoch: Math.max(0, this.epoch),
      ms: 0, end: 0, audioDone: false, complete: false, invalid: false, segments: [],
      paired: event.metadata?.model_speak === true, text: "", cut: 0, confirmed: 0,
    };
    if (part.audioDone || part.complete) part.invalid = true;
    if (part.pending || !event.metadata?.model_speak) part.paired = false;
    part.pending = { ms: part.ms, end: part.end };
    part.ms += duration * 1000;
    part.end = this.tail;
    this.parts.set(key, part);
  }

  private boundary(response: string, event: RealtimeAudioEvent): void {
    if (event.type === "response.done") {
      // Failed/cancelled responses also emit audio.done and transcript.done.
      for (const part of this.parts.values()) {
        if (part.response !== response || part.complete) continue;
        part.complete = true;
        if (!part.audioDone || typeof part.transcript !== "string" || !part.transcript.startsWith(part.text)) continue;
        if (part.paired && (part.pending || part.transcript !== part.text)) continue;
        const text = part.transcript.slice(part.cut).trim();
        if (text) part.segments.push({ ms: part.ms, end: part.end, text });
      }
      return;
    }
    const part = this.parts.get(this.partKey(response, event));
    if (!part || part.complete) return;
    if (event.type?.endsWith("transcript.delta")) {
      // Omni pairs model_speak PCM with one transcript delta per buffer. A new
      // clause starts on the first buffer bearing text; never estimate from text length.
      if (!part.pending || typeof event.delta !== "string") {
        if (part.paired) part.invalid = true;
        return;
      }
      if (part.paired && event.delta?.trim() && /[。！？!?.][”’」』）]*\s*$/u.test(part.text)) {
        part.segments.push({ ...part.pending, text: part.text.slice(part.cut) });
        part.cut = part.text.length;
      }
      if (part.paired) part.text += event.delta;
      part.pending = undefined;
    } else if (event.type?.endsWith("transcript.done")) {
      if (part.transcript !== undefined && part.transcript !== event.transcript) part.invalid = true;
      part.transcript = event.transcript;
    } else {
      part.audioDone = true;
    }
  }

  event(event: RealtimeAudioEvent): void {
    const response = event.response_id || event.response?.id || null;
    const epoch = event.metadata?.epoch ?? event.epoch;
    if (Number.isInteger(epoch) && typeof epoch === "number") {
      if (epoch < this.epoch) return;
      if (epoch > this.epoch) {
        this.clear();
        this.epoch = epoch;
      }
    }
    if (endsPlayback(event)) {
      this.cancelled.add(response || this.response);
      this.clear();
      return;
    }
    if (response && !this.cancelled.has(response) && playbackBoundary(event)) {
      this.trackSubtitleBoundary(response, event);
      if (this.confirmed) this.boundary(response, event);
      return;
    }
    if (
      (event.type !== "response.audio.delta" && event.type !== "response.output_audio.delta") ||
      !response ||
      this.cancelled.has(response)
    ) {
      return;
    }
    if (this.muted) {
      this.cancelled.add(response);
      return;
    }

    const rate = event.sample_rate_hz ?? 24000;
    if (
      !Number.isInteger(rate) ||
      rate < 8000 ||
      rate > 96000 ||
      (event.format ?? "pcm16") !== "pcm16" ||
      typeof event.delta !== "string" ||
      event.delta.length > 1048576 ||
      this.tail - this.context.currentTime > 10
    ) {
      throw new Error("语音输出格式或积压超限");
    }

    const bytes = Uint8Array.from(atob(event.delta), (char) => char.charCodeAt(0));
    if (!bytes.length) return;
    const pcm = new Int16Array(bytes.buffer);
    const buffer = this.context.createBuffer(1, pcm.length, rate);
    buffer.copyToChannel(
      Float32Array.from(pcm, (sample) => sample / 32768),
      0
    );
    const node = this.context.createBufferSource();
    node.buffer = buffer;
    node.connect(this.context.destination);
    const start = Math.max(this.context.currentTime, this.tail);
    this.tail = start + buffer.duration;
    if (response !== this.response) {
      this.response = response;
      this.offset = 0;
    }
    this.queue.push({
      node,
      response,
      item: event.item_id || `item_${response}`,
      offset: this.offset,
      start,
      end: this.tail,
      ack: -1,
    });
    this.offset += buffer.duration * 1000;
    node.start(start);
    this.trackSubtitlePcm(response, event, start, this.tail);
    this.trackPcm(response, event, buffer.duration);
  }
}
