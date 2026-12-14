import { useCallback, useEffect, useRef, useState } from "react";
import { apiPost, apiRequest, studioPath, studioWsUrl } from "@/shared/api/client";
import { errorMessage } from "@/shared/lib/errors";
import { BroadcastStage } from "./BroadcastStage";
import styles from "./OverlayPlayer.module.css";
import type {
  ExtendedLiveShowsStatusData,
  ObsLayoutId,
} from "./consoleTypes";
import { buildSilentWavBlob } from "./liveControls";
import type {
  LiveViewData,
  OverlayActiveJob,
  OverlayPlayMessage,
  OverlayWsMessage,
  PlaybackSnapshot,
} from "./types";

const AUTH_CLOSE_CODES = new Set([1008, 4401, 4403]);

function readRequestedLayout(): ObsLayoutId | null {
  if (typeof window === "undefined") return null;
  const raw = new URLSearchParams(window.location.search).get("layout");
  if (raw === "game" || raw === "karaoke" || raw === "chat") return raw;
  return null;
}

function readShowsEnabled(): boolean {
  if (typeof window === "undefined") return true;
  return new URLSearchParams(window.location.search).get("shows") !== "0";
}

function computeMouth(job: OverlayActiveJob | null, audio: HTMLAudioElement): number {
  if (!job?.started || audio.paused || audio.ended || audio.muted || audio.volume === 0) {
    return 0;
  }
  const activity = job.activity;
  if (!activity?.envelope?.length || !activity.step) return 0;
  return activity.envelope[Math.floor(audio.currentTime / activity.step)] || 0;
}

function computePlayedProgress(
  job: OverlayActiveJob,
  audio: HTMLAudioElement
): { position: number; playedChars: number; playedText: string } {
  const position = Number.isFinite(audio.currentTime) ? Math.max(0, audio.currentTime) : 0;
  const duration = typeof job.duration === "number" && job.duration > 0 ? job.duration : 0;
  const fullText = job.text ?? "";
  let playedChars = 0;
  let playedText = "";
  if (job.started && fullText) {
    if (duration > 0) {
      const ratio = Math.min(1, Math.max(0, position / duration));
      playedChars = Math.min(fullText.length, Math.max(0, Math.round(fullText.length * ratio)));
      playedText = fullText.slice(0, playedChars).slice(0, 240);
    } else if (position > 0) {
      playedText = fullText.slice(0, 240);
      playedChars = playedText.length;
    }
  }
  return { position, playedChars, playedText };
}

function buildProjectionPlayback(
  job: OverlayActiveJob | null,
  audio: HTMLAudioElement
): PlaybackSnapshot | null {
  if (!job) return null;
  return {
    song: job.media ?? null,
    text: job.text ?? null,
    animation_id: job.animation_id ?? null,
    emotion: job.emotion ?? null,
    position: audio.currentTime,
    duration: job.duration,
    started: job.started,
    paused: audio.paused,
    mouth: computeMouth(job, audio),
  };
}

