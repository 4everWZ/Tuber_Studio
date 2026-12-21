import { useCallback, useRef, useState, type MutableRefObject } from "react";
import { apiPost } from "@/shared/api/client";
import type { PrivateCallRecord } from "../types";
import type { CallPlaybackController } from "./PrivatePlayback";
import {
  VisualCoordinator,
  type SilentVisualMode,
  type VisualCoordinatorSnapshot,
  type VisualSourceKind,
} from "./visualCoordinator";
import { classifyMediaError, VisualMediaCaptureManager } from "./visualMediaCapture";

export interface VisualCallHandle {
  abort: AbortController;
  visual: VisualCoordinator;
  visualCapture: VisualMediaCaptureManager;
  ephemeral: boolean;
  callId: string | null;
  ready: boolean;
  invalidated: boolean;
  audioGeneration: number;
  playback?: CallPlaybackController;
  send: (event: Record<string, unknown>) => void;
}

const INITIAL_VISUAL_SNAPSHOT: VisualCoordinatorSnapshot = new VisualCoordinator().snapshot();

export function useCallVisualSharing<TCall extends VisualCallHandle>({
  currentRef,
  topic,
}: {
  currentRef: MutableRefObject<TCall | null>;
  topic: string;
}) {
  const [silentVisualMode, setSilentVisualModeState] = useState<SilentVisualMode>("proactive");
  const [visualState, setVisualState] = useState<VisualCoordinatorSnapshot>(INITIAL_VISUAL_SNAPSHOT);
  const [cameraStream, setCameraStream] = useState<MediaStream | null>(null);
  const [screenStream, setScreenStream] = useState<MediaStream | null>(null);

  const silentVisualModeRef = useRef(silentVisualMode);
  silentVisualModeRef.current = silentVisualMode;

  const syncMediaToServer = useCallback(
    async (
      call: TCall,
      source: VisualSourceKind,
      patch: {
        enabled: boolean;
        state: "off" | "requesting" | "live" | "stopped" | "denied" | "disconnected" | "error";
        source_id?: string | null;
        label?: string;
        reason?: string;
      }
    ) => {
      if (currentRef.current !== call || call.ephemeral || call.invalidated) return;
      try {
        if (!call.callId) {
          const created = await apiPost<
            "/api/v1/agent/private-call/calls",
            PrivateCallRecord,
            { temporary: boolean; topic?: string }
          >("/api/v1/agent/private-call/calls", {
            signal: call.abort.signal,
            body: { temporary: false, ...(topic.trim() ? { topic: topic.trim() } : {}) },
          });
          if (currentRef.current !== call) return;
          call.callId = created.call_id;
        }
        await apiPost<
          "/api/v1/agent/private-call/calls/{call_id}/media",
          PrivateCallRecord,
          typeof patch & { source: VisualSourceKind }
        >("/api/v1/agent/private-call/calls/{call_id}/media", {
          pathParams: { call_id: call.callId },
          signal: call.abort.signal,
          body: { source, ...patch },
        });
      } catch {
        // Media tracking sync is best-effort and must not disrupt an active voice call.
      }
    },
    [currentRef, topic]
  );

  const createCoordinatorAndCapture = useCallback(
    (getCall: () => TCall) => {
      const visual = new VisualCoordinator();
      visual.setSilentMode(silentVisualModeRef.current);
      const visualCapture = new VisualMediaCaptureManager({
        onFrame(frame) {
          const call = getCall();
          if (currentRef.current !== call || !call.ready) return;
          call.visual.enqueueFrame({ ...frame, nowMs: Date.now() });
          setVisualState(call.visual.snapshot());
        },
        onTrackEnded(source, reason) {
          const call = getCall();
          if (currentRef.current !== call) return;
          const stopped = call.visual.stopSource(source, reason);
          setVisualState(call.visual.snapshot());
          if (stopped.clearEvent) {
            call.send(stopped.clearEvent as unknown as Record<string, unknown>);
          }
          if (stopped.cancelInFlight) {
            call.audioGeneration += 1;
            call.playback?.clear();
            call.send({ type: "response.cancel" });
            call.send({ type: "output_audio_buffer.clear" });
          }
          void syncMediaToServer(call, source, {
            enabled: false,
            state: reason === "device_disconnected" ? "disconnected" : "stopped",
            reason,
          });
        },
        onStreamChange(source, stream) {
          const call = getCall();
          if (currentRef.current !== call) return;
          if (source === "camera") setCameraStream(stream);
          else setScreenStream(stream);
        },
      });
      return { visual, visualCapture };
    },
    [currentRef, syncMediaToServer]
  );

  const resetVisualUi = useCallback((snapshot?: VisualCoordinatorSnapshot) => {
    setCameraStream(null);
    setScreenStream(null);
    setVisualState(snapshot ?? INITIAL_VISUAL_SNAPSHOT);
  }, []);

  const startVisualSource = useCallback(
    async (source: VisualSourceKind, mode: "start" | "switch" = "start") => {
      const call = currentRef.current;
      if (!call?.ready || call.invalidated) return;
      if (!call.visual.beginRequest(source)) {
        setVisualState(call.visual.snapshot());
        return;
      }
      setVisualState(call.visual.snapshot());
      try {
        const started =
          source === "camera"
            ? await call.visualCapture.startCamera()
            : mode === "switch"
              ? await call.visualCapture.switchScreen()
              : await call.visualCapture.startScreen();
        if (currentRef.current !== call || call.invalidated || !call.visual.isVisualSharingSupported()) {
          call.visualCapture.stop(source);
          return;
        }
        const activated = call.visual.activateSource(source, started.sourceId, started.label);
        setVisualState(call.visual.snapshot());
        if (activated.clearEvent) {
          call.send(activated.clearEvent as unknown as Record<string, unknown>);
        }
        if (activated.cancelInFlight) {
          call.audioGeneration += 1;
          call.playback?.clear();
          call.send({ type: "response.cancel" });
          call.send({ type: "output_audio_buffer.clear" });
        }
        void syncMediaToServer(call, source, {
          enabled: true,
          state: "live",
          source_id: started.sourceId,
          label: started.label,
          reason: mode === "switch" ? "owner_switched" : "owner_started",
        });
      } catch (error) {
        if (currentRef.current !== call) return;
        const classified = classifyMediaError(error, source);
        if (mode === "switch" && call.visualCapture.getStream(source)) {
          const currentSlot = call.visual.snapshot()[source];
          if (currentSlot.enabled && currentSlot.sourceId) {
            call.visual.activateSource(source, currentSlot.sourceId, currentSlot.label);
            setVisualState(call.visual.snapshot());
            return;
          }
        }
        const failed = call.visual.failSource(source, classified.status, classified.message);
        setVisualState(call.visual.snapshot());
        if (failed.clearEvent) {
          call.send(failed.clearEvent as unknown as Record<string, unknown>);
        }
        void syncMediaToServer(call, source, {
          enabled: false,
          state: classified.status,
          reason: classified.message,
        });
      }
    },
    [currentRef, syncMediaToServer]
  );

  const stopVisualSource = useCallback(
    (source: VisualSourceKind, reason = "owner_stopped") => {
      const call = currentRef.current;
      if (!call) return;
      call.visualCapture.stop(source);
      const stopped = call.visual.stopSource(source, reason);
      setVisualState(call.visual.snapshot());
      if (stopped.clearEvent) {
        call.send(stopped.clearEvent as unknown as Record<string, unknown>);
      }
      if (stopped.cancelInFlight) {
        call.audioGeneration += 1;
        call.playback?.clear();
        call.send({ type: "response.cancel" });
        call.send({ type: "output_audio_buffer.clear" });
      }
      void syncMediaToServer(call, source, {
        enabled: false,
        state: "stopped",
        reason,
      });
    },
    [currentRef, syncMediaToServer]
  );

  const toggleCamera = useCallback(() => {
    const call = currentRef.current;
    if (!call?.ready || !call.visual.isVisualSharingSupported()) return;
    if (call.visual.snapshot().camera.enabled) {
      stopVisualSource("camera", "owner_stopped");
    } else {
      void startVisualSource("camera", "start");
    }
  }, [currentRef, startVisualSource, stopVisualSource]);

  const toggleScreen = useCallback(() => {
    const call = currentRef.current;
    if (!call?.ready || !call.visual.isVisualSharingSupported()) return;
    if (call.visual.snapshot().screen.enabled) {
      stopVisualSource("screen", "owner_stopped");
    } else {
      void startVisualSource("screen", "start");
    }
  }, [currentRef, startVisualSource, stopVisualSource]);

  const switchScreen = useCallback(() => {
    const call = currentRef.current;
    if (!call?.ready || !call.visual.isVisualSharingSupported()) return;
    void startVisualSource("screen", "switch");
  }, [currentRef, startVisualSource]);

  const setSilentVisualMode = useCallback(
    (mode: SilentVisualMode) => {
      setSilentVisualModeState(mode);
      const call = currentRef.current;
      if (call) {
        call.visual.setSilentMode(mode);
        setVisualState(call.visual.snapshot());
      }
    },
    [currentRef]
  );

  return {
    silentVisualMode,
    setSilentVisualMode,
    visualState,
    setVisualState,
    cameraStream,
    screenStream,
    createCoordinatorAndCapture,
    resetVisualUi,
    toggleCamera,
    toggleScreen,
    switchScreen,
  };
}
