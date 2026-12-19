import { useEffect, useState } from "react";
import { apiGet, apiPost, type ApiComponents } from "@/shared/api/client";
import { errorMessage } from "@/shared/lib/errors";
import { lenses, type Lens, type Scene } from "./types";
import styles from "./HomePanel.module.css";

type Target = ApiComponents["schemas"]["HomeTarget"];

export function ExportFrame({scene,lens}: {scene: Scene; lens: Lens}) {
  const [targets, setTargets] = useState<Target[]>([]);
  const [selected, select] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, report] = useState("");
  const [error, warn] = useState("");
  const [query, reload] = useState(0);
  const purpose = scene.purpose;
  const dynamic = purpose === "dynamic";
  const target = targets.find(t => t.id === selected);
  useEffect(() => {
    if (purpose === "live") return;
    const controller = new AbortController();
    apiGet("/api/v1/persona/home/exports/{purpose}/targets", {pathParams:{purpose},signal:controller.signal})
      .then(options => { if (!controller.signal.aborted) setTargets(options); })
      .catch(e => { if (!controller.signal.aborted) warn(errorMessage(e)); });
    return () => controller.abort();
  }, [purpose,query]);

  async function renderFrame(attach: boolean) {
    if (busy || purpose === "live" || (attach && !target)) return;
    setBusy(true); report(""); warn("");
    try {
      const result = await apiPost("/api/v1/persona/home/exports", {
        body: { purpose, lens, version:scene.version, target:attach ? target : undefined },
      });
      if (result.png_base64) {
        const link = document.createElement("a");
        link.download = result.filename;
        link.href = "data:image/png;base64,"+result.png_base64;
        link.click();
        report("已导出公开画面。下载到本机的副本无法自动撤回。");
      } else {
        report(dynamic ? "已加入配图，动态仍需审核。" : "已加入视频素材区，可在分镜中选用 "+result.filename);
        select(""); reload(n => n+1);
      }
    } catch (e) {
      warn(errorMessage(e));
      reload(n => n+1);
    } finally { setBusy(false); }
  }

  return <div>
    <div className={styles.line}>
      <button disabled={busy} onClick={() => renderFrame(false)}>导出{lenses[lens]} PNG</button>
      <select aria-label="取景目标" disabled={busy} value={selected} onChange={e => select(e.target.value)}>
        <option value="">{dynamic?"选择待审纯文字动态":"选择待制作的视频脚本"}</option>
        {targets.map(t => <option key={t.id} value={t.id}>{t.title}</option>)}
      </select>
      <button disabled={busy || !target} onClick={() => renderFrame(true)}>{dynamic?"加入动态草稿":"加入视频素材"}</button>
      <button disabled={busy} onClick={() => {select(""); reload(n => n+1);}}>刷新目标</button>
    </div>
    {(busy || message) && <p role="status">{busy?"正在生成公开画面…":message}</p>}
    {error && <p role="alert">{error}</p>}
  </div>;
}
