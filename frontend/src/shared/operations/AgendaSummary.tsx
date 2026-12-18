import { formatTimestamp } from "@/shared/lib/formatters";
import { useAgenda, type AgendaStatus } from "./agenda";

export function agendaHeadline(status: AgendaStatus) {
  const activity = status.activities.find((item) => item.id === status.current);
  const current = activity?.name || status.current || (!status.policy.enabled || status.paused ? "" : status.sleeping ? "睡眠中" : "空闲");
  const state = !status.policy.enabled ? "日程未启用" : status.paused ? "日程已暂停" : "";
  const until = !current || status.until == null ? "" : "至 " + formatTimestamp(status.until, { timeZone: status.timezone });
  const operations = !status.operations_enabled ? "运营已停止"
    : status.discovery ? (status.inbox ? "探索与收件" : "仅探索")
    : status.inbox ? "停止探索，继续收件" : "探索与收件均已停止";
  return [state, current, until, operations].filter(Boolean).join(" · ");
}

export function AgendaSummary() {
  const { status, error } = useAgenda();
  if (!status && !error) return null;

  return (
    <p className="hint" data-agenda-summary="">
      <a href="#automation" onClick={(event) => {
        const panel = document.getElementById("shared-agenda");
        if (panel) {
          event.preventDefault();
          panel.scrollIntoView({ block: "start" });
          panel.focus({ preventScroll: true });
        }
      }}>共用日程</a>
      {" · "}{!status || error ? "日程读取失败" : agendaHeadline(status)}
    </p>
  );
}
