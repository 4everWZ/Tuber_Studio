import { studioPath } from "@/shared/api/client";
import type { SocialThread } from "./socialModel";
import styles from "./SocialPage.module.css";

export function SocialMemePicker({ media, selected, locked, busy, onSelect }: {
  media: SocialThread["media"];
  selected: string;
  locked: boolean;
  busy: boolean;
  onSelect: (value: string) => void;
}) {
  const options = media?.candidates ?? [];
  const image = options.find((item) => item.meme_id === selected);
  if (!options.length && !selected) return null;
  if (selected) return <div className={styles.line}>
    {image ? <>
      <img className={styles.thumb} alt={image.label} src={studioPath(image.url)} />
      <span>{image.label} · {image.mime === "image/gif" ? "GIF" : "静图"}</span>
    </> : <span className={styles.warning}>这张表情已不可用，请重新选择或退回草稿。</span>}
    {!locked && <button type="button" className="win-link-btn" disabled={busy} onClick={() => onSelect("")}>移除表情</button>}
  </div>;
  if (locked) return null;
  return <details className={styles.picker}>
    <summary>选择表情 <span className={styles.minor}>· {media?.standalone ? media.bundled ? "可单发或配文" : "仅单图" : "需配文"}</span></summary>
    <div className={styles.picks}>
      {options.map((item) => <button type="button" key={item.meme_id} className="win-btn" disabled={busy} onClick={() => onSelect(item.meme_id)}>
        <img loading="lazy" alt="" className={styles.thumb} src={studioPath(item.url)} />
        <span className={styles.truncate}>{item.label}</span>
        {item.mime === "image/gif" && <small>GIF</small>}
      </button>)}
    </div>
  </details>;
}
