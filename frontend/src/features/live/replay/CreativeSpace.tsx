import { useMemo, useState } from "react";
import { formatTimestamp } from "@/shared/lib/formatters";
import { StatusPill } from "@/shared/ui/StatusPill";
import { spaceBytes, stateLabel, type Asset, type Space } from "./model";
import type { ReplayActions } from "./useReplay";
import css from "./Replay.module.css";

const categoryNames: Record<string, string> = {
  recording: "整场录播", clip: "高光切片", highlight: "高光切片", temporary: "临时文件",
  project: "制片工程", gallery: "图库", artwork: "画稿", music: "音乐",
  meme_inbox: "表情收件箱", avatar: "角色媒体", speech: "语音", browsing: "浏览素材",
  assets: "预览资产", unclassified: "待核实", cover: "封面", video: "成片",
};

const category = (asset: Asset) => categoryNames[asset.category] || asset.category;
const pageSize = 20;

function SpaceUsage({ space }: { space: Space }) {
  return (
    <section className="panel" aria-label="空间用量">
      <div className="panel-heading">
        <h2>创作空间</h2>
        <span>已用 {spaceBytes(space.used_bytes)} / {spaceBytes(space.quota_bytes)}</span>
      </div>
      <div className={css.capacity} aria-hidden="true">
        <div style={{ width: (space.used_bytes / space.quota_bytes) * 100 + "%" }} />
        <div style={{ width: (space.reserved_bytes / space.quota_bytes) * 100 + "%" }} />
      </div>
      <div className={css.metrics}>
        <span>已预留 {spaceBytes(space.reserved_bytes)}</span>
        <span>可用 {spaceBytes(space.available_bytes)}</span>
        <span>受保护 {spaceBytes(space.protected_bytes)}</span>
        <span>可回收 {spaceBytes(space.reclaimable_bytes)}</span>
        <span>磁盘剩余 {spaceBytes(space.disk_free_bytes)}</span>
      </div>
      {space.over_quota_bytes > 0 && (
        <p role="alert">已超出上限 {spaceBytes(space.over_quota_bytes)}，请核对资产或调整创作空间上限。</p>
      )}
      {space.available_bytes === 0 && <p role="alert">没有可用空间，新的录播或切片可能无法写入。</p>}
      {(space.missing_count > 0 || space.unclassified_count > 0) && (
        <p className="hint">文件缺失 {space.missing_count} 项 · 归属待核实 {space.unclassified_count} 项</p>
      )}
    </section>
  );
}

function restriction(asset: Asset) {
  if (asset.can_delete && asset.can_protect) return "";
  if (asset.can_delete) return "此资产可手动清理，暂不支持单独设置保护。";
  if (asset.references.length) return "仍有引用，不能清理。";
  if (asset.can_protect && asset.protected) return "解除保护后才能选择清理。";
  if (asset.state === "writing") return "正在写入，完成后再管理。";
  if (asset.state === "managed") return "请在所属功能中管理此资产。";
  return "资产状态待核实，暂不能更改保护或清理。";
}

function AssetDetails({ asset }: { asset: Asset }) {
  return (
    <div>
      <strong>{asset.name}</strong>
      <div className="hint">
        {category(asset)} · {spaceBytes(asset.size_bytes)}
        {asset.expires_at != null && " · 到期 " + formatTimestamp(asset.expires_at)}
      </div>
      {restriction(asset) && <div className="hint" id={"reason-" + asset.id}>{restriction(asset)}</div>}
      {asset.source && <div className="hint">来源 · {asset.source}</div>}
      {asset.references.length > 0 && (
        <details>
          <summary>被 {asset.references.length} 项引用</summary>
          <ul>{asset.references.map((ref) => <li key={ref}>{ref}</li>)}</ul>
        </details>
      )}
    </div>
  );
}

