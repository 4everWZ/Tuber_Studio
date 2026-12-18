import { useMemo, useRef, useState } from "react";
import { studioPath } from "@/shared/api/client";
import { type EventItem, type Recording, type Clip, type Segment, type Limits,
  playable, stateLabel, timecode, segmentsFor } from "./model";
import { ClipEditor } from "./ClipEditor";
import type { ReplayActions } from "./useReplay";
import css from "./Replay.module.css";

const kinds: Record<EventItem["kind"], string> = {
  barrage: "弹幕", speech: "已播台词", emotion: "情绪", gap: "缺段",
};

function eventAt(events: EventItem[], ms: number) {
  let lo = 0, hi = events.length;
  while (lo < hi) {
    const mid = Math.floor((lo + hi) / 2);
    if (events[mid].at_ms <= ms) lo = mid + 1;
    else hi = mid;
  }
  return lo - 1;
}

function Timeline({ events, position, seek }: {
  events: EventItem[];
  position: number;
  seek: (ms: number) => void;
}) {
  const lines = useMemo(() => [...events].sort((a, b) => a.at_ms - b.at_ms), [events]);
  const emotions = useMemo(() => lines.filter((event) => event.emotion || event.kind === "emotion"), [lines]);
  const [offset, setOffset] = useState<number | null>(null);
  const now = eventAt(lines, position);
  const reaction = emotions[eventAt(emotions, position)];
  const rows = 8;
  const start = Math.max(0, Math.min(lines.length - rows, offset ?? (now - rows + 3)));
  return (
    <section className={css.timeline} aria-label="现场时间轴">
      <div className={css.heading}>
        <h3>现场时间轴</h3>
        <span className={css.clock}>{timecode(position, true)}</span>
      </div>
      {reaction && <p className={css.reaction}>情绪 · {reaction.emotion || reaction.text}</p>}
      {!lines.length && <p className="hint">没有公开现场事件记录。</p>}
      <div className={css.events}>
        {lines.slice(start, start + rows).map((event, i) => (
          <button type="button" key={start + i} aria-current={now === start + i ? "time" : undefined}
            onClick={() => { setOffset(null); seek(event.at_ms); }}>
            <span className={css.clock}>{timecode(event.at_ms, true)}
              {event.source_at_ms != null && <small> · 原场 {timecode(event.source_at_ms, true)}</small>}
            </span>
            <span className={css.kind}>{kinds[event.kind]}</span>
            <span>{event.speaker && event.speaker + " · "}{event.text || event.emotion}
              {event.emotion && event.text && event.text !== event.emotion && " · " + event.emotion}
            </span>
          </button>
        ))}
      </div>
      {lines.length > rows && (
        <div className={css.toolbar}>
          <button type="button" disabled={start === 0} onClick={() => setOffset(start - rows)}>上一组</button>
          <button type="button" disabled={offset == null} onClick={() => setOffset(null)}>跟随播放</button>
          <button type="button" disabled={start + rows >= lines.length} onClick={() => setOffset(start + rows)}>下一组</button>
        </div>
      )}
    </section>
  );
}

function SourceParts({ segments, playingId, select }: {
  segments: Segment[];
  playingId?: string;
  select: (part: Segment) => void;
}) {
  const unavailable = segments.filter((s) => !playable(s));
  return (
    <details className={css.parts}>
      <summary>录播分段 · {segments.length} 段{unavailable.length > 0 && " · " + unavailable.length + " 段暂不可用"}</summary>
      <div className={css.partList}>
        {segments.map((part) => (
          <button key={part.id} type="button" disabled={!playable(part)}
            aria-current={playingId === part.id ? "true" : undefined} onClick={() => select(part)}>
            {timecode(part.start_ms)} – {timecode(part.end_ms)} · {stateLabel(part.state)}
            {part.reason && " · " + part.reason}
          </button>
        ))}
      </div>
    </details>
  );
}

