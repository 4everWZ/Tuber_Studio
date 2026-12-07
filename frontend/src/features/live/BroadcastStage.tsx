import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { studioPath } from "@/shared/api/client";
import styles from "./BroadcastStage.module.css";
import { Live2DAvatarCanvas } from "./Live2DAvatarCanvas";
import { Oc3DAvatarCanvas } from "./Oc3DAvatarCanvas";
import { OcAvatarStage } from "./OcAvatarStage";
import { ShowStageLayer } from "./ShowStageLayer";
import type {
  ExtendedLiveShowsStatusData,
  LivePollState,
  ObsLayoutId,
  RundownRuntimeState,
} from "./consoleTypes";
import { formatSongQuality, sanitizeCoverUrl } from "./liveControls";
import type {
  ColdDirectorStatusData,
  LiveViewData,
  OvertimeStatusData,
  SceneData,
} from "./types";

const COLD_TIER_LABELS: Record<number, string> = {
  0: "活跃互动",
  1: "暖场闲聊",
  2: "自娱整活",
  3: "深夜伴播",
};

const COLD_TIER_TEXT_LABELS: Record<string, string> = {
  active_conversation: "活跃互动",
  warmup_banter: "暖场闲聊",
  interactive_rotation: "自娱整活",
  cozy_companion_radio: "深夜陪伴电台",
};

const RUNDOWN_KIND_LABELS: Record<string, string> = {
  chat: "闲聊",
  draw_and_guess: "你画我猜",
  turtle_soup: "海龟汤",
  roast_radio: "锐评电台",
  song_party: "听歌会",
  stardew_valley: "星露谷",
  pvz: "植物大战僵尸",
};

