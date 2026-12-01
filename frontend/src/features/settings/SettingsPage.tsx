import { useEffect, useState, type FormEvent } from "react";
import {
  CUSTOM_TIMEZONE_OPTION,
  DISPLAY_TIMEZONE_PRESETS,
  getDisplayTimezoneLabel,
  isPresetDisplayTimezone,
  setDisplayTimezone,
  useDisplayTimezone,
} from "@/shared/lib/displayTimezone";
import { formatTimestamp } from "@/shared/lib/formatters";
import { ArtworkReferencesPanel, CharacterDisplayPanel } from "./ArtworkReferencesPanel";
import { HeartbeatPolicyPanel } from "./HeartbeatPolicyPanel";
import { IllustrationPolicyPanel } from "./IllustrationPolicyPanel";
import { ProvidersPanel } from "./ProvidersPanel";
import styles from "./SettingsPage.module.css";

function DisplayTimezonePanel() {
  const displayTimezone = useDisplayTimezone();
  const [customMode, setCustomMode] = useState(
    () => Boolean(displayTimezone) && !isPresetDisplayTimezone(displayTimezone)
  );
  const [customInput, setCustomInput] = useState(() =>
    displayTimezone && !isPresetDisplayTimezone(displayTimezone) ? displayTimezone : ""
  );
  const [feedback, setFeedback] = useState<{ text: string; error: boolean }>({
    text: "",
    error: false,
  });

  useEffect(() => {
    if (displayTimezone && !isPresetDisplayTimezone(displayTimezone)) {
      setCustomMode(true);
      setCustomInput(displayTimezone);
    }
  }, [displayTimezone]);

  const selectValue = customMode
    ? CUSTOM_TIMEZONE_OPTION
    : isPresetDisplayTimezone(displayTimezone)
      ? displayTimezone
      : CUSTOM_TIMEZONE_OPTION;

  function handleSelectChange(nextValue: string) {
    if (nextValue === CUSTOM_TIMEZONE_OPTION) {
      setCustomMode(true);
      setFeedback({ text: "", error: false });
      return;
    }
    setCustomMode(false);
    setCustomInput("");
    const saved = setDisplayTimezone(nextValue);
    setFeedback({
      text: `已切换显示时区：${getDisplayTimezoneLabel(saved)}`,
      error: false,
    });
  }

  function handleApplyCustom(event: FormEvent) {
    event.preventDefault();
    const candidate = customInput.trim();
    if (!candidate) {
      setFeedback({ text: "请输入 IANA 时区标识，例如 Asia/Tokyo 或 America/New_York。", error: true });
      return;
    }
    try {
      const saved = setDisplayTimezone(candidate);
      setCustomMode(true);
      setCustomInput(saved);
      setFeedback({ text: `已应用自定义显示时区：${saved}`, error: false });
    } catch {
      setFeedback({
        text: `无效的 IANA 时区「${candidate}」，请检查拼写（如 Asia/Shanghai、UTC、Europe/London）。`,
        error: true,
      });
    }
  }

  return (
    <fieldset className="win-group-box" id="display-timezone-panel">
      <legend>界面显示时区</legend>
      <div className={styles.timezoneControls}>
        <label>
          显示时区偏好
          <select
            id="display-timezone-select"
            value={selectValue}
            onChange={(event) => handleSelectChange(event.target.value)}
          >
            {DISPLAY_TIMEZONE_PRESETS.map((preset) => (
              <option key={preset.value || "default"} value={preset.value}>
                {preset.label}
              </option>
            ))}
            <option value={CUSTOM_TIMEZONE_OPTION}>自定义 IANA 时区</option>
          </select>
        </label>

        {selectValue === CUSTOM_TIMEZONE_OPTION && (
          <form className={styles.customTimezoneForm} onSubmit={handleApplyCustom}>
            <label>
              IANA 时区名称
              <input
                id="display-timezone-custom"
                type="text"
                placeholder="例如：Asia/Tokyo 或 America/New_York"
                value={customInput}
                onChange={(event) => {
                  setCustomInput(event.target.value);
                  if (feedback.error) setFeedback({ text: "", error: false });
                }}
              />
            </label>
            <button id="display-timezone-apply" type="submit" className="win-btn">
              应用时区
            </button>
          </form>
        )}
      </div>

      <p id="display-timezone-preview" className="hint">
        当前生效：{getDisplayTimezoneLabel(displayTimezone)} · 当前时间{" "}
        {formatTimestamp(Date.now(), { includeSeconds: true, timeZone: displayTimezone })}
      </p>
      <p id="display-timezone-note" className="hint">
        仅用于调整本工作台网页上的时间显示，不会修改 B站浏览器指纹或容器出口环境配置。
      </p>
      {feedback.text && (
        <p
          id="display-timezone-state"
          className={feedback.error ? "hint error-text" : "hint"}
          role="status"
        >
          {feedback.text}
        </p>
      )}
    </fieldset>
  );
}

export function SettingsPage() {
  return (
    <section data-section="settings" className="win-page-view">
      <div className="page-heading win-heading">
        <h1>工坊设置</h1>
        <div className="actions">
          <a href="#cache-panel" className="win-link-btn">
            媒体与资产缓存 →
          </a>
          <a href="#voices" className="win-link-btn">
            角色音色试听 →
          </a>
        </div>
      </div>

      <DisplayTimezonePanel />
      <CharacterDisplayPanel />
      <HeartbeatPolicyPanel />
      <IllustrationPolicyPanel />
      <ArtworkReferencesPanel />
      <ProvidersPanel />
    </section>
  );
}
