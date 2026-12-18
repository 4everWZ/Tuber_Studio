import { useEffect, useState } from "react";
import { studioPath } from "@/shared/api/client";
import type { components } from "@/shared/api/schema";
import { errorMessage } from "@/shared/lib/errors";
import { formatRelativeTime } from "@/shared/lib/formatters";
import { videoRequest, type VideoJobRecord } from "./videoStudioTypes";

type VideoEvolution = components["schemas"]["EvolutionView"];
type VideoExperiment = components["schemas"]["ExperimentView"];

const METRIC_LABELS: Record<string, string> = {
  view: "播放", like: "点赞", coin: "投币", favorite: "收藏",
  share: "分享", reply: "评论", danmaku: "弹幕",
};

function ExperimentReview({ experiment, busy, onVote }: {
  experiment: VideoExperiment;
  busy: boolean;
  onVote: (choice: "a" | "b" | "neither", note: string) => void;
}) {
  const [note, setNote] = useState("");
  return (
    <div className="panel">
      <div className="panel-heading">
        <strong>对照审阅</strong>
        <span className="hint">{formatRelativeTime(experiment.created_at)}</span>
      </div>
      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 220px), 1fr))", gap: 8 }}>
        {(["a", "b"] as const).map((choice) => (
          <div key={choice} style={{ minWidth: 0 }}>
            <strong>版本 {choice.toUpperCase()}</strong>
            {experiment[`${choice}_url`] ? (
              <video controls playsInline preload="metadata" aria-label={`盲评版本 ${choice.toUpperCase()}`}
                style={{ width: "100%", maxHeight: 220 }} src={studioPath(experiment[`${choice}_url`])} />
            ) : <p className="hint">成片待就绪</p>}
          </div>
        ))}
      </div>
      {experiment.choice === "pending" ? (
        experiment.can_vote ? (
          <>
            <label>盲评记录
              <textarea rows={2} aria-label="盲评记录" maxLength={1000} value={note} onChange={(e) => setNote(e.target.value)} />
            </label>
            <div className="actions" style={{ flexWrap: "wrap" }}>
              {(["a", "b", "neither"] as const).map((choice) => (
                <button key={choice} type="button" disabled={busy || !note.trim()} onClick={() => onVote(choice, note.trim())}>
                  {choice === "neither" ? "均不采用" : `采用版本 ${choice.toUpperCase()}`}
                </button>
              ))}
            </div>
          </>
        ) : <p className="hint">等待两组可审阅成片。 <a href={`#videos/${encodeURIComponent(experiment.variant_job_id)}`}>打开变体任务</a></p>
      ) : (
        <>
          <p>结论：{experiment.choice === "neither" ? "均不采用" : `采用版本 ${experiment.choice.toUpperCase()}`}</p>
          <p className="hint">因素 {experiment.factor} · 假设 {experiment.hypothesis}</p>
          {experiment.note && <p className="quoted-text">{experiment.note}</p>}
        </>
      )}
    </div>
  );
}

