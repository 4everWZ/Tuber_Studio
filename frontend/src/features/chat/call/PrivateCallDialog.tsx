import { lazy, Suspense, useEffect, useRef, type RefObject } from "react";
import { studioPath } from "@/shared/api/client";
import type { AssistantAnswerProps } from "../AssistantAnswer";
import styles from "../ChatPage.module.css";
import type { ChatTurn, PrivateCallAvailability, PrivateCallWorkTask, VoiceOrigin } from "../types";
import type { PortraitUiState } from "./PortraitPlayback";
import {
  TranscriptReviewPanel,
  type TranscriptRecord,
  type TranscriptReviewConfig,
} from "./TranscriptReviewPanel";
import { CALL_WORK_STATUS_LABELS } from "./useCallWork";
import type { SilentVisualMode, VisualCoordinatorSnapshot } from "./visualCoordinator";

function VisualStreamPreview({
  source,
  label,
  stream,
}: {
  source: "camera" | "screen";
  label: string;
  stream: MediaStream;
}) {
  const ref = useRef<HTMLVideoElement | null>(null);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.srcObject = stream;
    void el.play().catch(() => {});
    return () => {
      el.pause();
      el.srcObject = null;
    };
  }, [stream]);
  return (
    <figure style={{ margin: 0 }}>
      <video
        ref={ref}
        data-visual-source={source}
        muted
        playsInline
        autoPlay
        width={180}
        aria-label={source === "camera" ? `摄像头预览：${label}` : `屏幕共享预览：${label}`}
      />
      <figcaption style={{ fontSize: "0.78rem" }}>
        {source === "camera" ? "摄像头" : "屏幕共享"} · {label}
      </figcaption>
    </figure>
  );
}

const VISUAL_STATUS_LABELS: Record<string, string> = {
  off: "未开启",
  requesting: "等待授权…",
  live: "采集中",
  stopped: "已停止",
  denied: "未获权限",
  disconnected: "设备已断开",
  error: "采集异常",
};

function describeVisualStatus(state: VisualCoordinatorSnapshot): string {
  if (!state.visualSharingSupported) {
    return "当前语音网关不支持安全画面清理，已禁用摄像头与屏幕共享，语音通话可正常使用。";
  }
  const parts: string[] = [];
  if (state.camera.status !== "off") {
    const label = state.camera.label ? `（${state.camera.label}）` : "";
    const detail = state.camera.lastError ? ` · ${state.camera.lastError}` : "";
    parts.push(`摄像头：${VISUAL_STATUS_LABELS[state.camera.status] ?? state.camera.status}${label}${detail}`);
  }
  if (state.screen.status !== "off") {
    const label = state.screen.label ? `（${state.screen.label}）` : "";
    const detail = state.screen.lastError ? ` · ${state.screen.lastError}` : "";
    parts.push(`屏幕共享：${VISUAL_STATUS_LABELS[state.screen.status] ?? state.screen.status}${label}${detail}`);
  }
  if (!parts.length) {
    return "摄像头与屏幕共享默认关闭，需由你手动开启。";
  }
  if (!state.hasLiveVisual) {
    return `${parts.join("；")}。画面已停止，不会继续发送旧画面。`;
  }
  return parts.join("；");
}

// The call controls stay mounted across routes. Only a delivered answer needs
// the Markdown renderer shared with the chat page.
function PlainAnswer({ turn }: AssistantAnswerProps) {
  return <p>{turn.reply_sections?.join("\n") || turn.reply_text}</p>;
}

const RichAnswer = lazy(() => import("../AssistantAnswer").then(
  m => ({ default: m.AssistantAnswer }),
  () => ({ default: PlainAnswer }),
));

function AssistantAnswer(props: AssistantAnswerProps) {
  return <Suspense fallback={<PlainAnswer {...props} />}><RichAnswer {...props} /></Suspense>;
}

