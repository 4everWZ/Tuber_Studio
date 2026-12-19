import { useState } from "react";
import { apiPost } from "@/shared/api/client";
import { errorMessage } from "@/shared/lib/errors";
import type { DynamicSourceItem } from "./types";
import { SourceItemsList, formatDateTime } from "./DynamicSources";

const stateNames = {
  candidate: "新素材", following: "持续跟进", saved: "已收藏",
  shelved: "已搁置", dropped: "已放下", faded: "近期没有进展",
};
export interface Interest {
  id: string;
  topic: string;
  state: keyof typeof stateNames;
  version: number;
  source: DynamicSourceItem;
  updated_at?: number;
}

export function DynamicInterests({ items, refresh }: { items: Interest[]; refresh: () => void }) {
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  async function change(item: Interest, action: "save" | "resume" | "shelve" | "drop") {
    setBusy(item.id);
    setError("");
    try {
      const body = { action, expected_version: item.version, operation_id: crypto.randomUUID() };
      await apiPost<"/api/v1/persona/interests/{identity}/actions", Interest[], typeof body>(
        "/api/v1/persona/interests/{identity}/actions", { pathParams: { identity: item.id }, body },
      );
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      refresh();
      setBusy("");
    }
  }
  return (
    <section className="panel" data-dynamic-interests="" style={{ marginBottom: 16 }}>
      <h2>兴趣与灵感</h2>
      <p className="hint">工坊内收藏，随角色保留。无需发布，平台收藏和投稿不受影响。</p>
      {error && <p role="alert">{error}</p>}
      {items.length === 0 && <p className="hint">暂无可用的公开素材。</p>}
      {items.map(item => (
        <details key={item.id} style={{ marginTop: 8 }}>
          <summary>{stateNames[item.state]} · {item.topic}</summary>
          <SourceItemsList sources={[item.source]} />
          <div className="actions">
            {item.updated_at && <span className="hint">{formatDateTime(item.updated_at)}</span>}
            {item.state !== "saved" && (
              <button className="win-btn" type="button" disabled={!!busy}
                onClick={() => void change(item, "save")}>收藏</button>
            )}
            {item.state !== "candidate" && (
              item.state === "following" || item.state === "saved"
                ? <button className="win-btn" type="button" disabled={!!busy}
                    onClick={() => void change(item, "shelve")}>搁置</button>
                : <button className="win-btn" type="button" disabled={!!busy}
                    onClick={() => void change(item, "resume")}>重拾</button>
            )}
            {item.state !== "candidate" && item.state !== "dropped" && (
              <button className="win-btn" type="button" disabled={!!busy}
                onClick={() => void change(item, "drop")}>放下</button>
            )}
          </div>
        </details>
      ))}
    </section>
  );
}
