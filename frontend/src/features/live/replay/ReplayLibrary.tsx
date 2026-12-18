import { useState } from "react";
import { formatTimestamp } from "@/shared/lib/formatters";
import { sourceTimes, stateLabel, timecode, type ReplayStatus, type Recording, type Clip } from "./model";
import { ReplayPlayer } from "./ReplayPlayer";
import type { ReplayActions } from "./useReplay";
import css from "./Replay.module.css";

const keyFor = (row: Recording | Clip) => ("segments" in row ? "recording-" : "clip-") + row.id;

export function ReplayLibrary({ status, actions }: { status: ReplayStatus; actions: ReplayActions }) {
  const { recordings, clips } = status;
  const defaultRow = recordings.find((row) => row.state !== "expired") ?? clips[0] ?? recordings[0];
  const [selected, setSelected] = useState(defaultRow ? keyFor(defaultRow) : "");
  const source = [...recordings, ...clips].find((row) => keyFor(row) === selected)
    ?? defaultRow;
  const recording = source && "segments" in source ? source : undefined;
  const clip = source && "recording_id" in source ? source : undefined;
  const parent = clip && [...recordings, ...clips].find((row) => row.id === clip.recording_id);
  function select(item: string) {
    actions.clearFeedback();
    setSelected(item);
  }
  return (
    <section className="panel" aria-label="现场回看与切片">
      <div className={css.heading}>
        <h2>现场回看</h2>
        <span className="hint">{recordings.length} 场录播 · {clips.length} 个独立切片</span>
      </div>
      {!source ? (
        <p className="hint">暂无录播。启用录播后，开播时在上方选择要录制的公开画面与原声。</p>
      ) : (
        <>
          <div className={css.library}>
            <label>
              <span>选择录播或切片</span>
              <select value={keyFor(source)} disabled={!!actions.busy} onChange={(e) => select(e.target.value)}>
                {recordings.length > 0 && (
                  <optgroup label="整场录播">
                    {recordings.map((row) => (
                      <option key={row.id} value={keyFor(row)}>
                        {formatTimestamp(row.started_at, { includeSeconds: true })} · {stateLabel(row.state)} · {timecode(row.duration_ms)}
                      </option>
                    ))}
                  </optgroup>
                )}
                {clips.length > 0 && (
                  <optgroup label="独立切片">
                    {clips.map((row) => (
                      <option key={row.id} value={keyFor(row)}>{row.title} · {timecode(row.duration_ms)}</option>
                    ))}
                  </optgroup>
                )}
              </select>
            </label>
            <div className="hint">
              {recording && (
                <>
                  <div>场次 {recording.session_id}</div>
                  {recording.expires_at != null && <div>整场到期 {formatTimestamp(recording.expires_at)}</div>}
                  {recording.reason && <div>{recording.reason}</div>}
                </>
              )}
              {clip && (
                <>
                  <div>{parent
                    ? ("segments" in parent ? "原场次 " + parent.session_id : "来源切片 · " + parent.title)
                    : "来源编号 " + clip.recording_id}</div>
                  <div>原片区间 {sourceTimes(clip)}</div>
                  {parent && (
                    <button className="win-link-btn" type="button" disabled={!!actions.busy}
                      onClick={() => select(keyFor(parent))}>查看来源</button>
                  )}
                  <div>
                    <button type="button" disabled={!!actions.busy || !clip.url}
                      onClick={async () => {
                        const result = await actions.createVideo(clip.id);
                        if (result?.jobId) window.location.hash = `#videos/${encodeURIComponent(result.jobId)}/edit`;
                      }}>转制原声视频工程</button>
                  </div>
                </>
              )}
            </div>
          </div>
          <ReplayPlayer key={keyFor(source)} source={source} limits={status} actions={actions}
            openClip={(id) => setSelected("clip-" + id)} />
        </>
      )}
    </section>
  );
}