export function VideoEvolutionTab({ job, disabled, onVariant }: {
  job: VideoJobRecord;
  disabled: boolean;
  onVariant: (job: VideoJobRecord) => void;
}) {
  const [data, setData] = useState<VideoEvolution>();
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [factorId, setFactorId] = useState("");
  const [value, setValue] = useState("");
  const [hypothesis, setHypothesis] = useState("");
  const [revision, setRevision] = useState(0);
  const path = `/api/v1/operations/videos/${encodeURIComponent(job.id)}`;
  const factor = data?.factors.find((row) => row.id === factorId);
  useEffect(() => {
    const request = new AbortController();
    void videoRequest<VideoEvolution>(`${path}/evolution`, { signal: request.signal }).then((result) => {
      setData(result); setError("");
    }).catch((err) => { if (!request.signal.aborted) setError(errorMessage(err)); });
    return () => request.abort();
  }, [path, revision, job.updated_at]);
  async function run(label: string, action: () => Promise<void>) {
    setBusy(label); setError("");
    try { await action(); } catch (err) { setError(errorMessage(err)); } finally { setBusy(""); }
  }
  const blocked = !!busy || disabled;
  const validValue = !!factor && !!value.trim() && Number.isFinite(Number(value)) &&
    Number(value) >= factor.min && Number(value) <= factor.max && Number(value) !== factor.value;
  return (
    <section aria-label="发布反馈与单因素实验" style={{ display: "grid", gap: 12 }}>
      {error && <p role="alert">{error} <button type="button" onClick={() => setRevision((n) => n + 1)}>重读</button></p>}
      {!data ? (!error && <p role="status">正在读取反馈与实验…</p>) : (
        <>
          <div className="panel">
            <div className="panel-heading">
              <strong>发布后反馈</strong>
              <button type="button" disabled={blocked || !data.can_refresh} onClick={() => void run("feedback", async () => {
                setData(await videoRequest<VideoEvolution>(`${path}/feedback/refresh`, { method: "POST", body: {} }));
              })}>{busy === "feedback" ? "读取中…" : "刷新真实反馈"}</button>
            </div>
            {data.reason && <p className="hint">{data.reason}</p>}
            {!data.feedback.length && <p className="hint">尚无来自平台原回执的观测。可用后再读取。</p>}
            {data.feedback.length > 0 && <p className="hint">已获得以下平台实报累计指标，逐秒留存暂无观测。</p>}
            {data.feedback.map((row) => (
              <div key={row.id} className="panel">
                <p className="hint">{row.platform_id} · {formatRelativeTime(row.observed_at)}</p>
                <dl style={{ display: "flex", gap: 16, flexWrap: "wrap", margin: "6px 0" }}>
                  {Object.entries(row.metrics).map(([name, metric]) => (
                    <div key={name}><dt className="hint">{METRIC_LABELS[name] || name}</dt><dd style={{ margin: 0 }}>{metric}</dd></div>
                  ))}
                </dl>
                {row.comments.length > 0 && <ul>{row.comments.map((comment, i) => <li key={i}>{comment}</li>)}</ul>}
              </div>
            ))}
          </div>
          <div className="panel">
            <div className="panel-heading"><strong>单因素实验</strong></div>
            {data.factors.length > 0 && job.content_hash ? (
              <form style={{ display: "grid", gap: 8 }} onSubmit={(e) => {
                e.preventDefault();
                if (!factor || !validValue) return;
                void run("variant", async () => {
                  const result = await videoRequest<{ job: VideoJobRecord }>(`${path}/experiments`, {
                    method: "POST", body: { factor: factor.id, value: Number(value), hypothesis: hypothesis.trim(),
                      expected_content_hash: job.content_hash },
                  });
                  onVariant(result.job);
                });
              }}>
                <label>调整因素
                  <select aria-label="调整因素" value={factorId} disabled={blocked} onChange={(e) => {
                    const next = data.factors.find((row) => row.id === e.target.value);
                    setFactorId(e.target.value); setValue(next ? String(next.value) : "");
                  }}>
                    <option value="">选择一项</option>
                    {data.factors.map((row) => <option key={row.id} value={row.id}>{row.label}</option>)}
                  </select>
                </label>
                {factor && (
                  <label>变体值（{factor.unit}） · 原值 {factor.value}
                    <input type="number" aria-label="变体值" value={value} disabled={blocked}
                      min={factor.min} max={factor.max} step={factor.step} onChange={(e) => setValue(e.target.value)} />
                  </label>
                )}
                <label>实验假设
                  <textarea rows={2} aria-label="实验假设" value={hypothesis} disabled={blocked} maxLength={500}
                    onChange={(e) => setHypothesis(e.target.value)} />
                </label>
                <div className="actions">
                  <button type="submit" className="primary" disabled={blocked || !validValue || !hypothesis.trim()}>
                    {busy === "variant" ? "正在创建…" : "创建单因素变体"}
                  </button>
                </div>
              </form>
            ) : <p className="hint">当前成片暂无可试验因素。</p>}
          </div>
          {data.experiments.map((experiment) => (
            <ExperimentReview key={experiment.id} experiment={experiment} busy={blocked}
              onVote={(choice, note) => void run("vote", async () => {
                setData(await videoRequest<VideoEvolution>(`${path}/experiments/${encodeURIComponent(experiment.id)}/vote`, {
                  method: "POST", body: { choice, note },
                }));
              })} />
          ))}
          <div className="panel">
            <strong>下次制片沿用的记录</strong>
            {data.applied_notes.length > 0 ? <ul>{data.applied_notes.map((note, i) => <li key={i}>{note}</li>)}</ul>
              : <p className="hint">暂无经对照审阅确认的调整。</p>}
          </div>
        </>
      )}
    </section>
  );
}
