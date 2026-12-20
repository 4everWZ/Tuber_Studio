import type { UnifiedMemoryItem } from "./types";
import styles from "./Personalization.module.css";

const reasons: Record<string,string> = {
  capacity: "已退出常驻，可按原件回查", disabled: "已停用", unavailable: "来源不可用",
  expired: "已过期，不再引用", future: "尚未生效",
};
const revisions: Record<string,string> = {
  merge: "合并", edit: "设置调整", correction: "号主更正", capacity: "退出常驻",
  supersede: "替换旧说法", superseded: "已被更正", confirm: "新增依据", add: "自动整理",
};
const when = (t: number) => new Date(t * 1000).toLocaleString("zh-CN");
function localInput(t?: number) {
  if (t == null) return "";
  const date = new Date(t * 1000);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0,19);
}

export function MemoryBasis({item, busy, update}: {
  item: UnifiedMemoryItem;
  busy: boolean;
  update: (data: {pinned: boolean; valid_from: number | null; valid_until: number | null}) => void;
}) {
  return <details className={styles.memoryBasis}>
    <summary>为什么记得 · {item.basis}{item.pinned ? " · 已保护" : ""}
      {item.retirement ? " · " + (reasons[item.retirement] ?? item.retirement) : ""}</summary>
    <p>{item.scope === "owner" ? "号主私有" : "允许公开引用"} · 首次记录于 {when(item.created_at)}
      {item.last_confirmed != null && " · 最近依据 " + when(item.last_confirmed)}</p>
    {item.evidence?.map((e, i) => <div key={i}>{when(e.observed)} · {e.basis} · {e.source_key}</div>)}
    {item.revisions?.map(r => <div key={r.seq}>{when(r.recorded)} · {revisions[r.operation] ?? "修订"}</div>)}
    <form onSubmit={event => {
      event.preventDefault();
      const fields = new FormData(event.currentTarget);
      const read = (field: string) => fields.get(field) ? new Date(String(fields.get(field))).getTime() / 1000 : null;
      update({pinned:fields.has("pinned"),valid_from:read("start"),valid_until:read("end")});
    }}>
      <label>开始生效<input type="datetime-local" step="1" name="start" defaultValue={localInput(item.valid_from)} /></label>
      <label>停止引用<input type="datetime-local" step="1" name="end" defaultValue={localInput(item.valid_until)} /></label>
      <label><input type="checkbox" name="pinned" defaultChecked={Boolean(item.pinned)} />保护，不自动替换</label>
      <button type="submit" disabled={busy}>保存有效期与保护</button>
    </form>
  </details>;
}
