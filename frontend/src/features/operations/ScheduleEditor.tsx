import { useState, type FormEvent } from "react";
import { useUnsavedGuard } from "@/shared/hooks/useUnsavedGuard";
import { formatTimestamp } from "@/shared/lib/formatters";
import type {
  OperationScheduleItem,
  OperationScheduleUpdateInput,
  ScheduleOverrideField,
} from "@/shared/operations/types";
import { flattenOverrides } from "@/shared/ui/SessionOverrideBanner";
import { WeekdayPicker } from "./WeekdayPicker";
import styles from "./operations.module.css";

type Overrides = NonNullable<OperationScheduleUpdateInput["session_override"]>;

export function scheduleOverrides(item: OperationScheduleItem) {
  // Historical schedules stored scope switches here. They now have dedicated controls.
  const values = flattenOverrides(item.session_override);
  return Object.fromEntries(Object.entries(values).filter(([key]) => !key.startsWith("pipelines.")));
}

export function ScheduleOverrides({ fields = [], values, onChange }: {
  fields?: ScheduleOverrideField[];
  values: Overrides;
  onChange: (values: Overrides) => void;
}) {
  const [selected, setSelected] = useState("");
  const [draft, setDraft] = useState("");
  const field = fields.find(({ key }) => key === selected);
  const valid = field && draft && (field.kind === "bool" || (
    Number.isInteger(Number(draft)) &&
    (field.minimum == null || Number(draft) >= field.minimum) &&
    (field.maximum == null || Number(draft) <= field.maximum)
  ));

  function selectKey(value: string) {
    setSelected(value);
    setDraft(String(values[value] ?? ""));
  }

  if (!fields.length && !Object.keys(values).length) return null;
  return (
    <details className={styles.scheduleCreatorDetails}>
      <summary>本时段临时设置（{Object.keys(values).length} 项）</summary>
      <div className={styles.scheduleCreatorForm}>
        <div className={styles.scheduleFieldRow}>
          <label>
            选择临时设置
            <select value={selected} onChange={(event) => selectKey(event.target.value)}>
              <option value="">选择设置项</option>
              {fields.map((item) => <option key={item.key} value={item.key}>{item.label}</option>)}
            </select>
          </label>
          {field && (
            <>
              <label>
                {field.label}
                {field.kind === "number" ? (
                  <input type="number" min={field.minimum ?? undefined} max={field.maximum ?? undefined}
                    value={draft} onChange={(event) => setDraft(event.target.value)} />
                ) : (
                  <select value={draft} onChange={(event) => setDraft(event.target.value)}>
                    <option value="">请选择</option>
                    <option value="true">开启</option>
                    <option value="false">关闭</option>
                  </select>
                )}
              </label>
              <button type="button" className="win-btn" disabled={!valid}
                onClick={() => {
                  onChange({ ...values, [selected]: field.kind === "number" ? Number(draft) : draft === "true" });
                  selectKey("");
                }}>
                加入本时段
              </button>
            </>
          )}
        </div>
        {field && (
          <span className="hint">
            {field.description}
            {field.minimum != null && " 最小值 " + field.minimum}
            {field.maximum != null && " 最大值 " + field.maximum}
          </span>
        )}
        {Object.entries(values).map(([key, value]) => (
          <div key={key} className={styles.scheduleItemTitle}>
            <span>{fields.find((item) => item.key === key)?.label || key} · {typeof value === "boolean"
              ? value ? "开启" : "关闭" : String(value)}</span>
            <button type="button" className="win-link-btn"
              onClick={() => {
                const next = { ...values };
                delete next[key];
                onChange(next);
                if (selected === key) selectKey("");
              }}>移除</button>
          </div>
        ))}
      </div>
    </details>
  );
}

function wallTime(epoch: number | null | undefined, display: string | null | undefined, timeZone: string) {
  const date = epoch == null ? display || "" : formatTimestamp(epoch, { timeZone });
  return date.slice(0, 16).replace(" ", "T");
}

