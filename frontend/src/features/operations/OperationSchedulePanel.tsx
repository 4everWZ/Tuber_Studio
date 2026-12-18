import { useMemo, useState, type FormEvent } from "react";
import { StatusPill, type StatusPillTone } from "@/shared";
import { getDisplayTimezoneLabel, useDisplayTimezone } from "@/shared/lib/displayTimezone";
import { formatTimestamp } from "@/shared/lib/formatters";
import { scheduleEndLabel, scheduleResultLabel } from "@/shared/operations/schedule";
import type {
  OperationScheduleCloseout,
  OperationScheduleCreateInput,
  OperationScheduleItem,
  OperationScheduleUpdateInput,
} from "@/shared/operations/types";
import {
  CLOSEOUT_OFF,
  CloseoutFields,
  ScheduleCloseoutRuns,
  closeoutHasWork,
  closeoutModeSummary,
  closeoutRequest,
  closeoutTimeError,
  needsCloseoutFollowup,
} from "./ScheduleCloseout";
import { ScheduleEditor, ScheduleOverrides, scheduleOverrides } from "./ScheduleEditor";
import { WeekdayPicker } from "./WeekdayPicker";
import styles from "./operations.module.css";
import type { AutomationStatus } from "./types";

const SCHEDULE_STATUS_META: Record<string, { label: string; tone: StatusPillTone }> = {
  active: { label: "运行中", tone: "good" },
  scheduled: { label: "待执行", tone: "blue" },
  paused: { label: "已暂停", tone: "amber" },
  completed: { label: "已完成", tone: "neutral" },
  cancelled: { label: "已取消", tone: "neutral" },
};

export function formatRemainingMinutes(seconds: number | null | undefined): string {
  if (typeof seconds !== "number" || seconds <= 0) return "不足 1 分钟";
  const mins = Math.floor(seconds / 60);
  if (mins >= 60) {
    const hrs = Math.floor(mins / 60);
    const rem = mins % 60;
    return rem > 0 ? `约 ${hrs} 小时 ${rem} 分钟` : `约 ${hrs} 小时`;
  }
  return mins >= 1 ? `约 ${mins} 分钟` : `约 ${Math.ceil(seconds)} 秒`;
}

function ScheduleEndSelect({ label, value, disabled, onChange }: {
  label: string;
  value?: boolean;
  disabled: boolean;
  onChange: (stopOnEnd: boolean) => void;
}) {
  return (
    <select
      aria-label={label}
      value={value === false ? "continue" : "stop"}
      disabled={disabled}
      onChange={(event) => onChange(event.target.value === "stop")}
    >
      <option value="stop">{scheduleEndLabel(true)}</option>
      <option value="continue">{scheduleEndLabel(false)}</option>
    </select>
  );
}

export interface OperationSchedulePanelProps {
  status: AutomationStatus | null;
  controlPending?: boolean;
  onCreateSchedule: (input: OperationScheduleCreateInput) => Promise<unknown>;
  onUpdateSchedule: (scheduleId: string, patch: OperationScheduleUpdateInput) => Promise<unknown>;
  onDeleteSchedule: (scheduleId: string) => Promise<unknown>;
  onPrepareVideo: (scheduleId: string, runId: string) => Promise<unknown>;
}

