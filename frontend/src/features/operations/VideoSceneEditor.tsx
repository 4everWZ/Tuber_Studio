import { useEffect, useRef, useState } from "react";
import { apiGet, studioPath } from "@/shared/api/client";
import { errorMessage } from "@/shared/lib/errors";
import type { components } from "@/shared/api/schema";
import type { VideoJobRecord, VideoSceneSpec } from "./videoStudioTypes";

type ReplayStatus = components["schemas"]["ReplayStatus"];
type Original = NonNullable<VideoSceneSpec["original"]>;

function OriginalPreview({ original, clips }: { original: Original; clips?: ReplayStatus["clips"] }) {
  const clip = clips?.find((row) => row.id === original.clip_id);
  const ref = useRef<HTMLVideoElement>(null);
  const [error, setError] = useState("");
  const start = original.start_ms / 1000;
  const end = original.end_ms / 1000;
  const valid = !!clip?.url && start >= 0 && end > start && original.end_ms <= clip.duration_ms;
  return (
    <div>
      {clip?.url ? (
        <>
          <video aria-label="原声镜头试听" ref={ref} controls preload="metadata" playsInline
            style={{ width: "100%", maxHeight: 260, marginTop: 8 }}
            src={studioPath(clip.url)}
            onLoadedMetadata={(e) => { if (valid) e.currentTarget.currentTime = start; }}
            onTimeUpdate={(e) => {
              if (valid && e.currentTarget.currentTime >= end) e.currentTarget.pause();
            }}
            onError={() => setError("原声文件加载失败，请核对录播切片。")}
          />
          <button type="button" disabled={!valid} onClick={() => {
            if (!ref.current) return;
            ref.current.currentTime = start;
            void ref.current.play().catch(() => setError("未能播放，请使用播放器重试。"));
          }}>试听裁切区间</button>
        </>
      ) : <p className="hint">原声文件暂不可用，请刷新录播确认。</p>}
      {error && <p role="alert">{error}</p>}
    </div>
  );
}

