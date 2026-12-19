import styles from "./operations.module.css";
import type { DynamicSourceItem, DynamicCommentCard } from "./types";

export function safeHttpsUrl(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!trimmed.startsWith("https://")) return null;
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === "https:" ? parsed.toString() : null;
  } catch {
    return null;
  }
}

export function extractBvid(url: string): string | null {
  const match = /\b(BV[0-9A-Za-z]+)\b/.exec(url);
  return match ? match[1] : null;
}

export function formatDateTime(value: number | string | null | undefined): string {
  if (value == null || value === "") return "—";
  const date = new Date(typeof value === "number" ? value * 1000 : value);
  return Number.isNaN(date.getTime())
    ? String(value)
    : date.toLocaleString("zh-CN", { hour12: false });
}

export function collectDeduplicatedCardLinks(card: DynamicCommentCard | null): {
  links: Array<{ bvid: string; url: string }>;
  linkedBvids: Set<string>;
} {
  const links: Array<{ bvid: string; url: string }> = [];
  const linkedBvids = new Set<string>();
  const seenUrls = new Set<string>();
  if (!card) return { links, linkedBvids };

  for (const link of card.links || []) {
    const safeUrl = safeHttpsUrl(link.url);
    if (!safeUrl) continue;
    const bvid = link.bvid || extractBvid(safeUrl) || "";
    if (bvid && linkedBvids.has(bvid)) continue;
    if (seenUrls.has(safeUrl)) continue;
    if (bvid) linkedBvids.add(bvid);
    seenUrls.add(safeUrl);
    links.push({ bvid, url: safeUrl });
  }
  return { links, linkedBvids };
}

export function SourceItemsList({
  sources,
  excludedBvids,
}: {
  sources: (DynamicSourceItem & { read_state?: string })[];
  excludedBvids?: Set<string>;
}) {
  if (!sources.length) {
    return <p className="hint">暂无参考来源记录。</p>;
  }
  const shown = new Set(excludedBvids);
  return (
    <ul className={styles.recordList}>
      {sources.map((src, idx) => {
        const calendar = src.type === "calendar_opportunity" ? src.calendar : undefined;
        const safeUrl = safeHttpsUrl(calendar?.source ?? src.source_url);
        const bvid = safeUrl ? extractBvid(safeUrl) : null;
        const hideUrl = Boolean(bvid && shown.has(bvid));
        if (bvid) shown.add(bvid);
        return (
          <li key={src.id || `${idx}`} className={styles.recordListItem}>
            <div className={styles.recordMeta}>
              {src.type ? <strong>{calendar ? "本地日历" : src.type}</strong> : <strong>来源 #{idx + 1}</strong>}
              {src.read_state && <span>{src.read_state === "complete" ? "已读完可用材料" :
                src.read_state === "partial" ? "已读部分片段" : "仅评论"}</span>}
              {safeUrl && !hideUrl && (
                <a href={safeUrl} target="_blank" rel="noopener noreferrer">
                  {bvid ? `查看来源 · ${bvid}` : calendar ? "核对日历" : "查看原来源"}
                </a>
              )}
            </div>
            {src.coordinates?.map((point, i) => {
              const href = safeHttpsUrl(point.href);
              return href && <a key={i} href={href} target="_blank" rel="noopener noreferrer">
                P{point.part} · {point.start}s{" "}
              </a>;
            })}
            {src.text && <p style={{ margin: "4px 0 0" }}>{src.text}</p>}
            {src.participants && src.participants.length > 0 && (
              <p className="hint" style={{ margin: "4px 0 0" }}>
                参与者：
                {src.participants
                  .map((p) => (p.name ? `${p.name}${p.uid != null ? ` (UID:${p.uid})` : ""}` : String(p.uid ?? "")))
                  .filter(Boolean)
                  .join("、")}
              </p>
            )}
          </li>
        );
      })}
    </ul>
  );
}