export function ReplayPlayer({ source, limits, actions, openClip }: {
  source: Recording | Clip;
  limits: Limits;
  actions: ReplayActions;
  openClip: (id: string) => void;
}) {
  const segments = useMemo(() => segmentsFor(source), [source]);
  const initial = segments.find(playable);
  const [selected, setSelected] = useState<string>();
  const [position, setPosition] = useState(initial?.start_ms ?? 0);
  const [problem, setProblem] = useState("");
  const [retry, setRetry] = useState(0);
  const video = useRef<HTMLVideoElement | null>(null);
  const pending = useRef<{ id: string; ms: number; resume: boolean } | null>(null);
  const part = selected ? segments.find((s) => s.id === selected) : initial;
  const available = !!part && playable(part);

  function seek(ms: number, resume = false, target?: Segment) {
    const next = target ?? segments.find((s) => s.start_ms <= ms && ms < s.end_ms && playable(s));
    if (!next) {
      video.current?.pause();
      setProblem("该时间点没有可播放的原片。请检查录播分段。");
      return;
    }
    setProblem("");
    setPosition(ms);
    if (part?.id === next.id && video.current && video.current.readyState > 0) {
      video.current.currentTime = (ms - next.start_ms) / 1000;
    } else {
      pending.current = { id: next.id, ms, resume: resume || (!!video.current && !video.current.paused) };
      setSelected(next.id);
    }
  }

  function advance(current: Segment) {
    const next = segments[segments.indexOf(current) + 1];
    if (!next) return;
    if (playable(next) && next.start_ms - current.end_ms <= limits.max_drift_ms && next.end_ms > current.end_ms) {
      seek(Math.max(next.start_ms, current.end_ms), true, next);
    } else {
      setProblem("后续录播缺段或尚未就绪，已停止连续播放。");
    }
  }

  return (
    <>
      <div className={css.review}>
        <section className={css.screen} aria-label="原声回看">
          {available ? (
            <video aria-label="原声播放器" ref={video} controls playsInline preload="metadata"
              key={part.id + "-" + retry} src={studioPath(part.url)}
              onLoadedMetadata={(event) => {
                const jump = pending.current;
                const el = event.currentTarget;
                if (jump && jump.id === part.id) {
                  pending.current = null;
                  el.currentTime = (jump.ms - part.start_ms) / 1000;
                  if (jump.resume) void el.play().catch(() => setProblem("请点击播放以继续下一段。"));
                } else {
                  setPosition(part.start_ms);
                }
              }}
              onTimeUpdate={(event) => {
                if (!pending.current) {
                  setPosition(Math.min(part.end_ms, part.start_ms + Math.round(event.currentTarget.currentTime * 1000)));
                }
              }}
              onEnded={() => advance(part)}
              onError={() => setProblem("原片未能加载，请刷新录播或重试播放。")} />
          ) : (
            <div className={css.empty}>暂无可播放的原声画面。</div>
          )}
          {problem && (
            <div role="alert" className={css.toolbar}>
              <span>{problem}</span>
              {available && <button type="button" onClick={() => {
                pending.current = { id: part.id, ms: position, resume: false };
                setProblem("");
                setRetry((n) => n + 1);
              }}>重新加载</button>}
            </div>
          )}
          <div className={css.scrub}>
            <span className={css.clock}>{timecode(position, true)}</span>
            <input type="range" disabled={!initial} min="0" max={Math.max(0, source.duration_ms - 1)}
              step="1" aria-label="回看时间" aria-valuetext={timecode(position, true)} value={position}
              onChange={(e) => seek(Number(e.target.value))} />
            <span className={css.clock}>{timecode(source.duration_ms)}</span>
          </div>
          {"segments" in source && segments.length > 0 && (
            <SourceParts segments={segments} playingId={part?.id} select={(s) => seek(s.start_ms, false, s)} />
          )}
        </section>
        <Timeline events={source.events} seek={seek} position={position} />
      </div>
      <ClipEditor source={source} segments={segments} limits={limits} actions={actions}
        position={position} seek={seek} openClip={openClip} />
    </>
  );
}