export interface PrivateCallDialogProps {
  open: boolean;
  availability: PrivateCallAvailability | null;
  temporary: boolean;
  onTemporaryChange: (checked: boolean) => void;
  spoken?: string[];
  liveSubtitle?: string;
  receiptError?: boolean;
  canContinue?: boolean;
  continuing?: boolean;
  onContinue?: (value: boolean) => void;
  topic: string;
  onTopicChange: (topic: string) => void;
  optionsOpen: boolean;
  onOptionsToggle: (open: boolean) => void;
  inCall: boolean;
  callReady: boolean;
  callEphemeral: boolean;
  statusText: string;
  muted: boolean;
  showMute: boolean;
  silentVisualMode?: SilentVisualMode;
  onSilentVisualModeChange?: (mode: SilentVisualMode) => void;
  visualState?: VisualCoordinatorSnapshot;
  cameraStream?: MediaStream | null;
  screenStream?: MediaStream | null;
  onToggleCamera?: () => void;
  onToggleScreen?: () => void;
  onSwitchScreen?: () => void;
  avatarProfilesOffered: boolean;
  selectedProfile: string;
  onSelectedProfileChange: (profile: string) => void;
  portraitActive: boolean;
  portraitUi: PortraitUiState;
  videoElRef: RefObject<HTMLVideoElement | null>;
  transcriptRecords: TranscriptRecord[];
  reviewConfig: TranscriptReviewConfig | null;
  confirmHandoff?: (origin: VoiceOrigin, goal: string) => Promise<{ message?: string }>;
  workInput: string;
  onWorkInputChange: (val: string) => void;
  workSending: boolean;
  workAnswer: ChatTurn | null;
  workError: string;
  onSubmitWork: () => void;
  workTasks: PrivateCallWorkTask[];
  taskNote: string;
  onReadTask: (task: PrivateCallWorkTask) => void;
  onStartCall: () => void;
  onToggleMute: () => void;
  onSmoothingChange: (checked: boolean) => void;
  onInterruptAnswer: () => void;
  onEndOrClose: () => void;
  onMinimize: () => void;
  onNativeClose: () => void;
  onPetSlotChange: (el: HTMLDivElement | null) => void;
}

