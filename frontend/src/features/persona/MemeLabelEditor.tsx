import { useEffect, useState } from "react";
import type { MemeAsset } from "@/shared/ui/MemePickerModal";
import styles from "./MemeGallery.module.css";

export const INTERACTION_FIELDS = [
  ["action_description", "动作过程", 200],
  ["emotion_progression", "情绪变化", 200],
  ["interaction_direction", "互动方向（谁向谁示意）", 200],
  ["relationship_context", "适用关系与分寸", 200],
] as const;

const fields = [
  ["title", "名称", 120],
  ["tags", "题材标签", 500],
  ["description", "画面描述", 400],
  ["caption_text", "图内文字", 240],
  ["usage_triggers", "使用场景（逗号或换行分隔）", 640],
  ...INTERACTION_FIELDS,
] as const;

type LabelField = typeof fields[number][0];
export type MemeLabelPatch = Partial<Omit<Record<LabelField, string>, "tags" | "usage_triggers">> & {
  tags?: string[];
  usage_triggers?: string[];
  release_manual_fields?: string[];
};

function textFields(asset: MemeAsset): Record<LabelField, string> {
  return Object.fromEntries(fields.map(([field]) => {
    const value = asset[field];
    return [field, Array.isArray(value) ? value.join("、") : value || ""];
  })) as Record<LabelField, string>;
}

function phrases(value: string) {
  return value.split(/[,，、\n]/u).map((word) => word.trim()).filter(Boolean);
}

export function MemeLabelEditor({ asset, busy, onSave, onRetag }: {
  asset: MemeAsset;
  busy: boolean;
  onSave: (patch: MemeLabelPatch) => Promise<void>;
  onRetag: () => Promise<void>;
}) {
  const [original, setOriginal] = useState(() => textFields(asset));
  const [draft, setDraft] = useState(() => textFields(asset));
  const [locked, setLocked] = useState<string[]>(asset.manual_fields || []);
  useEffect(() => {
    const next = textFields(asset);
    setOriginal(next);
    setDraft(next);
    setLocked(asset.manual_fields || []);
  }, [asset]);
  const hasChanges = fields.some(([key]) => original[key].trim() !== draft[key].trim()) ||
    (asset.manual_fields || []).some((key) => !locked.includes(key));

  return (
    <details className="meme-metadata">
      <summary>编辑标签与描述</summary>
      <form className={styles.metadataForm} onSubmit={(event) => {
        event.preventDefault();
        const patch: MemeLabelPatch = {};
        for (const [field] of fields) {
          if (draft[field].trim() === original[field].trim()) continue;
          if (field === "tags" || field === "usage_triggers") patch[field] = phrases(draft[field]);
          else patch[field] = draft[field].trim();
        }
        const released = (asset.manual_fields || []).filter((field) => !locked.includes(field));
        if (released.length) patch.release_manual_fields = released;
        if (Object.keys(patch).length) void onSave(patch);
      }}>
        {fields.map(([key, label, maxLength]) => (
          <label key={key}>
            {label}
            {locked.includes(key) && <span className="hint"> · 人工修订</span>}
            {key === "tags" || key === "title" ? (
              <input name={key} maxLength={maxLength} value={draft[key]} required={key === "title"}
                onChange={(event) => setDraft((prev) => ({ ...prev, [key]: event.target.value }))} />
            ) : (
              <textarea name={key} rows={2} maxLength={maxLength} value={draft[key]}
                onChange={(event) => setDraft((prev) => ({ ...prev, [key]: event.target.value }))} />
            )}
          </label>
        ))}
        {locked.length > 0 && <button type="button" disabled={busy} onClick={() => setLocked([])}>允许自动重标全部字段</button>}
        <div className="actions">
          <button type="submit" disabled={busy}>保存标签</button>
          <button type="button" disabled={busy || asset.missing || hasChanges} onClick={() => void onRetag()}>视觉重标</button>
        </div>
        <p className="hint">自动重标会观察多帧并保留已修订字段；解除人工保护后需先保存。</p>
      </form>
    </details>
  );
}
