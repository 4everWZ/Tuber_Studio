import { useState } from "react";
import styles from "./LiveWorkbench.module.css";
import type { GameStatusData, LiveBrainStatusData } from "./types";

export interface LiveBrainPanelProps {
  brain: LiveBrainStatusData | null;
  gameStatus: GameStatusData | null;
  liveState?: string;
  canAct: boolean;
  busy: boolean;
  onToggleVoiceBridge: (start: boolean) => Promise<void>;
}

function formatOccupancy(value: number | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "0.0%";
  return `${value.toFixed(1)}%`;
}

export function LiveBrainPanel({
  brain,
  gameStatus,
  liveState,
  canAct,
  busy,
  onToggleVoiceBridge,
}: LiveBrainPanelProps) {
  const [expanded, setExpanded] = useState(false);

  const generation = brain?.generation ?? brain?.arbiter?.generation ?? 0;
  const interruptCount = brain?.interrupt_count ?? brain?.arbiter?.interrupt_count ?? 0;
  const slow = brain?.cognitive_brain;
  const occupancyPct = slow?.occupancy_percent ?? 0;
  const compactCount = slow?.compact_count ?? 0;
  const brief = brain?.brief ?? slow?.brief;
  const arbiter = brain?.arbiter;
  const voiceBridge = brain?.voice_bridge;

  const bridgeActive = Boolean(voiceBridge?.active);
  const bridgeConfigured = voiceBridge?.configured ?? false;
  const sessionRunning = liveState !== undefined && liveState !== "stopped";
  const bridgeToggleDisabled =
    busy || !canAct || (!bridgeActive && (!bridgeConfigured || !sessionRunning));

  const bridgeBadgeText = bridgeActive
    ? `连麦桥运行中${voiceBridge?.utterance_count ? ` · ${voiceBridge.utterance_count} 句` : ""}`
    : bridgeConfigured
      ? "连麦桥未开启"
      : "Omni 实时语音未配置";

  const gameOwner = gameStatus?.owner === "operator" ? "号主接管 (operator)" : "工坊托管 (studio)";
  const gameName =
    gameStatus?.active_status?.display_name || gameStatus?.active_game_id || "未激活游戏";
  const planSteps = brief?.plan_steps ?? [];
  const callbackJokes = brief?.callback_jokes ?? [];

  return (
    <section
      id="live-brain-panel"
      className={`panel ${styles.brainPanel}`}
      aria-label="双脑状态面板"
    >
      <div className={styles.brainHeader}>
        <div className={styles.topBarCluster}>
          <button
            type="button"
            id="live-brain-toggle"
            className={styles.compactBtn}
            aria-expanded={expanded}
            aria-controls="live-brain-details"
            onClick={() => setExpanded((prev) => !prev)}
          >
            {expanded ? "▾ 收起双脑状态面板" : "▸ 双脑状态面板"}
          </button>
          <span className={styles.statusPill} data-brain-fast-summary>
            快脑 gen {generation} · 打断 {interruptCount}
          </span>
          <span className={styles.statusPill} data-brain-slow-summary>
            慢脑 131K {formatOccupancy(occupancyPct)} · 压缩 {compactCount}
          </span>
          <span className={styles.statusPill} data-brain-game-summary>
            🎮 {gameName} · {gameOwner}
          </span>
        </div>

        <div className={styles.topBarCluster}>
          <span
            className={`${styles.statusPill} ${bridgeActive ? styles.statusPillLive : ""}`}
            data-voice-bridge-badge
            role="status"
          >
            🎙️ 号主语音连麦桥：{bridgeBadgeText}
          </span>
          <button
            type="button"
            id="live-voice-bridge-toggle"
            data-voice-bridge-toggle
            className={bridgeActive ? styles.compactBtn : `primary ${styles.compactBtn}`}
            disabled={bridgeToggleDisabled}
            aria-pressed={bridgeActive}
            title={
              !bridgeActive && !bridgeConfigured
                ? "请先配置 Omni 实时语音连接"
                : !bridgeActive && !sessionRunning
                  ? "请先开播后再开启号主语音连麦桥"
                  : undefined
            }
            onClick={() => void onToggleVoiceBridge(!bridgeActive)}
          >
            {bridgeActive ? "断开语音连麦桥" : "开启语音连麦桥"}
          </button>
        </div>
      </div>

      {expanded && (
        <div id="live-brain-details" className={styles.brainGrid}>
          <article className={styles.brainCard} data-brain-section="fast">
            <h3>快脑状态（Fast Brain）</h3>
            <dl className={styles.brainMetrics}>
              <div>
                <dt>utterance_generation</dt>
                <dd data-brain-generation>{generation}</dd>
              </div>
              <div>
                <dt>打断次数</dt>
                <dd data-brain-interrupts>{interruptCount}</dd>
              </div>
              <div>
                <dt>仲裁循环</dt>
                <dd>{arbiter?.running ? "运行中" : "待机"}</dd>
              </div>
              <div>
                <dt>主动解说次数 / 冷却</dt>
                <dd>
                  {arbiter?.proactive_count ?? 0} 次 /{" "}
                  {arbiter?.proactive_cooldown_seconds ?? 30}s
                </dd>
              </div>
            </dl>
            {(brain?.interrupted_spoken || arbiter?.interrupted_spoken_pending) && (
              <p className={styles.deskHint} data-brain-interrupted-spoken>
                被打断未说完：{brain?.interrupted_spoken || "待续接"}
              </p>
            )}
          </article>

          <article className={styles.brainCard} data-brain-section="slow">
            <h3>慢脑 131K 窗口（Slow Brain）</h3>
            <dl className={styles.brainMetrics}>
              <div>
                <dt>窗口占用率</dt>
                <dd data-brain-occupancy>{formatOccupancy(occupancyPct)}</dd>
              </div>
              <div>
                <dt>压缩次数</dt>
                <dd data-brain-compacts>{compactCount}</dd>
              </div>
              <div>
                <dt>Token 用量</dt>
                <dd>
                  {slow?.active_tokens ?? 0} / {slow?.configured_tokens ?? 131072}
                </dd>
              </div>
              <div>
                <dt>刷新 / 待处理事件</dt>
                <dd>
                  {slow?.refresh_count ?? 0} 次 · 队列 {slow?.pending_events ?? 0}
                  {slow?.refresh_in_flight ? "（更新中）" : ""}
                </dd>
              </div>
            </dl>
            {slow?.last_refresh_error && (
              <p className={styles.deskError} role="status">
                慢脑刷新异常：{slow.last_refresh_error}
              </p>
            )}
          </article>

          <article className={styles.brainCard} data-brain-section="brief">
            <h3>
              实时认知简报（CognitiveBrief · r{brief?.revision ?? 0}）
            </h3>
            <dl className={styles.brainMetrics}>
              <div>
                <dt>当前目标（active_goal）</dt>
                <dd data-brief-goal>{brief?.active_goal || "暂无特定目标"}</dd>
              </div>
              <div>
                <dt>情绪姿态（emotional_stance）</dt>
                <dd data-brief-stance>{brief?.emotional_stance || "natural"}</dd>
              </div>
              <div>
                <dt>连贯叙事（running_narrative）</dt>
                <dd data-brief-narrative>{brief?.running_narrative || "等待本场上下文积累"}</dd>
              </div>
            </dl>
            {planSteps.length > 0 && (
              <div className={styles.brainSubList}>
                <strong>计划步骤（plan_steps）</strong>
                <ol className={styles.brainBriefList} data-brief-steps>
                  {planSteps.map((step, idx) => (
                    <li key={`${idx}-${step}`}>{step}</li>
                  ))}
                </ol>
              </div>
            )}
            {callbackJokes.length > 0 && (
              <div className={styles.brainSubList}>
                <strong>可回收热梗（callback_jokes）</strong>
                <ul className={styles.brainBriefList} data-brief-callbacks>
                  {callbackJokes.map((joke, idx) => (
                    <li key={`${idx}-${joke}`}>{joke}</li>
                  ))}
                </ul>
              </div>
            )}
          </article>

          <article className={styles.brainCard} data-brain-section="game">
            <h3>游戏执行器（Game Executor）</h3>
            <dl className={styles.brainMetrics}>
              <div>
                <dt>当前游戏</dt>
                <dd>{gameName}</dd>
              </div>
              <div>
                <dt>控制权归属</dt>
                <dd data-game-owner>{gameOwner}</dd>
              </div>
              <div>
                <dt>规划器 / Hook</dt>
                <dd>
                  {gameStatus?.planner_enabled === false ? "规划器已关闭" : "规划器启用"} ·{" "}
                  {arbiter?.game_executor_hook_attached ? "Hook 已挂载" : "Hook 未挂载"}
                </dd>
              </div>
              <div>
                <dt>派发统计</dt>
                <dd>
                  队列 {arbiter?.game_queue_depth ?? 0} · 已执行{" "}
                  {arbiter?.game_dispatches_executed ?? 0} · 错误{" "}
                  {arbiter?.game_dispatch_errors ?? 0}
                </dd>
              </div>
            </dl>
          </article>
        </div>
      )}
    </section>
  );
}
