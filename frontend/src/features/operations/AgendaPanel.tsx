import { useState } from "react";
import { StatusPill } from "@/shared";
import { errorMessage } from "@/shared/lib/errors";
import { formatTimestamp } from "@/shared/lib/formatters";
import { agendaHeadline } from "@/shared/operations/AgendaSummary";
import { changeAgenda, refreshAgenda, useAgenda, type AgendaStatus } from "@/shared/operations/agenda";
import { operationsStore } from "@/shared/operations/operationsStore";
import { AgendaEditor, modeLabel } from "./AgendaEditor";
import { weekdayLabel } from "./WeekdayPicker";
import css from "./Agenda.module.css";
import styles from "./operations.module.css";

const phaseLabels: Record<string, string> = {
  idle: "空闲", ready: "已就绪", running: "运行中", planning: "策划中", preparing: "准备中",
  rendering: "渲染中", manual_rendering: "手动渲染中", pausing: "正在暂停", winding_down: "收尾中",
  starting: "启动中", stopped: "已停止", live: "直播中", failed: "失败", paused: "已暂停",
};
const resourceLabels: Record<string, string> = { attention: "注意力", render: "渲染", stage: "舞台" };

function Activities({ status }: { status: AgendaStatus }) {
  return (
    <div className={css.list}>
      {status.activities.map((item) => (
        <div key={item.id} className={css.row}>
          <div>
            <strong>{item.name}</strong>
            <span className="hint">{modeLabel[item.mode]}</span>
          </div>
          <div>
            <span>
              {item.manual && "手动 · "}
              {item.active ? "执行中" : !item.available ? "不可用" : item.demand ? "有任务" : "无待办"}
              {item.phase && " · " + (phaseLabels[item.phase] || item.phase)}
            </span>
            <span className="hint">{item.reason || item.description}</span>
          </div>
          <div className="hint">
            <span>{item.resources?.length ? "资源 " + item.resources.map((key) => resourceLabels[key] || key).join("、") : "无需独占资源"}</span>
            <span>
              {item.pausable ? "可暂停" : "不可中断"}
              {item.minimum_seconds > 0 && " · 至少 " + item.minimum_seconds + " 秒"}
            </span>
            {item.checkpoint && <span>恢复点 {item.checkpoint}</span>}
          </div>
        </div>
      ))}
    </div>
  );
}

function WindowList({ status, onSkip, disabled }: {
  status: AgendaStatus;
  onSkip: (occurrence: string) => void;
  disabled: boolean;
}) {
  const timestamp = (value: number | null) => formatTimestamp(value, { timeZone: status.timezone });
  return (
    <div className={css.list}>
      {!status.windows.length && <span className="hint">暂无固定场次</span>}
      {status.windows.map((item) => {
        const name = status.activities.find((activity) => activity.id === item.activity)?.name || item.activity;
        const slot = item.source === "agenda" ? status.policy.windows?.find(({ id }) => item.id === id) : null;

        return (
          <div key={item.source + "-" + item.id} className={css.row}>
            <div>
              <strong>{item.label || name}</strong>
              <span className="hint">{item.label && name} {item.status}</span>
            </div>
            <div>
              {slot && <span>{slot.date || weekdayLabel(slot.weekdays ?? [])} {slot.start_time}–{slot.end_time}</span>}
              {(item.start_at != null || item.end_at != null) && (
                <span className="hint">{timestamp(item.start_at)} 至 {timestamp(item.end_at)}</span>
              )}
              {item.reason && <span className="hint">{item.reason}</span>}
            </div>
            <div>
              {item.source === "operations" && (
                <button className="win-link-btn" type="button"
                  onClick={() => document.getElementById("operation-schedules-panel")?.scrollIntoView()}>
                  管理运营排班
                </button>
              )}
              {item.source === "live" && <a href="#live-interaction">管理直播排班</a>}
              {item.occurrence && (
                <button type="button" className="win-btn" disabled={disabled}
                  onClick={() => onSkip(item.occurrence)}>跳过本次</button>
              )}
            </div>
          </div>
        );
      })}
    </div>
  );
}

export function AgendaPanel() {
  const { status, error, saving, refreshing } = useAgenda();
  const [editing, setEditing] = useState(false);
  const [failure, setFailure] = useState("");
  const [notice, setNotice] = useState("");

  function edit(value: boolean) {
    setEditing(value);
    setFailure("");
    setNotice("");
  }

  async function submit(body: Parameters<typeof changeAgenda>[0]) {
    setFailure("");
    setNotice("");
    try {
      if (!(await changeAgenda(body))) return;
      setEditing(false);
      setNotice("occurrence" in body ? "已跳过本次场次" : "日程已保存");
      void operationsStore.refreshStatus();
    } catch (reason) {
      setFailure(errorMessage(reason));
    }
  }

  return (
    <section id="shared-agenda" className={styles.schedulePanel} tabIndex={-1} aria-label="作息与创作排班">
      <div className={styles.scheduleHeader}>
        <h2 className="win-group-title">作息与创作排班</h2>
        <div className={styles.scheduleItemActions}>
          <button className="win-btn" type="button" disabled={refreshing || saving}
            onClick={() => { setNotice(""); void refreshAgenda(); }}>刷新日程</button>
          {status && !editing && (
            <button className="win-btn" type="button" disabled={saving} onClick={() => edit(true)}>编辑日程</button>
          )}
        </div>
      </div>
      {error && <span role="alert">读取日程失败{status && "，当前显示上次结果"} · {error}</span>}
      {!status && !error && <span role="status">正在读取日程…</span>}
      {notice && <span role="status">{notice}</span>}
      {status && (
        <>
          <div className={styles.scheduleHeader}>
            <StatusPill className={css.headline} label={agendaHeadline(status)} tone={status.current ? "good" : "neutral"} />
            <span className="hint">{status.reason}</span>
          </div>
          {editing ? (
            <AgendaEditor status={status} saving={saving} onCancel={() => edit(false)} onSave={submit} error={failure} />
          ) : (
            <>
              <span className="hint">
                {status.timezone} · {status.policy.sleep_start} 就寝，{status.policy.wake_time} 起床
                {" · "}每周最多晚睡 {status.policy.late_nights_per_week} 次，每次最多 {status.policy.late_minutes} 分钟
              </span>
              <strong>固定场次</strong>
              {failure && <span role="alert">{failure}</span>}
              <WindowList status={status} disabled={saving}
                onSkip={(occurrence) => void submit({ occurrence, revision: status.revision })} />
              <strong>活动与自主候选</strong>
              <Activities status={status} />
            </>
          )}
        </>
      )}
    </section>
  );
}