export function ScheduleEditor({ item, fields, pending, onSubmit, onCancel }: {
  item: OperationScheduleItem;
  fields?: ScheduleOverrideField[];
  pending: boolean;
  onSubmit: (id: string, changes: OperationScheduleUpdateInput) => Promise<unknown>;
  onCancel: () => void;
}) {
  const [original] = useState(item);
  const [patch, setPatch] = useState<OperationScheduleUpdateInput>({});
  const dirty = Object.keys(patch).length > 0;
  const stale = item.updated_at !== original.updated_at;
  const discovery = patch.scope_discovery ?? original.scope_discovery;
  const inbox = patch.scope_inbox ?? original.scope_inbox;
  const start = patch.start_local ?? wallTime(original.start_at, original.start_local_display, original.timezone);
  const end = patch.end_local ?? wallTime(original.end_at, original.end_local_display, original.timezone);
  useUnsavedGuard("operations-schedule-" + item.id, dirty);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending || !dirty || stale || (!discovery && !inbox)) return;
    const changes = { ...patch };
    if (item.kind === "once_window" && patch.timezone && patch.timezone !== original.timezone) {
      changes.start_local = start;
      changes.end_local = end;
    }
    if (changes.start_local) changes.start_local = changes.start_local.replace("T", " ");
    if (changes.end_local) changes.end_local = changes.end_local.replace("T", " ");
    if (await onSubmit(item.id, changes)) onCancel();
  }

  return (
    <form className={styles.scheduleCreatorForm} aria-label="编辑排班" onSubmit={save}>
      <div className={styles.scheduleFieldRow}>
        <label>
          计划备注
          <input maxLength={120} value={patch.label ?? original.label}
            onChange={(event) => setPatch({ ...patch, label: event.target.value })} />
        </label>
        <label>
          排班时区
          <input required value={patch.timezone ?? original.timezone}
            onChange={(event) => setPatch({ ...patch, timezone: event.target.value })} />
        </label>
        {original.kind === "duration" ? (
          <label>
            总时长（分钟）
            <input type="number" required min={1} max={1440}
              value={patch.duration_minutes === null ? "" : patch.duration_minutes ?? original.duration_minutes ?? ""}
              onChange={(event) => setPatch({ ...patch, duration_minutes: event.target.value ? event.target.valueAsNumber : null })} />
          </label>
        ) : original.kind === "once_window" ? (
          <>
            <label>
              开始日期与时间
              <input type="datetime-local" required value={start}
                onChange={(event) => setPatch({ ...patch, start_local: event.target.value })} />
            </label>
            <label>
              结束日期与时间
              <input type="datetime-local" required value={end}
                onChange={(event) => setPatch({ ...patch, end_local: event.target.value })} />
            </label>
          </>
        ) : (
          <>
            <label>
              开始时间
              <input type="time" required value={patch.start_time ?? original.start_time ?? ""}
                onChange={(event) => setPatch({ ...patch, start_time: event.target.value })} />
            </label>
            <label>
              结束时间
              <input type="time" required value={patch.end_time ?? original.end_time ?? ""}
                onChange={(event) => setPatch({ ...patch, end_time: event.target.value })} />
            </label>
          </>
        )}
      </div>
      {original.kind === "daily_window" && (
        <WeekdayPicker weekdays={patch.weekdays ?? original.weekdays} onChange={(weekdays) => setPatch({ ...patch, weekdays })} />
      )}
      <div className={styles.scheduleScopeRow}>
        <label className={styles.scopeCheckbox}>
          <input type="checkbox" checked={discovery} onChange={(event) => setPatch({ ...patch, scope_discovery: event.target.checked })} />
          主动探索
        </label>
        <label className={styles.scopeCheckbox}>
          <input type="checkbox" checked={inbox} onChange={(event) => setPatch({ ...patch, scope_inbox: event.target.checked })} />
          消息响应
        </label>
      </div>
      <ScheduleOverrides fields={fields} values={patch.session_override ?? scheduleOverrides(original)}
        onChange={(session_override) => setPatch({ ...patch, session_override })} />
      {stale && <span role="alert">这条排班已更新，请取消编辑后重新打开。</span>}
      <div className={styles.scheduleItemActions}>
        <button className="primary" type="submit" disabled={pending || !dirty || stale || (!discovery && !inbox)}>保存排班</button>
        <button className="win-btn" type="button" disabled={pending} onClick={onCancel}>取消编辑</button>
      </div>
    </form>
  );
}