export function PrivateCallDialog({
  open,
  availability,
  temporary,
  onTemporaryChange,
  spoken = [],
  liveSubtitle = "",
  receiptError,
  canContinue,
  continuing,
  onContinue,
  topic,
  onTopicChange,
  optionsOpen,
  onOptionsToggle,
  inCall,
  callReady,
  callEphemeral,
  statusText,
  muted,
  showMute,
  silentVisualMode = "proactive",
  onSilentVisualModeChange,
  visualState,
  cameraStream = null,
  screenStream = null,
  onToggleCamera,
  onToggleScreen,
  onSwitchScreen,
  avatarProfilesOffered,
  selectedProfile,
  onSelectedProfileChange,
  portraitActive,
  portraitUi,
  videoElRef,
  transcriptRecords,
  reviewConfig,
  confirmHandoff,
  workInput,
  onWorkInputChange,
  workSending,
  workAnswer,
  workError,
  onSubmitWork,
  workTasks,
  taskNote,
  onReadTask,
  onStartCall,
  onToggleMute,
  onSmoothingChange,
  onInterruptAnswer,
  onEndOrClose,
  onMinimize,
  onNativeClose,
  onPetSlotChange,
}: PrivateCallDialogProps) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (open) {
      if (!dialog.open) {
        if (typeof dialog.showModal === "function") {
          dialog.showModal();
        } else {
          dialog.setAttribute("open", "");
        }
      }
    } else if (dialog.open) {
      if (typeof dialog.close === "function") {
        dialog.close();
      } else {
        dialog.removeAttribute("open");
      }
    }
  }, [open]);

  const recordings = availability?.recordings;
  const recordingLinks = [
    ["mature", "常规版通话实录"],
    ["q", "Q 版通话实录"],
  ] as const;
  const hasRecordings = Boolean(recordings?.mature || recordings?.q);

  return (
    <dialog
      ref={dialogRef}
      id="private-call-dialog"
      className={styles.callDialog}
      aria-labelledby="private-call-title"
      onCancel={(event) => {
        event.preventDefault();
        onEndOrClose();
      }}
      onClose={(event) => {
        // A state-driven close (including minimize) also queues a native close event.
        if (open && !event.currentTarget.open) onNativeClose();
      }}
    >
      <h2 id="private-call-title">
        {availability?.character ? `与 ${availability.character} 通话` : "私有语音通话"}
      </h2>

      <div id="private-call-recordings" className="actions" hidden={!hasRecordings}>
        {recordingLinks.map(([profile, label]) => {
          const url = recordings?.[profile];
          if (!url) return null;
          return (
            <a key={profile} href={studioPath(url)} target="_blank" rel="noopener">
              {label}
            </a>
          );
        })}
      </div>

      {avatarProfilesOffered && (
        <label>
          通话形象{" "}
          <select
            disabled={inCall}
            value={selectedProfile}
            onChange={(event) => onSelectedProfileChange(event.target.value)}
          >
            <option value="">仅语音</option>
            <option value="original">常规版</option>
            <option value="q">Q 版</option>
          </select>
        </label>
      )}

      {portraitActive && (
        <>
          <video
            ref={videoElRef}
            playsInline
            autoPlay
            hidden={!portraitUi.videoVisible}
            width={240}
            aria-label="实时通话形象"
          />
          <div>{portraitUi.caption}</div>
          {portraitUi.smoothingSupported && (
            <label
              className="check-field"
              title="音视频同时增加接收缓冲，播放可能稍晚"
              hidden={!portraitUi.smoothingVisible}
            >
              <input
                type="checkbox"
                checked={portraitUi.smoothingChecked}
                onChange={(event) => onSmoothingChange(event.target.checked)}
              />
              <span>减少画面卡顿</span>
            </label>
          )}
          <button
            type="button"
            hidden={!portraitUi.interruptVisible}
            onClick={onInterruptAnswer}
          >
            打断回答
          </button>
        </>
      )}

      <label className="check-field">
        <input
          type="checkbox"
          id="private-call-temporary"
          checked={temporary}
          disabled={inCall}
          onChange={(event) => onTemporaryChange(event.target.checked)}
        />
        <span>临时通话</span>
      </label>

      <details
        id="private-call-options"
        open={optionsOpen}
        hidden={temporary}
        onToggle={(event) => onOptionsToggle((event.currentTarget as HTMLDetailsElement).open)}
      >
        <summary>指定通话话题</summary>
        {canContinue && (
          <label className="check-field">
            <input
              type="checkbox"
              checked={Boolean(continuing && !topic.trim())}
              disabled={inCall || Boolean(topic.trim())}
              onChange={(event) => onContinue?.(event.target.checked)}
            />
            <span>接着聊刚才的私聊话题</span>
          </label>
        )}
        <label>
          话题（可选）
          <input
            id="private-call-topic"
            maxLength={500}
            disabled={inCall}
            value={topic}
            onChange={(event) => onTopicChange(event.target.value)}
          />
        </label>
      </details>

      <div ref={onPetSlotChange} id="private-call-pet-slot" />

      <p id="private-call-summary">
        {temporary
          ? "临时通话在挂断后清空。建议佩戴耳机。"
          : "明确交办的原话和结果会回到对话。建议佩戴耳机。"}
      </p>

      <p id="private-call-state" role="status">
        {statusText}
      </p>

      {inCall && liveSubtitle && (
        <p id="private-call-live-subtitle" role="status" aria-live="polite">
          {liveSubtitle}
        </p>
      )}

      {inCall && callReady && visualState && (
        <section id="private-call-visual-controls" aria-label="通话画面来源">
          <div className="actions">
            <button
              id="private-call-camera-toggle"
              type="button"
              aria-pressed={visualState.camera.enabled}
              disabled={!visualState.visualSharingSupported || visualState.camera.status === "requesting"}
              onClick={onToggleCamera}
            >
              {visualState.camera.enabled ? "停止摄像头" : "开启摄像头"}
            </button>
            <button
              id="private-call-screen-toggle"
              type="button"
              aria-pressed={visualState.screen.enabled}
              disabled={!visualState.visualSharingSupported || visualState.screen.status === "requesting"}
              onClick={onToggleScreen}
            >
              {visualState.screen.enabled ? "停止共享屏幕" : "共享屏幕"}
            </button>
            {visualState.screen.enabled && (
              <button
                id="private-call-screen-switch"
                type="button"
                disabled={!visualState.visualSharingSupported || visualState.screen.status === "requesting"}
                onClick={onSwitchScreen}
              >
                切换共享窗口
              </button>
            )}
            <button
              id="private-call-interrupt"
              type="button"
              onClick={onInterruptAnswer}
            >
              打断当前播报
            </button>
          </div>
          <label className="check-field">
            <input
              id="private-call-silent-visual-mode"
              type="checkbox"
              disabled={!visualState.visualSharingSupported}
              checked={silentVisualMode === "proactive"}
              onChange={(event) =>
                onSilentVisualModeChange?.(event.target.checked ? "proactive" : "quiet")
              }
            />
            <span>静默时画面明显变化主动开口（取消则保持安静）</span>
          </label>
          <p id="private-call-visual-status" role="status">
            {describeVisualStatus(visualState)}
          </p>
          {(cameraStream || screenStream) && (
            <div
              id="private-call-visual-previews"
              style={{ display: "flex", flexWrap: "wrap", gap: "0.5rem", marginBlock: "0.35rem" }}
            >
              {cameraStream && (
                <VisualStreamPreview
                  source="camera"
                  label={visualState.camera.label || "默认摄像头"}
                  stream={cameraStream}
                />
              )}
              {screenStream && (
                <VisualStreamPreview
                  source="screen"
                  label={visualState.screen.label || "共享屏幕"}
                  stream={screenStream}
                />
              )}
            </div>
          )}
        </section>
      )}

      {inCall && !callEphemeral && spoken.length > 0 && (
        <details id="private-call-spoken">
          <summary>本次已播完 {spoken.length} 句</summary>
          <ol>{spoken.map((line, index) => <li key={index}>{line}</li>)}</ol>
        </details>
      )}
      {receiptError && <p role="status">部分播放回执未能核对，已播记录可能不完整。</p>}

      <form
        id="private-call-work"
        hidden={!callReady || callEphemeral}
        onSubmit={(event) => {
          event.preventDefault();
          onSubmitWork();
        }}
      >
        <label>
          通话中的文字交办
          <textarea
            id="private-call-work-input"
            rows={2}
            required
            value={workInput}
            onChange={(event) => onWorkInputChange(event.target.value)}
          />
        </label>
        <button type="submit" disabled={workSending}>
          发送到 Chats
        </button>
        <div id="private-call-work-result" role="status">
          {workAnswer && <AssistantAnswer turn={workAnswer} />}
          {workError}
        </div>
      </form>

      <p id="private-call-task-note" role="status">
        {taskNote}
      </p>

      <div id="private-call-task-results" hidden={workTasks.length === 0}>
        {workTasks.map((task) => {
          const headline = `${CALL_WORK_STATUS_LABELS[task.status] ?? "交办"} · ${task.goal}`;
          return (
            <section key={task.id}>
              <p role="status">{headline}</p>
              {task.message && (
                <div>
                  <AssistantAnswer turn={{ reply_format: "markdown", reply_text: task.message }} />
                </div>
              )}
              <button
                type="button"
                hidden={task.status !== "completed" || !task.message}
                onClick={() => onReadTask(task)}
              >
                朗读结果
              </button>
            </section>
          );
        })}
      </div>

      <TranscriptReviewPanel
        records={transcriptRecords}
        config={reviewConfig}
        confirmHandoff={confirmHandoff}
      />

      <div className="actions">
        <button
          id="private-call-start"
          type="button"
          disabled={inCall}
          onClick={onStartCall}
        >
          开始通话
        </button>
        <button
          id="private-call-mute"
          type="button"
          hidden={!showMute}
          aria-pressed={muted}
          onClick={onToggleMute}
        >
          {muted ? "恢复播放" : "播放静音"}
        </button>
        {inCall && <button type="button" onClick={onMinimize}>最小化通话</button>}
        <button id="private-call-end" type="button" onClick={onEndOrClose}>
          {inCall ? "挂断" : "关闭"}
        </button>
      </div>
    </dialog>
  );
}