function formatCountdown(seconds: number | undefined): string {
  const safe = Math.max(0, Math.floor(seconds ?? 0));
  const hrs = Math.floor(safe / 3600);
  const mins = Math.floor((safe % 3600) / 60);
  const secs = safe % 60;
  if (hrs > 0) {
    return `${String(hrs).padStart(2, "0")}:${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
  }
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

export interface BroadcastStageProps {
  id?: string;
  view?: LiveViewData | null;
  scene?: SceneData | null;
  shows?: ExtendedLiveShowsStatusData | null;
  overtime?: OvertimeStatusData | null;
  coldDirector?: ColdDirectorStatusData | null;
  rundown?: RundownRuntimeState | null;
  poll?: LivePollState | null;
  layout?: ObsLayoutId | null;
  showsEnabled?: boolean;
  readMouth?: () => number | undefined;
  onLive2DState?: (active: boolean) => void;
  onWarning?: (message: string) => void;
  className?: string;
}

export function resolveBroadcastLayout(
  explicitLayout: ObsLayoutId | null | undefined,
  scene: SceneData | null | undefined,
  shows: ExtendedLiveShowsStatusData | null | undefined
): ObsLayoutId {
  if (explicitLayout === "chat" || explicitLayout === "karaoke" || explicitLayout === "game") {
    return explicitLayout;
  }
  const active = shows?.scene_layout?.active_layout;
  if (active === "chat" || active === "karaoke" || active === "game") {
    return active;
  }
  if (scene?.background === "transparent") {
    return "game";
  }
  return "chat";
}

export function BroadcastStage({
  id,
  view,
  scene,
  shows,
  overtime,
  coldDirector,
  rundown,
  poll,
  layout,
  showsEnabled = true,
  readMouth,
  onLive2DState,
  onWarning,
  className,
}: BroadcastStageProps) {
  const activeScene = scene !== undefined ? scene : view?.scene ?? null;
  const resolvedLayout = resolveBroadcastLayout(layout, activeScene, shows);
  const isGame = resolvedLayout === "game";
  const stageWidth = activeScene?.width || 1920;
  const stageHeight = activeScene?.height || 1080;

  const viewportRef = useRef<HTMLDivElement | null>(null);
  const [scaleState, setScaleState] = useState<{ scale: number; left: number; top: number }>({
    scale: 1,
    left: 0,
    top: 0,
  });
  const [failedAssets, setFailedAssets] = useState<Set<string>>(() => new Set());
  const [oc3dActive, setOc3dActive] = useState(false);
  const [live2dActive, setLive2dActive] = useState(false);
  const [live2dFailed, setLive2dFailed] = useState(false);
  const [reducedMotion, setReducedMotion] = useState<boolean>(() =>
    typeof window !== "undefined" && typeof window.matchMedia === "function"
      ? window.matchMedia("(prefers-reduced-motion: reduce)").matches
      : false
  );

  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return undefined;
    const mq = window.matchMedia("(prefers-reduced-motion: reduce)");
    setReducedMotion(mq.matches);
    const onMqChange = () => setReducedMotion(mq.matches);
    mq.addEventListener?.("change", onMqChange);
    return () => mq.removeEventListener?.("change", onMqChange);
  }, []);

  const fit = useCallback(() => {
    const viewport = viewportRef.current;
    if (!viewport) return;
    const vw = viewport.clientWidth;
    const vh = viewport.clientHeight;
    if (!vw || !vh) {
      setScaleState({ scale: 1, left: 0, top: 0 });
      return;
    }
    const nextScale = Math.min(vw / stageWidth, vh / stageHeight);
    setScaleState({
      scale: nextScale > 0 ? nextScale : 1,
      left: (vw - stageWidth * nextScale) / 2,
      top: (vh - stageHeight * nextScale) / 2,
    });
  }, [stageWidth, stageHeight]);

  useEffect(() => {
    fit();
    const viewport = viewportRef.current;
    if (!viewport || typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(() => fit());
    observer.observe(viewport);
    return () => observer.disconnect();
  }, [fit]);

  const live2dManifest = view?.live2d?.status === "available" ? view.live2d : null;
  const live2dModelKey = live2dManifest?.model ?? "";

  useEffect(() => {
    setLive2dActive(false);
    setLive2dFailed(false);
  }, [live2dModelKey]);

  const usableAssets = useMemo(() => {
    const raw = view?.assets ?? [];
    return raw.filter((asset) => {
      const rawUrl = asset.url || (asset.path ? `/${asset.path}` : "");
      if (!rawUrl) return false;
      return !failedAssets.has(studioPath(rawUrl));
    });
  }, [view?.assets, failedAssets]);

  const activeAsset = useMemo(
    () => usableAssets.find((asset) => asset.id === "idle") || usableAssets[0] || null,
    [usableAssets]
  );

  const markAssetFailed = useCallback(
    (src: string) => {
      setFailedAssets((prev) => {
        if (prev.has(src)) return prev;
        const next = new Set(prev);
        next.add(src);
        return next;
      });
      onWarning?.("角色素材加载失败，画面已降级为可用素材");
    },
    [onWarning]
  );

  // Playback & lyrics resolution
  const playback = view?.playback ?? null;
  const media = playback?.song || playback?.media || null;
  const song = media?.song ?? null;
  const position = playback?.position ?? 0;
  const songPct = Math.min(100, Math.max(0, (position / (playback?.duration || 1)) * 100));
  const queuedSongs = (view?.queue || []).filter((q) => q.media);

  // Shows, Overtime, ColdDirector & Rundown resolution
  const activeOvertime = overtime !== undefined ? overtime : shows?.overtime ?? null;
  const activeColdDirector =
    coldDirector !== undefined ? coldDirector : shows?.cold_director ?? null;
  const activeRundown = rundown !== undefined ? rundown : shows?.rundown ?? null;
  const activePoll = poll !== undefined ? poll : shows?.poll ?? null;
  const drawGuess = shows?.draw_and_guess ?? null;
  const turtleSoup = shows?.turtle_soup ?? null;
  const roastRadio = shows?.roast_radio ?? null;

  const hasDrawGuess = Boolean(
    drawGuess && (drawGuess.active || (drawGuess.state === "finished" && drawGuess.word))
  );
  const hasTurtleSoup = Boolean(
    turtleSoup?.active || (turtleSoup?.state === "finished" && turtleSoup?.answer)
  );
  const hasRoastRadio = Boolean(roastRadio?.active);
  const hasPoll = Boolean(activePoll && activePoll.phase === "started");
  const hasActiveShow = showsEnabled && (hasDrawGuess || hasTurtleSoup || hasRoastRadio || hasPoll);

  const rightSlotMode: "show" | "karaoke" | "danmaku" | "empty" = hasActiveShow
    ? "show"
    : resolvedLayout === "karaoke" || (resolvedLayout === "chat" && (Boolean(song) || queuedSongs.length > 0))
      ? "karaoke"
      : resolvedLayout === "game"
        ? "empty"
        : "danmaku";

  // Collapse now-playing pill into TopBroadcastRibbon when RightStageSlot is occupied by a show or in game mode
  const showRibbonNowPlaying = Boolean(song && (rightSlotMode === "show" || isGame));

  // Overtime math
  const threshold =
    activeOvertime?.threshold && activeOvertime.threshold > 0 ? activeOvertime.threshold : 100;
  const energy = Math.max(0, activeOvertime?.energy ?? 0);
  const energyPct = Math.min(100, Math.round((energy / threshold) * 100));
  const hasColdTier = typeof activeColdDirector?.tier === "number";

  // Rundown segment label
  const currentSeg = activeRundown?.current_segment;
  const segmentTitle =
    currentSeg?.title ||
    (currentSeg?.kind ? RUNDOWN_KIND_LABELS[currentSeg.kind] || currentSeg.kind : "节目环节");

  // Events: danmaku + latest gift toast
  const recentEvents = view?.events ?? [];
  const danmakuList = recentEvents
    .filter((ev) => ev.type === "chat" || ev.type === "gift")
    .slice(-7);
  const latestGift = recentEvents.filter((ev) => ev.type === "gift").at(-1) ?? null;

  // Lower-third caption/lyrics: hides cleanly when idle
  const lyricsList = song?.lyrics ?? [];
  const activeLyricLine = lyricsList.filter((entry) => entry.time <= position).at(-1)?.text ?? "";
  const captionText = song
    ? activeLyricLine
    : playback?.started && playback.text
      ? playback.text
      : "";

  // Mouth reactivity
  const mouthSample = Math.max(0, Math.min(1, readMouth?.() ?? playback?.mouth ?? 0));
  const isSpeaking = Boolean(playback?.started && !playback.paused && mouthSample > 0.04);

  const backgroundClass =
    isGame || activeScene?.background === "transparent"
      ? styles.bgTransparent
      : activeScene?.background === "ocean"
        ? styles.bgOcean
        : styles.bgAquaJournal;

  const themeClass = isGame || activeScene?.background === "ocean" ? styles.themeDarkGlass : styles.themeLight;

  const avatarVisible = view?.performance?.pets_enabled ?? true;
  const charName = view?.character?.name || "当前主播";
  const channelTitle =
    activeScene?.title ||
    (resolvedLayout === "karaoke"
      ? `${charName} · 听歌会`
      : resolvedLayout === "game"
        ? `${charName} · 游戏节目`
        : `${charName} 的直播间`);

  const ocManifest = view?.oc_avatar?.status === "available" ? view.oc_avatar : null;
  const oc3dUrl =
    ocManifest?.renderer === "glb" &&
    ocManifest.model_3d_url &&
    !failedAssets.has(studioPath(ocManifest.model_3d_url))
      ? ocManifest.model_3d_url
      : null;

  useEffect(() => {
    setOc3dActive(false);
  }, [oc3dUrl]);

  const ocAvatar =
    ocManifest?.idle_url && !failedAssets.has(studioPath(ocManifest.idle_url)) ? ocManifest : null;

  const renderAvatarContent = () => {
    if (!avatarVisible) return null;
    const showLive2D = Boolean(!oc3dActive && live2dManifest && !live2dFailed);
    let fallback: React.ReactNode = null;
    if (!oc3dActive && (!showLive2D || !live2dActive)) {
      if (ocAvatar) {
        fallback = (
          <OcAvatarStage
            manifest={ocAvatar}
            mouthSample={mouthSample}
            characterName={charName}
            reducedMotion={reducedMotion}
            className={`${styles.avatarImg} ${styles.ocPortraitImg} ${isGame ? `${styles.avatarImgPip} ${styles.ocPortraitImgPip}` : ""}`}
            onError={markAssetFailed}
          />
        );
      } else if (activeAsset) {
        const rawUrl = activeAsset.url || (activeAsset.path ? `/${activeAsset.path}` : "");
        const url = studioPath(rawUrl);
        const still = activeAsset.still_url ? studioPath(activeAsset.still_url) : "";
        const stillUsable = Boolean(still && !failedAssets.has(still));

        if (reducedMotion && !stillUsable && url.toLowerCase().endsWith(".gif")) {
          fallback = (
            <span className={`${styles.avatarEmpty} avatar-empty`}>
              {charName}
            </span>
          );
        } else {
          const source = reducedMotion && stillUsable ? still : url;
          fallback = (
            <img
              className={`${styles.avatarImg} ${isGame ? styles.avatarImgPip : ""}`}
              src={source}
              alt={charName}
              draggable={false}
              onError={() => markAssetFailed(source)}
            />
          );
        }
      } else if (!oc3dUrl) {
        fallback = <span className={`${styles.avatarEmpty} avatar-empty`}>等待角色素材</span>;
      }
    }

    return (
      <>
        {fallback}
        {showLive2D && live2dManifest && (
          <Live2DAvatarCanvas
            manifest={live2dManifest}
            playback={view?.playback}
            readMouth={readMouth}
            onState={(active) => {
              if (active) {
                setLive2dActive(true);
              } else {
                setLive2dActive(false);
                setLive2dFailed(true);
              }
              onLive2DState?.(active);
            }}
          />
        )}
        {oc3dUrl && ocManifest && (
          <Oc3DAvatarCanvas
            modelUrl={oc3dUrl}
            variant={ocManifest.variant}
            layoutMode={isGame ? "pip" : "stage"}
            playback={view?.playback}
            readMouth={readMouth}
            characterName={charName}
            reducedMotion={reducedMotion}
            className={`${styles.oc3dCanvas} ${isGame ? styles.oc3dCanvasPip : ""}`}
            onActive={setOc3dActive}
            onError={(failedUrl) => {
              setOc3dActive(false);
              markAssetFailed(failedUrl);
            }}
          />
        )}
      </>
    );
  };

  const renderKaraokePanel = () => {
    const coverUrl = sanitizeCoverUrl(song?.cover);
    const qualityText = formatSongQuality(song?.quality);
    const detail = song
      ? [
          media?.mode === "sing" ? "角色演唱" : song.artist || "曲库音源",
          media?.requester ? `点歌 · ${media.requester}` : null,
          qualityText || null,
        ]
          .filter(Boolean)
          .join(" · ")
      : "发送「点歌 歌名」即可加入点歌队列";

    return (
      <div className={styles.karaokeStack} data-karaoke-panel>
        <section className={styles.rightCard} aria-label="当前播放">
          <div className={styles.sectionHeader}>
            <h3 className={styles.sectionTitle}>♫ 正在播放</h3>
            <span className={styles.sectionPill}>
              {song ? (media?.mode === "sing" ? "LIVE 演唱" : "曲库伴播") : "待命中"}
            </span>
          </div>
          <div className={styles.nowRow}>
            <div className={styles.disc}>
              {coverUrl ? (
                <img className={styles.discImg} src={coverUrl} alt="" referrerPolicy="no-referrer" />
              ) : (
                <span>♪</span>
              )}
            </div>
            <div className={styles.songMeta}>
              <p className={styles.songTitle}>{song?.title || "等待下一首歌"}</p>
              <p className={styles.songSub}>{detail}</p>
            </div>
          </div>
          <div className={styles.songProgress}>
            <div className={styles.songProgressFill} style={{ width: `${song ? songPct : 0}%` }} />
          </div>
        </section>

        <section className={`${styles.rightCard} ${styles.queueCard}`} aria-label="点歌队列">
          <div className={styles.sectionHeader}>
            <h3 className={styles.sectionTitle}>待播歌单</h3>
            <span className={styles.sectionPill}>{queuedSongs.length} 首排队</span>
          </div>
          {queuedSongs.length > 0 ? (
            <ol className={styles.queueList}>
              {queuedSongs.slice(0, 6).map((q, idx) => (
                <li key={q.id} className={styles.queueItem}>
                  <span className={styles.queueIndex}>{String(idx + 1).padStart(2, "0")}</span>
                  <div className={styles.queueInfo}>
                    <span className={styles.queueSongTitle}>{q.media?.song?.title ?? q.text ?? ""}</span>
                    <span className={styles.queueRequester}>
                      {q.requester || "观众"} · {q.media?.mode === "sing" ? "角色演唱" : "直接播放"}
                    </span>
                  </div>
                </li>
              ))}
            </ol>
          ) : (
            <p className={styles.queueEmpty}>还没有排队的歌，发送「点歌 + 歌名」即可点播。</p>
          )}
        </section>
      </div>
    );
  };

  const renderDanmakuFeed = () => (
    <div className={styles.danmakuFeed} data-danmaku-feed aria-label="直播间弹幕气泡">
      {danmakuList.length > 0 ? (
        danmakuList.map((ev, idx) => {
          const author = ev.display_name || ev.requester || "水友";
          const isGift = ev.type === "gift";
          return (
            <div
              key={ev.id ?? `${author}-${idx}`}
              className={`${styles.danmakuBubble} ${isGift ? styles.danmakuGiftBubble : ""}`}
            >
              <span
                className={`${styles.danmakuAvatarBadge} ${isGift ? styles.danmakuGiftBadge : ""}`}
                aria-hidden="true"
              >
                {isGift ? "礼" : author.slice(0, 1).toUpperCase()}
              </span>
              <div className={styles.danmakuBody}>
                <div className={styles.danmakuMeta}>
                  <span className={styles.danmakuAuthor}>{author}</span>
                  <span className={styles.danmakuRoleBadge}>{isGift ? "心意投喂" : "弹幕"}</span>
                </div>
                <p className={styles.danmakuText}>{ev.text || ""}</p>
              </div>
            </div>
          );
        })
      ) : (
        <div className={styles.danmakuIdleHint}>实时弹幕气泡区 · 等待水友发言</div>
      )}
    </div>
  );

  return (
    <div
      id={id}
      ref={viewportRef}
      className={[styles.viewport, className].filter(Boolean).join(" ")}
      style={{ aspectRatio: `${stageWidth}/${stageHeight}` }}
    >
      <div
        className={[styles.stage, backgroundClass, themeClass].join(" ")}
        data-broadcast-stage
        data-stage-layout={resolvedLayout}
        data-stage-theme={isGame ? "dark_glass" : "aqua_journal"}
        style={{
          width: `${stageWidth}px`,
          height: `${stageHeight}px`,
          transform: `scale(${scaleState.scale})`,
          left: `${scaleState.left}px`,
          top: `${scaleState.top}px`,
        }}
      >
        {/* ── 1. TopBroadcastRibbon (y: 16..76) ── */}
        <header
          className={`${styles.topRibbon} ${isGame ? styles.topRibbonGame : ""}`}
          data-stage-zone="top-ribbon"
          aria-label="直播顶栏信息条"
        >
          <div className={`${styles.ribbonCluster} ${isGame ? styles.ribbonCapsule : ""}`}>
            <span className={styles.liveDot} aria-hidden="true" />
            <span className={styles.channelTitle}>{channelTitle}</span>
            <span className={styles.characterChip}>{charName}</span>
            {view?.muted && <span className={styles.mutedChip}>已静音</span>}
            {(view?.state === "winding_down" || shows?.state === "winding_down" || view?.winding_down?.active || shows?.winding_down?.active) && (
              <span className={styles.mutedChip} data-stage-winding-down>
                正在收尾下播
              </span>
            )}
          </div>

          <div className={styles.ribbonCluster}>
            {activeRundown?.active && (
              <div id="rundown-stage-pill" className={styles.rundownPill}>
                <span>{segmentTitle}</span>
                <span className={styles.rundownTimer}>
                  {activeRundown.paused
                    ? "已暂停"
                    : activeRundown.waiting_graceful_finish
                      ? "等待本局结束"
                      : formatCountdown(activeRundown.remaining_seconds)}
                </span>
              </div>
            )}

            {activeOvertime?.active && (
              <section id="overtime-hud" className={styles.overtimeCapsule} aria-label="加班能量条">
                <span className={styles.overtimeTitle}>加班能量</span>
                <div
                  className={styles.overtimeTrack}
                  role="progressbar"
                  aria-valuenow={energyPct}
                  aria-valuemin={0}
                  aria-valuemax={100}
                >
                  <div className={styles.overtimeFill} style={{ width: `${energyPct}%` }} />
                </div>
                <span id="overtime-energy-pct" className={styles.overtimeMeta}>
                  能量 {energyPct}%
                </span>
                <span id="overtime-minutes" className={styles.overtimeMeta}>
                  +{activeOvertime.overtime_minutes ?? 0} 分钟
                  {activeOvertime.max_overtime_minutes ? `/${activeOvertime.max_overtime_minutes}m` : ""}
                </span>
                <span id="overtime-countdown" className={styles.rundownTimer}>
                  {formatCountdown(activeOvertime.remaining_seconds)}
                </span>
                {activeOvertime.last_event_line && (
                  <span id="overtime-status-line" className={styles.overtimeStatusLine}>
                    {activeOvertime.last_event_line}
                  </span>
                )}
              </section>
            )}

            {showRibbonNowPlaying && song && (
              <div className={styles.nowPlayingPill} data-ribbon-now-playing>
                <span>♪</span>
                <span className={styles.nowPlayingText}>{song.title}</span>
              </div>
            )}
          </div>

          <div className={styles.ribbonCluster}>
            {latestGift && !isGame && (
              <div className={styles.giftToast} data-ribbon-gift-toast>
                <span>♡</span>
                <span>
                  {latestGift.display_name || "观众"} · {latestGift.text}
                </span>
              </div>
            )}

            {hasColdTier && activeColdDirector && (
              <div
                id="cold-director-badge"
                data-cold-tier={activeColdDirector.tier}
                className={styles.coldBadge}
              >
                <span>第 {activeColdDirector.tier ?? 0} 档</span>
                <span>
                  {(activeColdDirector.tier_label &&
                    (COLD_TIER_TEXT_LABELS[activeColdDirector.tier_label] ||
                      activeColdDirector.tier_label)) ||
                    COLD_TIER_LABELS[activeColdDirector.tier ?? 0] ||
                    "待命中"}
                </span>
              </div>
            )}
          </div>
        </header>

        {/* ── 2. AvatarStageSlot ── */}
        {avatarVisible && (
          <div
            className={`${styles.avatarSlot} ${isGame ? styles.avatarSlotPip : styles.avatarSlotStage}`}
            data-stage-zone="avatar-stage"
          >
            {!isGame && (
              <div
                className={`${styles.avatarAura} ${isSpeaking ? styles.avatarAuraSpeaking : ""}`}
                aria-hidden="true"
              />
            )}
            <div
              className={`${styles.avatarBody} ${isGame ? styles.avatarBodyPip : ""} ${oc3dActive ? styles.avatarBodyStatic : ""}`}
              style={
                !oc3dActive && !reducedMotion && isSpeaking
                  ? {
                      transform: `translateY(${(-mouthSample * 3).toFixed(1)}px) scale(${(1 + mouthSample * 0.025).toFixed(3)}) rotate(${(mouthSample * 0.7).toFixed(2)}deg)`,
                    }
                  : undefined
              }
            >
              {renderAvatarContent()}
            </div>
          </div>
        )}

        {/* ── 3. Mutually Exclusive RightStageSlot (x: 1276..1880, y: 92..896) ── */}
        {rightSlotMode !== "empty" && (
          <aside
            className={`${styles.rightSlot} ${isGame ? styles.rightSlotGame : ""}`}
            data-stage-zone="right-slot"
            data-right-slot-mode={rightSlotMode}
            aria-label="右侧主互动区"
          >
            {rightSlotMode === "show" && (
              <ShowStageLayer
                shows={shows}
                poll={activePoll}
                rundown={activeRundown}
                character={view?.character}
                embedded
                theme={isGame ? "dark_glass" : "aqua_journal"}
              />
            )}
            {rightSlotMode === "karaoke" && renderKaraokePanel()}
            {rightSlotMode === "danmaku" && renderDanmakuFeed()}
          </aside>
        )}

        {/* ── 4. CaptionLowerThird (y: 904..992, hides cleanly when idle) ── */}
        {captionText && (
          <div
            className={`${styles.captionLowerThird} ${isGame ? styles.captionLowerThirdGame : ""}`}
            data-stage-zone="caption-lower-third"
          >
            <div className={`${styles.captionPill} ${isGame ? styles.captionPillDark : ""}`}>
              {song ? `♪ ${captionText}` : captionText}
            </div>
          </div>
        )}

        {!isGame && (
          <span className={styles.aiLabel}>
            虚构 AI 同人角色 · 非官方{view?.weather_attribution ? " · 天气：Open-Meteo" : ""}
          </span>
        )}
      </div>
    </div>
  );
}
