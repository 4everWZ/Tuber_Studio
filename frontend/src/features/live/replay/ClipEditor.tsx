import { useState, type FormEvent } from "react";
import { useUnsavedGuard } from "@/shared/hooks/useUnsavedGuard";
import { type Recording, type Clip, type Segment, type Candidate, type ClipDraft, type Limits,
  clipSelection, sourceTimes, stateLabel, timecode, toDraft, playable } from "./model";
import type { ReplayActions } from "./useReplay";
import css from "./Replay.module.css";

export function ClipEditor({ source, segments, limits, actions, position, seek, openClip }: {
  source: Recording | Clip;
  limits: Limits;
  segments: Segment[];
  actions: ReplayActions;
  position: number;
  seek: (ms: number) => void;
  openClip: (id: string) => void;
}) {
  const [draft, setDraft] = useState<ClipDraft>();
  const recording = "segments" in source ? source : null;
  const ready = (!recording || ["ended", "interrupted"].includes(recording.state)) && segments.some(playable);
  const busy = !!actions.busy;
  const candidates = (recording?.candidates ?? []).filter((c) => c.state !== "discarded");
  useUnsavedGuard("replay-draft", !!draft);
  const range = draft && clipSelection(draft, segments, limits);
  const replaced = draft?.candidateId && !candidates.some((c) => c.id === draft.candidateId && c.state !== "saved");

  function choose(candidate: Candidate) {
    actions.clearFeedback();
    setDraft(toDraft(candidate));
    seek(candidate.start_ms);
  }
  function changeTime(index: number, field: "start" | "end", value: string) {
    if (!draft) return;
    const ranges = draft.ranges.map((part, i) => i === index ? { ...part, [field]: value } : part);
    setDraft({ ...draft, ranges });
  }
  async function discard(candidate: Candidate) {
    if (!window.confirm("舍弃候选「" + candidate.title + "」？尚未保存的选段将失去候选保护。")) return;
    const result = await actions.discard(source.id, candidate.id);
    if (result && draft?.candidateId === candidate.id) setDraft(undefined);
  }
  async function extract(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!draft || !range || range.problem || !draft.title.trim() || replaced || busy || !ready) return;
    const result = await actions.extract({
      recording_id: source.id, candidate_id: draft.candidateId ?? "",
      title: draft.title.trim(), start_ms: range.start, end_ms: range.end,
      ...(range.ranges.length > 1 && { ranges: range.ranges }),
    });
    if (!result?.status) return;
    setDraft(undefined);
    const clip = result.status.clips.find((row) =>
      row.recording_id === source.id && row.title === draft.title.trim() &&
      !actions.status?.clips.some((before) => before.id === row.id),
    );
    if (clip) openClip(clip.id);
  }

  return (
    <section aria-label="高光切片" className={css.board}>
      <div className={css.heading}>
        <h3>{recording ? "高光候选 · " + candidates.length : "复剪高光"}</h3>
        <button type="button" disabled={!ready || busy} onClick={() => {
          actions.clearFeedback();
          setDraft({ title: "", ranges: [{ start: String(position / 1000), end: "" }] });
        }}>{recording ? "手动选段" : "重新选段"}</button>
      </div>
      {recording && !ready && <p className="hint">下播后，已就绪的录播分段可用于制作独立切片。</p>}
      {!recording && ready && <p className="hint">按当前切片的播放时间重新选段，保存为新的独立切片。</p>}
      {recording && ready && candidates.length === 0 && <p className="hint">本场暂无候选，可按播放位置手动选段。</p>}
      {candidates.map((candidate) => (
        <div key={candidate.id} className={css.candidate} data-editing={candidate.id === draft?.candidateId}>
          <div>
            <strong>{candidate.title}</strong>
            <div className="hint">{sourceTimes(candidate)}
              {" · "}{stateLabel(candidate.state)}{candidate.reason && " · " + candidate.reason}</div>
          </div>
          {candidate.state !== "saved" && candidate.state !== "extracting" && (
            <div className="actions">
              <button type="button" disabled={busy || !ready} onClick={() => choose(candidate)}>查看并调整</button>
              <button type="button" className="danger" disabled={busy} onClick={() => void discard(candidate)}>舍弃候选</button>
            </div>
          )}
        </div>
      ))}
      {draft && range && (
        <form onSubmit={extract} aria-label="选段编辑">
          <fieldset disabled={busy} className={css.form}>
            <label>切片标题
              <input required maxLength={limits.max_title_chars} value={draft.title}
                onChange={(e) => setDraft({ ...draft, title: e.target.value })} />
            </label>
            <button type="button" disabled={!!range.problem} onClick={() => setDraft({
              ...draft, ranges: [...draft.ranges, { start: String(Math.max(position, range.end) / 1000), end: "" }],
            })}>添加时段</button>
          </fieldset>
          {draft.ranges.map((part, index) => {
            const label = draft.ranges.length > 1 ? "时段 " + (index + 1) + " " : "";
            return (
              <fieldset key={index} disabled={busy} className={css.form}>
                <label>{label}入点（秒）
                  <input required type="number" min="0" step="0.001" value={part.start}
                    onChange={(e) => changeTime(index, "start", e.target.value)} />
                </label>
                <button type="button" aria-label={label + "设为入点"}
                  onClick={() => changeTime(index, "start", String(position / 1000))}>设为入点</button>
                <label>{label}出点（秒）
                  <input required type="number" min="0" step="0.001" value={part.end}
                    onChange={(e) => changeTime(index, "end", e.target.value)} />
                </label>
                <button type="button" aria-label={label + "设为出点"}
                  onClick={() => changeTime(index, "end", String(position / 1000))}>设为出点</button>
                <button type="button" aria-label={label + "定位到入点"} disabled={!!range.parts[index].problem}
                  onClick={() => seek(range.parts[index].start)}>定位到入点</button>
                {draft.ranges.length > 1 && (
                  <button type="button" aria-label={label + "移除时段"} onClick={() => setDraft({
                    ...draft, ranges: draft.ranges.filter((_, i) => i !== index),
                  })}>移除时段</button>
                )}
              </fieldset>
            );
          })}
          {replaced && <p role="alert">此候选已经变更，请取消后重新选择。</p>}
          {range.problem && <p className="hint">{range.problem}</p>}
          <div className={css.toolbar}>
            {!range.problem && <span>时长 {timecode(range.duration, true)}</span>}
            <button type="submit" className="primary"
              disabled={!ready || busy || !!replaced || !!range.problem || !draft.title.trim()}>
              独立保存切片
            </button>
            <button type="button" disabled={busy} onClick={() => { actions.clearFeedback(); setDraft(undefined); }}>取消选段</button>
          </div>
        </form>
      )}
    </section>
  );
}
