import { useState, type FormEvent } from "react";
import { StatusPill } from "@/shared/ui/StatusPill";
import { useUnsavedGuard } from "@/shared/hooks/useUnsavedGuard";
import { ReplayCapture } from "../ReplayCapture";
import { type Policy, type ReplayStatus, spaceBytes, stateLabel } from "./model";
import { useReplay, type ReplayActions } from "./useReplay";
import { ReplayLibrary } from "./ReplayLibrary";
import { CreativeSpace } from "./CreativeSpace";
import css from "./Replay.module.css";

function ReplaySettings({ status, actions, close }: {
  status: ReplayStatus;
  actions: ReplayActions;
  close: () => void;
}) {
  const [revision] = useState(status.revision);
  const [initial] = useState(status.policy);
  const [policy, setPolicy] = useState(initial);
  const stale = revision !== status.revision;
  useUnsavedGuard("replay-settings", policy !== initial);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!stale && await actions.update(revision, policy)) close();
  }

  return (
    <form onSubmit={save} aria-label="录播设置">
      <fieldset className={css.form} disabled={!!actions.busy}>
        {status.fields.map((field) => {
          const key = field.target.slice("system.replay.".length) as keyof Policy;
          const value = policy[key];
          const id = "replay-" + key;
          const { minimum, maximum } = field.value_schema ?? {};
          if (typeof value === "boolean") {
            return (
              <label key={id} className={css.check}>
                <input id={id} type="checkbox" checked={value}
                  onChange={(event) => setPolicy({ ...policy, [key]: event.target.checked })} />
                {field.title}
              </label>
            );
          }
          if (typeof value !== "number") return null;
          return (
            <label key={id}>
              {field.title}
              <input type="number" id={id} required step={1}
                min={typeof minimum === "number" ? minimum : undefined}
                max={typeof maximum === "number" ? maximum : undefined}
                value={Number.isFinite(value) ? value : ""}
                onChange={(event) => setPolicy({ ...policy, [key]: event.target.valueAsNumber })} />
            </label>
          );
        })}
        <div className="actions">
          <button className="primary" disabled={stale} type="submit">保存设置</button>
          <button type="button" onClick={() => { actions.clearFeedback(); close(); }}>取消编辑</button>
        </div>
      </fieldset>
      {stale && <p role="alert">录播设置已在别处修改，请取消编辑后核对最新值。</p>}
      <p className="hint">到期的整场录播在无引用、无保护时可回收。独立保存的高光切片另行保留。</p>
    </form>
  );
}

function Session({ status }: { status: ReplayStatus }) {
  const streaming = status.streaming === null ? "推流状态未知" : status.streaming ? "推流中" : "未推流";
  const capturing = status.recordings.some(
    (recording) => recording.state === "recording" && status.session_id === recording.session_id,
  );
  return (
    <div className={css.session}>
      <StatusPill label={capturing ? "录制中" : status.policy.enabled ? "已启用录播" : "录播未启用"}
        tone={capturing ? "good" : "neutral"} />
      <span>本地会话 · {stateLabel(status.live_state)}</span>
      <span>{streaming}</span>
      <span>演出页{status.player_connected ? "已连接" : "未连接"}</span>
      <span>整场保留 {status.policy.retention_days} 天</span>
    </div>
  );
}

export function ReplayStudio({ showSpace }: { showSpace: boolean }) {
  const actions = useReplay();
  const [editing, setEditing] = useState(false);
  const { status, busy, notice, readError, writeError, refresh } = actions;
  return (
    <section id="replay-studio" aria-label="录播与高光" className={css.studio}>
      <div className="panel">
        <div className="panel-heading">
          <div>
            <h1>录播与高光</h1>
            {status && <Session status={status} />}
          </div>
          <div className="actions">
            <a href="#videos" className="win-link-btn">返回视频创作</a>
            {!editing && status && (
              <button type="button" onClick={() => { actions.clearFeedback(); setEditing(true); }}>录播设置</button>
            )}
            <button type="button" onClick={() => void refresh()} disabled={!!busy}>刷新录播</button>
          </div>
        </div>
        {status && editing && <ReplaySettings actions={actions} status={status} close={() => setEditing(false)} />}
        {status && (
          <ReplayCapture
            enabled={!!status.policy.enabled}
            sessionId={status.session_id}
            liveState={status.live_state}
            onChange={refresh}
          />
        )}
        {status?.warning && <p role="alert">{status.warning}</p>}
        {readError && <p role="alert">读取失败{status && "，保留上次结果"} · {readError}</p>}
        {writeError && <p role="alert">{writeError}</p>}
        {(busy || notice) && <p role="status">{busy || notice}</p>}
        {!status && !readError && <span role="status">正在读取录播与创作空间…</span>}
        {status && (
          <nav className={css.tabs} aria-label="录播工作区">
            <a href="#videos/replay" aria-current={!showSpace ? "page" : undefined}>
              现场回看与切片
            </a>
            <a href="#videos/replay/space" aria-current={showSpace ? "page" : undefined}>创作空间</a>
            <span className="hint">可用 {spaceBytes(status.space.available_bytes)} / {spaceBytes(status.space.quota_bytes)}</span>
          </nav>
        )}
      </div>
      {status && (showSpace
        ? <CreativeSpace space={status.space} actions={actions} />
        : <ReplayLibrary status={status} actions={actions} />)}
    </section>
  );
}