export function OperationSchedulePanel({
  status,
  controlPending = false,
  onCreateSchedule,
  onUpdateSchedule,
  onDeleteSchedule,
  onPrepareVideo,
}: OperationSchedulePanelProps) {
  const [customMinutes, setCustomMinutes] = useState("60");
  const [mode, setMode] = useState<"once_window" | "daily_window">("once_window");
  const [specifiedDate, setOnceDate] = useState<string>();
  const [customTimezone, setCustomTimezone] = useState("");
  const [override, setOverride] = useState<Record<string, unknown>>({});
  const [editor, setEditor] = useState<string | null>(null);
  const [startTime, setStartTime] = useState("20:00");
  const [endTime, setEndTime] = useState("22:00");
  const [weekdays, setWeekdays] = useState<number[]>([]);
  const [label, setLabel] = useState("");
  const [scopeDiscovery, setScopeDiscovery] = useState(true);
  const [scopeInbox, setScopeInbox] = useState(true);
  const [stopOnEnd, setStopOnEnd] = useState<boolean>();
  const [closeout, setCloseout] = useState<OperationScheduleCloseout>(CLOSEOUT_OFF);
  const [closeoutEdit, setCloseoutEdit] = useState<{ id: string; value: OperationScheduleCloseout } | null>(null);
  const [showHistory, setShowHistory] = useState(false);

  const displayTimezone = useDisplayTimezone();
  const displayTzLabel = getDisplayTimezoneLabel(displayTimezone);
  const emergency = Boolean(status?.policy?.emergency);
  const timezone = customTimezone.trim() || status?.settings?.business_timezone || "";
  const onceDate = specifiedDate ?? formatTimestamp(Date.now(), { timeZone: timezone || undefined }).slice(0, 10);
  const invalidScope = !scopeDiscovery && !scopeInbox;
  const activeSchedule = status?.active_schedule ?? null;
  const schedules = status?.schedules;
  const invalidCloseout = Boolean(closeoutTimeError(closeout));
  const endSettings = {
    ...(Object.keys(override).length ? { session_override: override } : {}),
    ...(timezone ? { timezone } : {}),
    ...(stopOnEnd === undefined ? {} : { stop_on_end: stopOnEnd }),
    ...(closeoutHasWork(closeout) ? { closeout: closeoutRequest(closeout, timezone) } : {}),
  };

  const { pendingOrActive, finished } = useMemo(() => {
    const open: OperationScheduleItem[] = [];
    const done: OperationScheduleItem[] = [];
    for (const item of schedules ?? []) {
      if ((item.status === "completed" || item.status === "cancelled") && !item.closeout_runs?.some(needsCloseoutFollowup)) {
        done.push(item);
      } else {
        open.push(item);
      }
    }
    return { pendingOrActive: open, finished: done };
  }, [schedules]);

  async function handleQuickDuration(minutes: number) {
    if (controlPending || emergency || invalidCloseout || invalidScope || !Number.isFinite(minutes) || minutes < 1) return;
    await onCreateSchedule({
      kind: "duration",
      duration_minutes: Math.min(1440, Math.round(minutes)),
      label: `限时自主运营 ${Math.min(1440, Math.round(minutes))} 分钟`,
      scope_discovery: scopeDiscovery,
      scope_inbox: scopeInbox,
      ...endSettings,
    });
  }

  async function handleCustomDuration(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const parsed = Number(customMinutes);
    if (!Number.isFinite(parsed) || parsed < 1) return;
    await handleQuickDuration(parsed);
  }

  async function handleCreateWindow(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (controlPending || invalidCloseout || (!scopeDiscovery && !scopeInbox)) return;
    if (mode === "once_window") {
      if (!onceDate || !startTime || !endTime) return;
      const startIso = `${onceDate} ${startTime}`;
      let endDateStr = onceDate;
      if (endTime < startTime) {
        const dt = new Date(`${onceDate}T00:00:00Z`);
        dt.setUTCDate(dt.getUTCDate() + 1);
        endDateStr = dt.toISOString().slice(0, 10);
      }
      const saved = await onCreateSchedule({
        kind: "once_window",
        label: label.trim() || undefined,
        start_local: startIso,
        end_local: `${endDateStr} ${endTime}`,
        scope_discovery: scopeDiscovery,
        scope_inbox: scopeInbox,
        ...endSettings,
      });
      if (saved) setLabel("");
      return;
    }

    const saved = await onCreateSchedule({
      kind: "daily_window",
      label: label.trim() || undefined,
      start_time: startTime,
      end_time: endTime,
      weekdays,
      scope_discovery: scopeDiscovery,
      scope_inbox: scopeInbox,
      ...endSettings,
    });
    if (saved) setLabel("");
  }

  async function handleSaveCloseout(event: FormEvent<HTMLFormElement>, item: OperationScheduleItem) {
    event.preventDefault();
    if (controlPending || closeoutEdit?.id !== item.id || closeoutTimeError(closeoutEdit.value)) return;
    const saved = await onUpdateSchedule(item.id, { closeout: closeoutRequest(closeoutEdit.value, item.timezone) });
    if (saved) setCloseoutEdit((previous) => previous?.id === item.id ? null : previous);
  }

  const visibleItems = showHistory ? [...pendingOrActive, ...finished] : pendingOrActive;

  return (
    <section
      id="operation-schedules-panel"
      className={styles.schedulePanel}
      aria-label="定时与时间段运营控制"
    >
      <div className={styles.scheduleHeader}>
        <div>
          <h2 className="win-group-title" style={{ margin: 0 }}>
            定时与时间段运营
          </h2>
          <p className="hint" style={{ margin: "2px 0 0" }}>
            定时运营独立于共用日程。以下设置适用于新建的限时运营和时间段计划（界面显示：{displayTzLabel}）。
          </p>
        </div>
        {activeSchedule && (
          <StatusPill
            label={`定时运行中 · 剩余 ${formatRemainingMinutes(activeSchedule.remaining_seconds)}`}
            tone="good"
          />
        )}
      </div>

      {activeSchedule && (
        <div id="active-schedule-banner" className={styles.scheduleBanner} role="status">
          <div>
            <strong>{activeSchedule.label}</strong>
            <span className="hint" style={{ marginLeft: 8 }}>
              预计{" "}
              {activeSchedule.end_at != null
                ? formatTimestamp(activeSchedule.end_at, { timeZone: displayTimezone })
                : activeSchedule.end_local_display || "到期"}{" "}
              {scheduleResultLabel(activeSchedule)}
            </span>
          </div>
          <button
            id="cancel-active-schedule"
            type="button"
            disabled={controlPending}
            onClick={() => void onUpdateSchedule(activeSchedule.id, { action: "cancel" })}
          >
            {activeSchedule.kind === "daily_window" ? "取消整个每日计划" : "提前取消定时"}
          </button>
        </div>
      )}

      <div className={styles.scheduleScopeRow}>
        <label className={styles.scopeCheckbox}>
          新计划到期后
          <ScheduleEndSelect label="新计划到期后" value={stopOnEnd} disabled={controlPending} onChange={setStopOnEnd} />
        </label>
        <label className={styles.scopeCheckbox}>
          新计划时区
          <input placeholder={status?.settings?.business_timezone || "服务端默认"}
            value={customTimezone} onChange={(event) => setCustomTimezone(event.target.value)} />
        </label>
      </div>
      <div className={styles.scheduleScopeRow}>
        <label className={styles.scopeCheckbox}>
          <input
            id="schedule-scope-discovery"
            type="checkbox"
            checked={scopeDiscovery}
            onChange={(e) => setScopeDiscovery(e.target.checked)}
          />
          <span>包含主动探索（刷视频）</span>
        </label>
        <label className={styles.scopeCheckbox}>
          <input
            id="schedule-scope-inbox"
            type="checkbox"
            checked={scopeInbox}
            onChange={(e) => setScopeInbox(e.target.checked)}
          />
          <span>包含消息响应（通知与私信）</span>
        </label>
        {invalidScope && <span role="alert">请至少选择一项运营范围。</span>}
      </div>
      <p className="hint" style={{ margin: 0 }}>自动停止会同时关闭探索与收件。选择恢复基础设置时，若基础设置仅开启收件，则停止探索，继续收件。另有排班运行时按该班执行。</p>
      <ScheduleOverrides fields={status?.schedule_overrides} values={override} onChange={setOverride} />

      <details className={styles.scheduleCreatorDetails}>
        <summary>收尾设置（{closeoutHasWork(closeout) ? closeoutModeSummary(closeout) : "默认关闭"}）</summary>
        <div className={styles.scheduleCreatorForm}>
          <p className="hint" style={{ margin: 0 }}>用于下方新建的限时运营和时间段计划。</p>
          <CloseoutFields value={closeout} timezone={timezone} onChange={setCloseout} />
        </div>
      </details>

      <div className={styles.quickDurationRow}>
        <span className="hint">立即定时运行：</span>
        <button
          id="schedule-quick-30m"
          type="button"
          className="win-btn"
          disabled={!status || emergency || controlPending || invalidCloseout || invalidScope}
          onClick={() => void handleQuickDuration(30)}
        >
          刷 30 分钟
        </button>
        <button
          id="schedule-quick-1h"
          type="button"
          className="primary"
          disabled={!status || emergency || controlPending || invalidCloseout || invalidScope}
          onClick={() => void handleQuickDuration(60)}
        >
          刷 1 小时
        </button>
        <button
          id="schedule-quick-2h"
          type="button"
          className="win-btn"
          disabled={!status || emergency || controlPending || invalidCloseout || invalidScope}
          onClick={() => void handleQuickDuration(120)}
        >
          刷 2 小时
        </button>
        <form className={styles.customDurationForm} onSubmit={handleCustomDuration}>
          <label className={styles.inlineDurationLabel}>
            <span>自定义分钟</span>
            <input
              id="schedule-custom-minutes"
              type="number"
              min={1}
              max={1440}
              value={customMinutes}
              onChange={(e) => setCustomMinutes(e.target.value)}
            />
          </label>
          <button
            id="schedule-custom-submit"
            type="submit"
            className="win-btn"
            disabled={!status || emergency || controlPending || invalidCloseout || invalidScope}
          >
            定时启动
          </button>
        </form>
      </div>

      <details className={styles.scheduleCreatorDetails} open={pendingOrActive.length === 0}>
        <summary>预约时间段／每日定时排班</summary>
        <form id="schedule-window-form" className={styles.scheduleCreatorForm} onSubmit={handleCreateWindow}>
          <div className={styles.scheduleModeTabs} role="tablist" aria-label="排班类型">
            <button
              type="button"
              role="tab"
              aria-selected={mode === "once_window"}
              className={mode === "once_window" ? "primary" : "win-btn"}
              onClick={() => setMode("once_window")}
            >
              单次时间段
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={mode === "daily_window"}
              className={mode === "daily_window" ? "primary" : "win-btn"}
              onClick={() => setMode("daily_window")}
            >
              每日定时
            </button>
          </div>

          <div className={styles.scheduleFieldRow}>
            {mode === "once_window" && (
              <label>
                日期
                <input
                  id="schedule-once-date"
                  type="date"
                  required
                  value={onceDate}
                  onChange={(e) => setOnceDate(e.target.value)}
                />
              </label>
            )}
            <label>
              开始时间
              <input
                id="schedule-start-time"
                type="time"
                required
                value={startTime}
                onChange={(e) => setStartTime(e.target.value)}
              />
            </label>
            <label>
              结束时间
              <input
                id="schedule-end-time"
                type="time"
                required
                value={endTime}
                onChange={(e) => setEndTime(e.target.value)}
              />
            </label>
            <label>
              计划备注（可选）
              <input
                id="schedule-label-input"
                type="text"
                maxLength={120}
                placeholder={mode === "daily_window" ? "例如：晚间刷视频时段" : "例如：今晚专题刷视频"}
                value={label}
                onChange={(e) => setLabel(e.target.value)}
              />
            </label>
          </div>
          <p className="hint" style={{ margin: 0 }}>
            按排班时区（{timezone || "服务端默认"}）填写。跨夜时结束时间顺延至次日，列表中的日期按 {displayTzLabel} 显示。
          </p>

          {mode === "daily_window" && (
            <WeekdayPicker weekdays={weekdays} onChange={setWeekdays} />
          )}

          <div className={styles.scheduleScopeRow}>
            <button
              id="schedule-window-submit"
              type="submit"
              className="primary"
              disabled={!status || controlPending || invalidCloseout || (!scopeDiscovery && !scopeInbox)}
            >
              {mode === "daily_window" ? "添加每日计划" : "添加时间段"}
            </button>
          </div>
        </form>
      </details>

      {visibleItems.length > 0 ? (
        <ul id="operation-schedule-list" className={styles.scheduleList}>
          {visibleItems.map((item) => {
            const meta = SCHEDULE_STATUS_META[item.status] || {
              label: item.status,
              tone: "neutral" as StatusPillTone,
            };
            const editable = ["active", "scheduled", "paused"].includes(item.status);
            const overrideCount = Object.keys(scheduleOverrides(item)).length;
            const nextStartText =
              item.next_start_at != null
                ? formatTimestamp(item.next_start_at, { timeZone: displayTimezone })
                : item.next_start_local_display;
            const startText =
              item.start_at != null
                ? formatTimestamp(item.start_at, { timeZone: displayTimezone })
                : item.start_local_display || "—";
            const endText =
              item.end_at != null
                ? formatTimestamp(item.end_at, { timeZone: displayTimezone })
                : item.end_local_display || "—";
            const timeSummary =
              item.kind === "daily_window"
                ? `${item.weekday_labels.length ? item.weekday_labels.join("、") : "每天"} ${item.start_time}–${item.end_time}${
                    nextStartText ? ` · 下次 ${nextStartText}` : ""
                  }`
                : `${startText} ~ ${endText}`;
            const scopeText = [
              item.scope_discovery ? "探索刷视频" : "",
              item.scope_inbox ? "消息响应" : "",
            ]
              .filter(Boolean)
              .join(" + ");

            return (
              <li key={item.id} className={styles.scheduleItem} data-schedule-id={item.id}>
                <div className={styles.scheduleItemMain}>
                  <div className={styles.scheduleItemTitle}>
                    <StatusPill label={meta.label} tone={meta.tone} />
                    <strong>{item.label}</strong>
                    {scopeText && <span className="hint">{scopeText}</span>}
                  </div>
                  <p className="hint" style={{ margin: "4px 0 0" }}>
                    {timeSummary}
                    {item.status === "active" && item.remaining_seconds != null
                      ? ` · 剩余 ${formatRemainingMinutes(item.remaining_seconds)}`
                      : ""}
                    {item.kind === "daily_window" && " · 排班时区 " + item.timezone}
                    {overrideCount > 0 && " · 临时设置 " + overrideCount + " 项"}
                    {editable && item.end_behavior && " · 到期后" + scheduleResultLabel(item)}
                    {item.last_error ? ` · ${item.last_error}` : ""}
                  </p>
                  {(closeoutHasWork(item.closeout) || Boolean(item.closeout_runs?.length)) && (
                    <ScheduleCloseoutRuns schedule={item} disabled={controlPending} onPrepareVideo={onPrepareVideo} />
                  )}
                  {editor === item.id && editable && (
                    <ScheduleEditor item={item} fields={status?.schedule_overrides} pending={controlPending}
                      onSubmit={onUpdateSchedule} onCancel={() => setEditor(null)} />
                  )}
                  {closeoutEdit?.id === item.id && (
                    <form className={styles.scheduleCreatorForm} onSubmit={(event) => void handleSaveCloseout(event, item)}>
                      <CloseoutFields value={closeoutEdit.value} timezone={item.timezone}
                        onChange={(value) => setCloseoutEdit({ id: item.id, value })} />
                      <div className={styles.scheduleItemActions}>
                        <button type="submit" className="primary" disabled={controlPending || Boolean(closeoutTimeError(closeoutEdit.value))}>
                          保存收尾设置
                        </button>
                        <button type="button" className="win-btn" onClick={() => setCloseoutEdit(null)}>收起编辑</button>
                      </div>
                    </form>
                  )}
                </div>
                <div className={styles.scheduleItemActions}>
                  {editable && editor !== item.id && (
                    <button type="button" className="win-btn" disabled={controlPending} onClick={() => setEditor(item.id)}>
                      编辑排班
                    </button>
                  )}
                  {editable ? (
                    <label className={styles.scopeCheckbox}>
                      到期后
                      <ScheduleEndSelect
                        label={`${item.label}到期后`}
                        value={item.stop_on_end}
                        disabled={controlPending}
                        onChange={(stop_on_end) => void onUpdateSchedule(item.id, { stop_on_end })}
                      />
                    </label>
                  ) : (
                    <span className="hint">到期后{scheduleResultLabel(item)}</span>
                  )}
                  {(item.status === "scheduled" || item.status === "paused") && closeoutEdit?.id !== item.id && (
                    <button type="button" className="win-btn" disabled={controlPending}
                      onClick={() => setCloseoutEdit({ id: item.id, value: item.closeout || CLOSEOUT_OFF })}>
                      编辑收尾
                    </button>
                  )}
                  {item.kind === "daily_window" && editable && (
                    <button
                      type="button"
                      className="win-btn"
                      disabled={controlPending}
                      onClick={() =>
                        void onUpdateSchedule(item.id, { enabled: item.status === "paused" })
                      }
                    >
                      {item.status === "paused" ? "启用" : "暂停"}
                    </button>
                  )}
                  {editable && (
                    <button
                      type="button"
                      className="win-btn"
                      disabled={controlPending}
                      onClick={() => void onUpdateSchedule(item.id, { action: "cancel" })}
                    >
                      {item.kind === "daily_window" ? "取消每日计划" : "取消"}
                    </button>
                  )}
                  {item.status !== "active" && (
                    <button
                      type="button"
                      className="win-btn"
                      disabled={controlPending}
                      onClick={() => {
                        if (window.confirm("确定删除排班「" + item.label + "」吗？")) void onDeleteSchedule(item.id);
                      }}
                    >
                      删除
                    </button>
                  )}
                </div>
              </li>
            );
          })}
        </ul>
      ) : (
        <p id="operation-schedule-empty" className="hint" style={{ margin: "8px 0 0" }}>
          暂无进行中或待执行的定时运营计划。
        </p>
      )}

      {finished.length > 0 && (
        <div style={{ marginTop: 8 }}>
          <button
            type="button"
            className="win-link-btn"
            onClick={() => setShowHistory((prev) => !prev)}
          >
            {showHistory ? "收起历史定时记录" : `查看已结束定时记录（${finished.length}）`}
          </button>
        </div>
      )}
    </section>
  );
}
