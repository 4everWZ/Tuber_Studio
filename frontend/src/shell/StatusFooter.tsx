import { useEffect, useState } from "react";
import type { SystemSettings, SystemStatus } from "@/shared/hooks/useAppSession";
import { label } from "@/shared/lib/display";
import { getDisplayTimezoneLabel, useDisplayTimezone } from "@/shared/lib/displayTimezone";
import { webCharacterName } from "@/shared/lib/errors";
import { formatClockTime } from "@/shared/lib/formatters";
import styles from "@/shared/styles/workbench.module.css";
import { InferenceStatusBadge } from "./InferenceStatusBadge";

export function StatusFooter({
  status,
  settings,
}: {
  status: SystemStatus | null;
  settings: SystemSettings | null;
}) {
  const displayTimezone = useDisplayTimezone();
  const [nowMs, setNowMs] = useState(() => Date.now());

  useEffect(() => {
    const timer = setInterval(() => {
      setNowMs(Date.now());
    }, 1000);
    return () => clearInterval(timer);
  }, []);

  const clockText = formatClockTime(nowMs, { includeSeconds: true, timeZone: displayTimezone });
  const timezoneLabel = getDisplayTimezoneLabel(displayTimezone);
  const character = webCharacterName(status?.character);

  return (
    <footer className={`win-statusbar ${styles.statusbar}`} data-chat-hide="">
      <div className={`statusbar-panel panel-mode ${styles.statusbarPanel}`}>
        <span className="sb-label">直播</span>{" "}
        <span id="sb-status-mode" className={`sb-val ${styles.sbVal}`}>
          {status?.state ? label(status.state) : "待读取"}
        </span>
      </div>
      <div className={`statusbar-panel panel-character ${styles.statusbarPanel}`}>
        <span className="sb-label">角色</span>{" "}
        <span id="sb-status-char" className={`sb-val ${styles.sbVal}`}>
          {character || "—"}
        </span>
      </div>
      <div className={`statusbar-panel panel-engine ${styles.statusbarPanel} ${styles.statusbarEngine}`}>
        <span className="sb-label">Omni</span>{" "}
        <InferenceStatusBadge status={status} settings={settings} />
      </div>
      <div className={`statusbar-panel panel-time ${styles.statusbarPanel}`} title={`当前界面显示时区：${timezoneLabel}`}>
        <span id="sb-status-time" className={`sb-val ${styles.sbVal}`}>
          {clockText}
        </span>
      </div>
    </footer>
  );
}
