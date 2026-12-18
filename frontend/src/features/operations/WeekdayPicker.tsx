import styles from "./operations.module.css";

const WEEKDAYS: ReadonlyArray<readonly [number, string]> = [
  [0, "一"],
  [1, "二"],
  [2, "三"],
  [3, "四"],
  [4, "五"],
  [5, "六"],
  [6, "日"],
];

export function weekdayLabel(days: number[]) {
  return days.length ? days.map((day) => "周" + WEEKDAYS[day][1]).join("、") : "每天";
}

export function WeekdayPicker({ weekdays, onChange }: { weekdays: number[]; onChange: (value: number[]) => void }) {
  return (
    <div className={styles.weekdayRow} role="group" aria-label="重复星期">
      <span className="hint">不选则每天执行，跨夜按开始日计算</span>
      {WEEKDAYS.map(([day, title]) => {
        const selected = weekdays.includes(day);
        return (
          <button
            key={day}
            type="button"
            aria-pressed={selected}
            className={selected ? "primary" : "win-btn"}
            onClick={() => onChange(selected ? weekdays.filter((value) => value !== day) : [...weekdays, day].sort())}
          >
            周{title}
          </button>
        );
      })}
    </div>
  );
}
