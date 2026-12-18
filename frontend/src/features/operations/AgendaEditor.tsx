import { useState } from "react";
import { useUnsavedGuard } from "@/shared/hooks/useUnsavedGuard";
import { formatTimestamp } from "@/shared/lib/formatters";
import type { AgendaStatus, AgendaUpdate, AgendaWindow } from "@/shared/operations/agenda";
import { WeekdayPicker } from "./WeekdayPicker";
import css from "./Agenda.module.css";
import styles from "./operations.module.css";

type Mode = AgendaStatus["activities"][number]["mode"];
export const modeLabel: Record<Mode, string> = {
  off: "不参与",
  fixed: "仅固定场次",
  auto: "固定场次与自主安排",
};

function newWindowId() {
  if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
  // The studio can also be opened over HTTP on a local network.
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (value) => value.toString(16).padStart(2, "0")).join("");
}

function limit(value: unknown) {
  return typeof value === "number" ? value : undefined;
}

function WindowFields({ value, status, modes, onChange, onRemove }: {
  modes: AgendaUpdate["policy"]["modes"];
  value: AgendaWindow;
  status: AgendaStatus;
  onChange: (patch: Partial<AgendaWindow>) => void;
  onRemove: () => void;
}) {
  const field = (key: keyof AgendaWindow) =>
    status.fields.find((item) => item.target === "system.agenda_window." + key);
  const oneTime = value.date != null;
  const activity = status.activities.find((item) => item.id === value.activity);
  const mode = modes?.[value.activity] ?? activity?.mode;

  return (
    <div className={css.group} data-window-id={value.id}>
      <div className={styles.scheduleHeader}>
        <label className={styles.scopeCheckbox}>
          <input type="checkbox" checked={value.enabled} onChange={(event) => onChange({ enabled: event.target.checked })} />
          {field("enabled")?.title}
        </label>
        <button type="button" className="win-link-btn" onClick={onRemove}>移除场次</button>
      </div>
      <div className={css.fields}>
        <label>
          {field("activity")?.title}
          <select value={value.activity} required onChange={(event) => onChange({ activity: event.target.value })}>
            {!activity && <option value={value.activity}>{value.activity}（不可用）</option>}
            {status.activities.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
          </select>
        </label>
        <label>
          {field("label")?.title}
          <input value={value.label} maxLength={limit(field("label")?.value_schema?.maxLength)}
            onChange={(event) => onChange({ label: event.target.value })} />
        </label>
        <label>
          场次类型
          <select value={oneTime ? "once" : "repeat"} onChange={(event) => onChange({
            date: event.target.value === "once"
              ? formatTimestamp(status.now, { timeZone: status.timezone }).slice(0, 10) : null,
            weekdays: [],
          })}>
            <option value="repeat">按周重复</option>
            <option value="once">单次</option>
          </select>
        </label>
        {oneTime && (
          <label>
            {field("date")?.title}
            <input type="date" required value={value.date ?? ""} onChange={(event) => onChange({ date: event.target.value })} />
          </label>
        )}
        {(["start_time", "end_time"] as const).map((key) => (
          <label key={key}>
            {field(key)?.title}
            <input type="time" required value={value[key]} onChange={(event) => onChange({ [key]: event.target.value })} />
          </label>
        ))}
      </div>
      {value.enabled && (mode === "off" || !activity?.available) && (
        <span className="hint">
          {mode === "off" ? "活动未参与排班。选择“仅固定场次”或“固定场次与自主安排”后可执行。"
            : "当前无法执行，将让出时间。" + (activity?.reason || "")}
        </span>
      )}
      {!oneTime && <WeekdayPicker weekdays={value.weekdays ?? []} onChange={(weekdays) => onChange({ weekdays })} />}
      {value.end_time < value.start_time && <span className="hint">本场将在次日结束。</span>}
    </div>
  );
}

export function AgendaEditor({ status, saving, onSave, onCancel, error }: {
  status: AgendaStatus;
  saving: boolean;
  onSave: (body: AgendaUpdate) => void;
  onCancel: () => void;
  error: string;
}) {
  const [draft, setDraft] = useState<AgendaUpdate>(() => ({ revision: status.revision, policy: status.policy }));
  const { policy } = draft;
  const { modes, windows = [] } = policy;
  const stale = draft.revision !== status.revision;
  const [dirty, setDirty] = useState(false);
  useUnsavedGuard("agenda-policy", dirty);

  function set(patch: Partial<AgendaUpdate["policy"]>) {
    setDirty(true);
    setDraft((prev) => ({ ...prev, policy: { ...prev.policy, ...patch } }));
  }

  function addWindow() {
    const choice = status.activities.find((item) => (modes?.[item.id] ?? item.mode) !== "off") ?? status.activities[0];
    if (!choice) return;
    set({ windows: [...windows, { ...status.window_defaults, id: newWindowId(), activity: choice.id }] });
  }

  return (
    <form className={css.editor} onSubmit={(event) => {
      event.preventDefault();
      if (!stale && !saving) onSave(draft);
    }}>
      <fieldset disabled={saving} className={css.group}>
        <div className={css.fields}>
          {status.fields.map(({ target, title, value_schema: schema }) => {
            if (!target.startsWith("system.agenda.")) return null;
            const key = target.slice("system.agenda.".length) as keyof typeof policy;
            const value = policy[key];
            const id = "agenda-" + key;
            if (typeof value === "boolean") {
              return (
                <label key={id} className={styles.scopeCheckbox}>
                  <input id={id} type="checkbox" checked={value} onChange={(event) => set({ [key]: event.target.checked })} />
                  {title}
                </label>
              );
            }
            if (typeof value !== "string" && typeof value !== "number") return null;
            const numeric = typeof value === "number";
            return (
              <label key={id}>
                {title}
                <input id={id} type={numeric ? "number" : "time"} required
                  min={limit(schema?.minimum)} max={limit(schema?.maximum)}
                  value={Number.isNaN(value) ? "" : value}
                  onChange={(event) => set({ [key]: numeric ? event.target.valueAsNumber : event.target.value })} />
              </label>
            );
          })}
        </div>
        <span className="hint">暂停只影响共用日程，手动任务与独立排班继续执行。所有时间按 {status.timezone} 填写。</span>
        <h3>活动安排</h3>
        <div className={css.fields}>
          {status.activities.map((item) => (
            <label key={item.id}>
              {item.name}
              <select id={"agenda-activity-" + item.id} value={modes?.[item.id] ?? item.mode}
                onChange={(event) => set({ modes: { ...modes, [item.id]: event.target.value as Mode } })}>
                {Object.entries(modeLabel).map(([value, text]) => <option key={value} value={value}>{text}</option>)}
              </select>
            </label>
          ))}
        </div>
        <span className="hint">关闭或不可用的活动让出时间，允许自主安排的活动可接手空档。</span>
        <h3>固定场次</h3>
        {windows.map((item) => (
          <WindowFields key={item.id} status={status} value={item} modes={modes}
            onChange={(patch) => set({ windows: windows.map((row) => row.id === item.id ? { ...row, ...patch } : row) })}
            onRemove={() => set({ windows: windows.filter((row) => row.id !== item.id) })} />
        ))}
        <div>
          <button type="button" className="win-btn" disabled={!status.activities.length} onClick={addWindow}>
            添加固定场次
          </button>
        </div>
        {stale && <span role="alert">日程已在别处修改。请取消编辑，核对最新日程后再修改。</span>}
        {error && <span role="alert">{error}</span>}
        <div className={styles.scheduleItemActions}>
          <button type="submit" className="primary" disabled={stale}>{saving ? "保存中…" : "保存日程"}</button>
          <button type="button" className="win-btn" onClick={onCancel}>取消编辑</button>
        </div>
      </fieldset>
    </form>
  );
}