export function OverlayPlayerApp() {
  const [projectionView, setProjectionView] = useState<LiveViewData | null>(null);
  const [shows, setShows] = useState<ExtendedLiveShowsStatusData | null>(null);
  const [connectionStatus, setConnectionStatus] = useState<{
    text: string;
    error: boolean;
  }>({ text: "正在连接播放器…", error: false });
  const [audioUnlockNeeded, setAudioUnlockNeeded] = useState(false);

  const audioRef = useRef<HTMLAudioElement | null>(null);
  const socketRef = useRef<WebSocket | null>(null);
  const activeRef = useRef<OverlayActiveJob | null>(null);
  const knownOwnerRef = useRef(false);
  const generationRef = useRef(0);
  const coreGenerationRef = useRef(0);
  const reconnectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const viewRef = useRef<LiveViewData | null>(null);
  const loadingRef = useRef(false);
  const unmountedRef = useRef(false);

  const getAudio = useCallback((): HTMLAudioElement => {
    if (!audioRef.current) {
      const audio = new Audio();
      audio.preload = "auto";
      audioRef.current = audio;
    }
    return audioRef.current;
  }, []);

  const readCurrentMouth = useCallback(() => {
    return computeMouth(activeRef.current, getAudio());
  }, [getAudio]);

  const draw = useCallback(() => {
    const currentView = viewRef.current;
    if (!currentView) return;
    const audio = getAudio();
    const playback = buildProjectionPlayback(activeRef.current, audio) ?? currentView.playback ?? null;
    setProjectionView({ ...currentView, playback });
  }, [getAudio]);

  const sendWs = useCallback((payload: Record<string, unknown>) => {
    const socket = socketRef.current;
    if (socket && socket.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify(payload));
    }
  }, []);

  const isJobValid = useCallback((job: OverlayActiveJob | null): job is OverlayActiveJob => {
    return Boolean(job && activeRef.current === job && job.generation === generationRef.current);
  }, []);

  const acknowledge = useCallback(
    (type: string, job: OverlayActiveJob, error?: unknown) => {
      if (!isJobValid(job)) return;
      sendWs({
        type,
        job_id: job.job_id,
        playback_token: job.playback_token,
        ...(error ? { error: String(error).slice(0, 300) } : {}),
      });
    },
    [isJobValid, sendWs]
  );

  const report = useCallback(() => {
    const job = activeRef.current;
    if (!job?.started || !knownOwnerRef.current) return;
    const audio = getAudio();
    const { position, playedChars, playedText } = computePlayedProgress(job, audio);
    sendWs({
      type: "progress",
      job_id: job.job_id,
      playback_token: job.playback_token,
      position,
      paused: audio.paused,
      mouth: computeMouth(job, audio),
      played_chars: playedChars,
      played_text: playedText,
    });
  }, [getAudio, sendWs]);

  const stopPlayback = useCallback(() => {
    generationRef.current += 1;
    activeRef.current = null;
    const audio = getAudio();
    audio.onplaying = null;
    audio.onended = null;
    audio.onerror = null;
    try {
      audio.pause?.();
    } catch {
      // Ignore synthetic media cleanup failures
    }
    audio.removeAttribute?.("src");
    try {
      audio.load?.();
    } catch {
      // Ignore unimplemented jsdom HTMLMediaElement.load
    }
    if (viewRef.current) {
      viewRef.current = { ...viewRef.current, playback: null };
    }
    draw();
  }, [getAudio, draw]);

  const failPlayback = useCallback(
    (job: OverlayActiveJob, error: unknown, autoplay = false) => {
      if (!isJobValid(job)) return;
      acknowledge("failed", job, error);
      stopPlayback();
      setConnectionStatus({
        text: `音频未播放：${String(error).slice(0, 140)}`,
        error: true,
      });
      if (autoplay) {
        setAudioUnlockNeeded(true);
      }
    },
    [isJobValid, acknowledge, stopPlayback]
  );

  const playJob = useCallback(
    async (message: OverlayPlayMessage) => {
      stopPlayback();
      const job: OverlayActiveJob = {
        ...message,
        generation: generationRef.current,
        started: false,
      };
      activeRef.current = job;

      if (!message.audio_ref) {
        failPlayback(job, "播放指令缺少音频文件");
        return;
      }

      const audio = getAudio();
      audio.volume =
        typeof message.volume === "number" ? Math.max(0, Math.min(1, message.volume)) : 1;

      audio.onplaying = () => {
        if (!isJobValid(job)) return;
        if (!job.started) {
          job.started = true;
          acknowledge("started", job);
        }
        setAudioUnlockNeeded(false);
        setConnectionStatus({ text: "", error: false });
        report();
        draw();
      };

      audio.onended = () => {
        if (!isJobValid(job)) return;
        if (!job.started) {
          failPlayback(job, "音频未开始便结束");
          return;
        }
        acknowledge("ended", job);
        stopPlayback();
        setConnectionStatus({ text: "", error: false });
      };

      audio.onerror = () => {
        failPlayback(job, audio.error?.message || "音频读取失败");
      };

      audio.src = studioPath(message.audio_ref);
      try {
        await audio.play();
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        const isAutoplay = err instanceof Error && err.name === "NotAllowedError";
        failPlayback(job, msg, isAutoplay);
      }
    },
    [stopPlayback, failPlayback, getAudio, isJobValid, acknowledge, report, draw]
  );

  const sync = useCallback(async () => {
    if (loadingRef.current || unmountedRef.current) return;
    loadingRef.current = true;
    try {
      const requestedLayout = readRequestedLayout();
      const viewPath = requestedLayout
        ? `/api/v1/live/view?layout=${requestedLayout}`
        : "/api/v1/live/view";

      const [viewRes, showsRes] = await Promise.allSettled([
        apiRequest<LiveViewData>(viewPath, { method: "GET" }),
        apiRequest<ExtendedLiveShowsStatusData>("/api/v1/live/shows/status", {
          method: "GET",
          cache: "no-store",
        }),
      ]);
      if (unmountedRef.current) return;
      if (viewRes.status === "fulfilled") {
        viewRef.current = viewRes.value;
        draw();
      }
      if (showsRes.status === "fulfilled" && showsRes.value && typeof showsRes.value === "object") {
        setShows(showsRes.value);
      }
    } catch {
      // The playback websocket owns connection failure and cancellation.
    } finally {
      loadingRef.current = false;
    }
  }, [draw]);

  const connect = useCallback(() => {
    if (unmountedRef.current || typeof WebSocket === "undefined") return;
    if (reconnectTimerRef.current) {
      clearTimeout(reconnectTimerRef.current);
      reconnectTimerRef.current = null;
    }

    const socket = new WebSocket(studioWsUrl("/ws/overlay"));
    socketRef.current = socket;

    socket.onopen = () => {
      if (socketRef.current !== socket || unmountedRef.current) return;
      setConnectionStatus({ text: "已连接，等待播放权确认", error: false });
    };

    socket.onmessage = (event) => {
      if (socketRef.current !== socket || unmountedRef.current) return;
      let message: OverlayWsMessage | { type: "scene" };
      try {
        message = JSON.parse(String(event.data)) as OverlayWsMessage | { type: "scene" };
      } catch {
        return;
      }

      if (message.type === "hello") {
        knownOwnerRef.current = true;
        setConnectionStatus({ text: "", error: false });
        void sync();
      } else if (message.type === "standby") {
        knownOwnerRef.current = false;
        stopPlayback();
        setConnectionStatus({
          text: message.reason || "已有播放页面，当前待机",
          error: false,
        });
        void sync();
      } else if (message.type === "play" && knownOwnerRef.current) {
        if (typeof message.generation === "number") {
          if (message.generation < coreGenerationRef.current) {
            return;
          }
          coreGenerationRef.current = message.generation;
        }
        const current = activeRef.current;
        if (
          current?.job_id !== message.job_id ||
          current?.playback_token !== message.playback_token
        ) {
          void playJob(message);
        }
      } else if (message.type === "preempt") {
        if (typeof message.generation === "number") {
          if (message.generation < coreGenerationRef.current) {
            return;
          }
          coreGenerationRef.current = message.generation;
        }
        const current = activeRef.current;
        if (!message.job_id || !current || current.job_id === message.job_id) {
          if (current && knownOwnerRef.current && current.started) {
            const audio = getAudio();
            const { position, playedChars, playedText } = computePlayedProgress(current, audio);
            sendWs({
              type: "progress",
              job_id: current.job_id,
              playback_token: current.playback_token,
              position,
              paused: true,
              mouth: 0,
              played_chars: playedChars,
              played_text: playedText,
              preempted: true,
              ...(typeof message.generation === "number"
                ? { generation: message.generation }
                : {}),
            });
          }
          stopPlayback();
          setConnectionStatus({ text: "", error: false });
        }
      } else if (message.type === "stop") {
        const current = activeRef.current;
        if (!message.job_id || !current || current.job_id === message.job_id) {
          stopPlayback();
          setConnectionStatus({ text: "", error: false });
        }
      } else if (message.type === "character") {
        stopPlayback();
        void sync();
      } else if (message.type === "scene") {
        void sync();
      } else if (
        message.type === "media-control" &&
        knownOwnerRef.current &&
        activeRef.current?.job_id === message.job_id
      ) {
        const audio = getAudio();
        if (message.paused) {
          audio.pause?.();
          report();
          draw();
        } else {
          const job = activeRef.current;
          void audio.play().catch((err) => {
            if (job) {
              failPlayback(job, err instanceof Error ? err.message : String(err));
            }
          });
        }
      }
    };

    socket.onerror = () => {
      if (socketRef.current !== socket || unmountedRef.current) return;
      setConnectionStatus({ text: "播放器连接失败，检查服务与凭证。", error: true });
    };

    socket.onclose = (event) => {
      if (socketRef.current !== socket) return;
      socketRef.current = null;
      knownOwnerRef.current = false;
      stopPlayback();
      if (unmountedRef.current) return;
      if (AUTH_CLOSE_CODES.has(event.code)) {
        setConnectionStatus({
          text: "播放器凭证无效，请从工作台打开新的播放器。",
          error: true,
        });
        return;
      }
      setConnectionStatus({
        text: "播放器已断线，正在重连；未完成任务不会重播。",
        error: true,
      });
      reconnectTimerRef.current = setTimeout(() => {
        connect();
      }, 3000);
    };
  }, [sync, stopPlayback, playJob, getAudio, report, draw, failPlayback, sendWs]);

  useEffect(() => {
    unmountedRef.current = false;

    const cleanup = () => {
      unmountedRef.current = true;
      if (reconnectTimerRef.current) {
        clearTimeout(reconnectTimerRef.current);
        reconnectTimerRef.current = null;
      }
      stopPlayback();
      const socket = socketRef.current;
      socketRef.current = null;
      if (socket) {
        socket.onopen = null;
        socket.onmessage = null;
        socket.onerror = null;
        socket.onclose = null;
        socket.close();
      }
    };

    const tickTimer = setInterval(draw, 100);
    const heartbeatTimer = setInterval(report, 500);
    const refreshTimer = setInterval(() => {
      void sync();
    }, 1000);

    const onPageHide = () => {
      clearInterval(tickTimer);
      clearInterval(heartbeatTimer);
      clearInterval(refreshTimer);
      cleanup();
    };
    if (typeof window !== "undefined") {
      window.addEventListener("pagehide", onPageHide);
    }

    void (async () => {
      if (typeof window !== "undefined") {
        const token = new URLSearchParams(window.location.hash.slice(1)).get("token");
        if (token) {
          try {
            await apiPost("/api/v1/system/auth/overlay", { body: { token } });
            window.history.replaceState(
              null,
              "",
              window.location.pathname + window.location.search
            );
          } catch (error) {
            if (!unmountedRef.current) {
              setConnectionStatus({ text: errorMessage(error, "播放器凭证无效"), error: true });
            }
            return;
          }
        }
      }
      await sync();
      connect();
    })();

    return () => {
      clearInterval(tickTimer);
      clearInterval(heartbeatTimer);
      clearInterval(refreshTimer);
      if (typeof window !== "undefined") {
        window.removeEventListener("pagehide", onPageHide);
      }
      cleanup();
    };
  }, [draw, report, sync, connect, stopPlayback]);

  const handleUnlockAudio = async () => {
    const blob = buildSilentWavBlob();
    const url = URL.createObjectURL(blob);
    const unlock = new Audio(url);
    try {
      await unlock.play();
      unlock.pause?.();
      setAudioUnlockNeeded(false);
      setConnectionStatus({ text: "音频已启用，等待下一次播报", error: false });
    } catch {
      setConnectionStatus({
        text: "请允许站点自动播放音频，再注入下一条事件。",
        error: true,
      });
    } finally {
      URL.revokeObjectURL(url);
    }
  };

  const requestedLayout = readRequestedLayout();
  const showsEnabled = readShowsEnabled();

  return (
    <div className={styles.overlayRoot}>
      <BroadcastStage
        id="scene"
        className={styles.sceneBox}
        scene={projectionView?.scene}
        view={projectionView}
        shows={shows}
        layout={requestedLayout}
        showsEnabled={showsEnabled}
        readMouth={readCurrentMouth}
      />
      <span
        id="connection"
        hidden={!connectionStatus.text}
        className={
          connectionStatus.error
            ? `connection error ${styles.connection} ${styles.connectionError}`
            : `connection ${styles.connection}`
        }
      >
        {connectionStatus.text}
      </span>
      <button
        type="button"
        id="enable-audio"
        className={`enable-audio ${styles.enableAudio}`}
        hidden={!audioUnlockNeeded}
        onClick={() => void handleUnlockAudio()}
      >
        启用浏览器音频
        <small>启用后接收下一次播报；失败任务不会重播</small>
      </button>
    </div>
  );
}