export function VideoSceneEditor({ job, busy, affected, onSave }: {
  job: VideoJobRecord;
  busy: boolean;
  affected: string[];
  onSave: (scenes: VideoSceneSpec[]) => Promise<void>;
}) {
  const originalScenes = job.plan?.scenes || [];
  const [scenes, setScenes] = useState(originalScenes);
  const [preview, setPreview] = useState<string | null>(null);
  const [replay, setReplay] = useState<ReplayStatus>();
  const [readError, setReadError] = useState("");
  const [retry, setRetry] = useState(0);
  const hasOriginal = scenes.some((scene) => !!scene.original);
  const dirty = JSON.stringify(scenes) !== JSON.stringify(originalScenes);
  useEffect(() => {
    if (!hasOriginal) return;
    const request = new AbortController();
    apiGet("/api/v1/live/replays", { signal: request.signal }).then((data) => {
      setReplay(data);
      setReadError("");
    }).catch((err) => {
      if (!request.signal.aborted) setReadError(errorMessage(err));
    });
    return () => request.abort();
  }, [hasOriginal, retry]);
  const invalid = scenes.some(({ original }) => {
    if (!original) return false;
    const clip = replay?.clips.find((row) => row.id === original.clip_id);
    return !Number.isSafeInteger(original.start_ms) || !Number.isSafeInteger(original.end_ms)
      || original.start_ms < 0
      || original.end_ms <= original.start_ms
      || (!!replay && original.end_ms - original.start_ms < replay.min_clip_ms)
      || (!!clip && original.end_ms > clip.duration_ms);
  });
  const unavailable = hasOriginal && !!replay && scenes.some(({ original }) =>
    original && !replay.clips.some((clip) => clip.id === original.clip_id && !!clip.url));
  const disabled = busy || ["rendering", "publishing", "published", "publish_uncertain"].includes(job.status)
    || !!job.receipt || !!job.publication_gate?.readback_only;

  function move(index: number, offset: -1 | 1) {
    const next = [...scenes];
    [next[index], next[index + offset]] = [next[index + offset], next[index]];
    setScenes(next);
  }

  function changeRange(id: string, field: "start_ms" | "end_ms", value: string) {
    setScenes((current) => current.map((scene) => scene.scene_id === id && scene.original
      ? { ...scene, original: { ...scene.original, [field]: value === "" ? NaN : Math.round(Number(value) * 1000) } }
      : scene));
  }

  if (!scenes.length) return null;
  return (
    <section className="panel" aria-label="镜头编排">
      <div className="panel-heading">
        <strong>镜头编排与原声裁切</strong>
        <span className="hint">{scenes.length} 镜</span>
      </div>
      {readError && <p role="alert">{readError} <button type="button" onClick={() => setRetry((n) => n + 1)}>重读原声来源</button></p>}
      {affected.length > 0 && (
        <p className="hint" role="status">
          受影响镜头：{affected.map((id) => scenes.find((sc) => sc.scene_id === id)?.heading ?? id).join("、")}。请重新生成工程与复核成片。
        </p>
      )}
      <ol style={{ display: "grid", listStyle: "none", gap: 8, padding: 0, margin: "8px 0" }}>
        {scenes.map((scene, index) => {
          const original = scene.original;
          const clip = replay?.clips.find((row) => row.id === original?.clip_id);
          return (
            <li className="panel" key={scene.scene_id}>
              <div className="panel-heading">
                <strong>{index + 1}. {scene.heading}</strong>
                <div className="actions">
                  <button type="button" aria-label={`上移 ${scene.heading}`} disabled={disabled || index === 0}
                    onClick={() => move(index, -1)}>上移</button>
                  <button type="button" aria-label={`下移 ${scene.heading}`} disabled={disabled || index === scenes.length - 1}
                    onClick={() => move(index, 1)}>下移</button>
                </div>
              </div>
              {original && (
                <>
                  <p className="hint">原声 · {clip?.title || original.clip_id}{clip && ` · 原段 ${(clip.duration_ms / 1000).toFixed(3)} 秒`}</p>
                  <div className="actions" style={{ flexWrap: "wrap" }}>
                    {(["start_ms", "end_ms"] as const).map((field) => (
                      <label key={field}>
                        <span className="hint">{field === "start_ms" ? "入点（秒）" : "出点（秒）"}</span>
                        <input type="number" min={0} max={clip ? clip.duration_ms / 1000 : undefined} step={0.001}
                          aria-label={`${scene.heading} ${field === "start_ms" ? "入点（秒）" : "出点（秒）"}`}
                          value={Number.isFinite(original[field]) ? original[field] / 1000 : ""}
                          disabled={disabled} onChange={(e) => changeRange(scene.scene_id, field, e.target.value)} />
                      </label>
                    ))}
                    <button type="button" onClick={() => setPreview(preview === scene.scene_id ? null : scene.scene_id)}>
                      {preview === scene.scene_id ? "收起试听" : "试听原声"}
                    </button>
                  </div>
                  {preview === scene.scene_id && <OriginalPreview key={scene.scene_id} original={original} clips={replay?.clips} />}
                </>
              )}
            </li>
          );
        })}
      </ol>
      {invalid && <p role="alert">请输入有效的原声入点和出点，不可超出原段。{replay && `每镜至少 ${replay.min_clip_ms / 1000} 秒。`}</p>}
      {unavailable && <p role="alert">部分原声来源暂不可用，请核对录播文件。</p>}
      <div className="actions">
        <button type="button" className="primary" disabled={disabled || !dirty || invalid || unavailable || (hasOriginal && !replay)}
          onClick={() => void onSave(scenes)}>保存镜头调整</button>
        <button type="button" disabled={disabled || !dirty} onClick={() => setScenes(originalScenes)}>取消调整</button>
      </div>
    </section>
  );
}