export function CreativeSpace({ space, actions }: { space: Space; actions: ReplayActions }) {
  const [group, setGroup] = useState("");
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(0);
  const [selection, setSelection] = useState<{ revision: string; ids: string[] }>({ revision: "", ids: [] });
  const categories = useMemo(() => Array.from(new Set(space.assets.map(category))).sort(), [space.assets]);
  const visible = useMemo(() => space.assets.filter((asset) =>
    (!group || category(asset) === group) &&
    (!query || [asset.name, asset.source, ...asset.references].some((s) => s.toLowerCase().includes(query.toLowerCase()))),
  ), [space.assets, group, query]);
  const last = Math.max(0, Math.ceil(visible.length / pageSize) - 1);
  const current = Math.min(last, page);
  const stale = selection.ids.length > 0 && selection.revision !== space.revision;
  const selected = stale ? [] : selection.ids;
  const busy = !!actions.busy;

  function toggle(asset: Asset, enabled: boolean) {
    const ids = enabled ? [...selected, asset.id] : selected.filter((id) => id !== asset.id);
    setSelection({ revision: space.revision, ids });
  }

  async function clean() {
    const targets = space.assets.filter((asset) => selected.includes(asset.id) && asset.can_delete);
    if (!targets.length || targets.length !== selected.length || busy) return;
    const names = targets.map((asset) => asset.name + " · " + spaceBytes(asset.size_bytes));
    if (!window.confirm("永久清理以下 " + names.length + " 项资产？此操作无法撤销。\n" + names.join("\n"))) return;
    if (await actions.cleanup(selection.revision, selected)) {
      setSelection({ revision: "", ids: [] });
    }
  }

  return (
    <>
      <SpaceUsage space={space} />
      <section className="panel" aria-label="创作资产">
        <div className="panel-heading">
          <h2>创作资产 · {space.assets.length} 项</h2>
          <a className="win-link-btn" href="#cache-panel">管理分类缓存</a>
        </div>
        <p className="hint">
          自动维护仅回收无引用、未保护的临时文件和到期整场录播。重要资产需号主解除保护并明确选择清理范围。
        </p>
        <div className={css.toolbar}>
          <input type="search" placeholder="搜索名称、来源或引用" aria-label="搜索资产"
            value={query} onChange={(e) => { setQuery(e.target.value); setPage(0); }} />
          <select aria-label="资产类别" value={group} onChange={(e) => { setGroup(e.target.value); setPage(0); }}>
            <option value="">全部类别</option>
            {categories.map((name) => <option key={name}>{name}</option>)}
          </select>
          <button type="button" className="danger" disabled={!selected.length || busy} onClick={() => void clean()}>
            清理所选（{selected.length}）
          </button>
          {selected.length > 0 && (
            <button type="button" className="quiet" onClick={() => setSelection({ revision: "", ids: [] })}>清空选择</button>
          )}
        </div>
        {stale && <p role="alert">空间状态已更新，请重新选择要清理的资产。</p>}
        {!visible.length && <p className="hint">{space.assets.length ? "没有匹配的资产。" : "创作空间暂无资产。"}</p>}
        {visible.slice(current * pageSize, (current + 1) * pageSize).map((asset) => (
          <div key={asset.id} className={css.asset}>
            <input type="checkbox" aria-label={"选择 " + asset.name} checked={selected.includes(asset.id)}
              aria-describedby={restriction(asset) ? "reason-" + asset.id : undefined}
              disabled={busy || !asset.can_delete} onChange={(e) => toggle(asset, e.target.checked)} />
            <AssetDetails asset={asset} />
            <div className={css.flags}>
              {asset.state !== "ready" && <span>{stateLabel(asset.state)}</span>}
              {asset.protected && <StatusPill tone="blue" label="受保护" />}
              {asset.reclaimable && <StatusPill tone="amber" label="可回收" />}
              {asset.can_protect && (
                <button type="button" disabled={busy}
                  onClick={() => void actions.protect(space.revision, asset.id, !asset.protected)}>
                  {asset.protected ? "解除保护" : "保护"}
                </button>
              )}
            </div>
          </div>
        ))}
        {last > 0 && (
          <div className={css.toolbar}>
            <button type="button" disabled={!current} onClick={() => setPage(current - 1)}>上一页</button>
            <span>{current + 1} / {last + 1}</span>
            <button type="button" disabled={current >= last} onClick={() => setPage(current + 1)}>下一页</button>
          </div>
        )}
      </section>
    </>
  );
}
