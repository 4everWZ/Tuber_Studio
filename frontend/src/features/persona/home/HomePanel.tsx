import { Suspense, useCallback, useEffect, useRef, useState } from "react";
import { ApiError, apiGet, apiPost, studioPath } from "@/shared/api/client";
import { errorMessage } from "@/shared/lib/errors";
import { createRequestId } from "@/shared/lib/requestId";
import { parseHashRoute } from "@/shell/navigation";
import { SceneSource } from "./SceneSource";
import { prepareRoom, RoomCanvas } from "./loadRoom";
import { ExportFrame } from "./ExportFrame";
import { initialCamera, lenses, purposes, type Action, type Grant, type Item, type Room, type Scene } from "./types";
import styles from "./HomePanel.module.css";

type Edit = Pick<Action, "kind" | "target"> & Partial<Pick<Action, "slot" | "turn" | "story" | "duration_minutes" | "grants">>;
type Place = Pick<Item, "slot" | "turn"> & { revision: number };
const purposeKeys = Object.keys(purposes) as Scene["purpose"][];
const seasons = { day:"白昼", sunset:"薄暮", night:"夜晚", clear:"晴", rain:"雨", snow:"雪" };

// While the renderer loads the owner can already select and preview real items.
// Use the private projection only here, never in a public source or its fallback.
function FloorPlan({ room, selected, pick }: {room: Room; selected: string; pick: (id: string) => void}) {
  return <div className={styles.plan} role="group" aria-label="阁楼平面图">
    {room.sockets.map(socket => {
      const [x,,z] = socket.position;
      const position = { left: `clamp(16%, ${50 + x * 16}%, 84%)`, top: (60 + z * 22) + "%" };
      const item = room.items.find(candidate => candidate.slot === socket.id);
      return item ? <button key={socket.id} style={position} aria-pressed={selected === item.id}
        data-lit={item.lit} onClick={() => pick(item.id)}>
        <small>{socket.label}</small>{room.assets.find(asset => asset.id === item.asset)?.label}
      </button> : <span key={socket.id} style={position}>{socket.label}</span>;
    })}
    <p role="status">正在加载三维画面 · 可先选择物品</p>
  </div>;
}

function Permissions({ item, send }: {item: Item; send: (edit: Edit) => void}) {
  const [grants, set] = useState(item.grants || []);
  return <details>
    <summary>公开许可 · {item.grants?.length || 0} 种用途</summary>
    {purposeKeys.map(purpose => {
      const grant = grants.find(g => g.purpose === purpose);
      function change(next?: Grant) {
        set([...grants.filter(g => g.purpose !== purpose), ...(next ? [next] : [])]);
      }
      return <div key={purpose} className={styles.line}>
        <label><input type="checkbox" checked={!!grant} onChange={() =>
          change(grant ? undefined : {purpose,story:false,donor:false})}/>{purposes[purpose]}外观</label>
        {grant && item.donor && <label><input type="checkbox" checked={grant.donor}
          aria-label={purposes[purpose]+"赠送者"} onChange={() => change({...grant, donor:!grant.donor})}/>赠送者</label>}
        {grant && item.story && <label><input type="checkbox" checked={grant.story}
          aria-label={purposes[purpose]+"赠礼故事"} onChange={() => change({...grant, story:!grant.story})}/>故事</label>}
      </div>;
    })}
    <div className={styles.line}>
      <button onClick={() => send({kind:"grant", target:item.id, grants})}>保存许可</button>
      <button disabled={!item.grants?.length} onClick={() => send({kind:"grant",target:item.id,grants:[]})}>撤回全部</button>
    </div>
  </details>;
}

function Workshop() {
  const [room, setRoom] = useState<Room>();
  const [selected, select] = useState("");
  const [camera, point] = useState(initialCamera);
  const [preview, place] = useState<Place>();
  const [source, show] = useState<"owner" | Scene["purpose"]>("owner");
  const [shot, setShot] = useState<Scene>();
  const [asset, gift] = useState("lamp");
  const [story, write] = useState("");
  const [duration, limit] = useState("");
  const [render, toggle] = useState(true);
  const [busy, wait] = useState(false);
  const [error, report] = useState("");
  const [notice, inform] = useState("");
  const pending = useRef<Action | null>(null);
  const scope = useRef("");
  const sequence = useRef(0);
  const started = useRef(false);
  const reload = useCallback(async () => {
    const id = ++sequence.current;
    const next = await apiGet("/api/v1/persona/home", { cache: "no-store" });
    if (id !== sequence.current) return;
    if (scope.current && scope.current !== next.scope_token) {
      pending.current = null;
      write(""); select(""); place(undefined); show("owner"); inform("身份或插件授权已变化，已重新读取房间。");
    }
    scope.current = next.scope_token;
    setRoom(old => old?.revision === next.revision && old.scope_token === next.scope_token
      && old.enabled === next.enabled
      && JSON.stringify(old.setting) === JSON.stringify(next.setting)
      && old.items.every((obj,i) => obj.locked_until === next.items[i]?.locked_until) ? old : next);
  }, []);
  useEffect(() => {
    const refresh = () => {
      if (!document.hidden && !started.current) void reload().catch(e => report(errorMessage(e)));
    };
    refresh();
    window.addEventListener("focus",refresh);
    const timer = window.setInterval(refresh, 5000);
    return () => { clearInterval(timer); window.removeEventListener("focus",refresh); };
  }, [reload]);

  if (!room) return error ? <p role="alert">{error}</p> : <p role="status">正在读取房间…</p>;
  const state = room;
  const item = room.items.find(i => i.id === selected) || room.items[0];
  const assetFor = (id: string) => state.assets.find(a => a.id === id);
  const where = (slot: string) => state.sockets.find(s => s.id === slot)?.label || "收纳箱";
  const current = assetFor(item.asset);
  const layout = preview?.revision === room.revision ? preview : item;
  const locked = item.locked_until != null;
  const rendered = layout !== item ? {...room, items:room.items.map(i => i.id === item.id ? {...item,...layout} : i)} : room;

  function pick(id: string) {
    select(id); place(undefined); report(""); inform("");
  }

  function move(yaw: number, pitch: number) {
    point(old => ({...old, yaw:Math.min(.4,Math.max(-.4,yaw)), pitch:Math.min(.15,Math.max(-.14,pitch))}));
  }

  async function send(edit: Edit) {
    if (started.current) return;
    started.current = true;
    ++sequence.current;
    wait(true); report(""); inform("");
    let request: Action = {
      slot:"", turn:0, story:"", ...edit, character_id:state.character_id, scope_token:state.scope_token,
      operation_id: pending.current?.operation_id || createRequestId(), expected_revision:state.revision,
    };
    if (pending.current) {
      const retry = {...request, expected_revision:pending.current.expected_revision};
      if (JSON.stringify(pending.current) === JSON.stringify(retry)) request = pending.current;
      else request.operation_id = createRequestId();
    }
    pending.current = request;
    try {
      const receipt = await apiPost("/api/v1/persona/home/actions",{ body:request });
      pending.current = null;
      select(receipt.item_id); place(undefined);
      if (edit.kind === "gift") write("");
      inform(receipt.summary + " · 第 " + receipt.revision + " 版");
      await reload();
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        pending.current = null;
        place(undefined);
        await reload().catch(() => {});
      }
      report(errorMessage(e));
    } finally {
      started.current = false;
      wait(false);
    }
  }

  const position = {slot:layout.slot, turn:layout.turn, target:item.id};
  const setting = room.setting;
  const cameraBar = <div className={styles.line}>
    {(Object.keys(lenses) as (keyof typeof lenses)[]).map(lens => <button key={lens}
      aria-pressed={camera.lens === lens} onClick={() => point({...initialCamera,lens})}>{lenses[lens]}</button>)}
    {source === "owner" && <>
    <button aria-label="向左看" onClick={() => move(camera.yaw-.1,camera.pitch)}>←</button>
    <button aria-label="向右看" onClick={() => move(camera.yaw+.1,camera.pitch)}>→</button>
    <button aria-label="俯视" onClick={() => move(camera.yaw,camera.pitch+.06)}>↓</button>
    <button aria-label="仰视" onClick={() => move(camera.yaw,camera.pitch-.06)}>↑</button>
    </>}
    <button onClick={() => toggle(!render)}>{render ? "关闭画面" : "开启画面"}</button>
  </div>;
  return <div className={styles.workshop}>
    <div className={styles.line}>
      <strong>{room.character_name}的阁楼</strong>
      <span>{seasons[setting.period]} · {seasons[setting.weather]} {setting.holiday} · 第 {room.revision} 版</span>
      <button onClick={() => void reload().catch(e => report(errorMessage(e)))}>刷新</button>
      <select aria-label="取景用途" value={source} onChange={e => {
        show(e.target.value as typeof source); place(undefined); point({...initialCamera, lens:camera.lens});
      }}>
        <option value="owner">私有房间</option>
        {purposeKeys.map(p => <option key={p} value={p}>{purposes[p]}取景</option>)}
      </select>
    </div>
    {render && <div className={styles.stage}>
      {source === "owner" ? <Suspense fallback={<FloorPlan room={rendered} selected={item.id} pick={pick} />}>
        <RoomCanvas scene={rendered} camera={camera} selected={item.id} pick={pick} move={move} />
      </Suspense> : <SceneSource purpose={source} camera={camera} onScene={setShot} />}
      {layout !== item && <span>布置预览 · 尚未保存</span>}
    </div>}
    {cameraBar}
    {source !== "owner" ? <div className={styles.line}>
      {shot?.purpose === source && <a target="_blank" rel="noreferrer" href={studioPath("/overlay?home="+source+"&shot="+camera.lens+
        (source === "live" ? "" : "&version="+shot.version))}>
        打开{purposes[source]}画面 ↗
      </a>}
      <span>仅展示已授权物品。{source === "live" ? "独立浏览器源使用播放器凭证，撤权后自动刷新。" : "画面绑定当前版本，变化后需重新取景。"}</span>
      {source !== "live" && shot?.purpose === source && <ExportFrame scene={shot} lens={camera.lens} key={shot.version}/>}
    </div> : <>
    <fieldset disabled={busy} className={styles.tools}>
      <div className={styles.inventory}>
        <strong>物品 · {room.items.length}</strong>
        {room.items.map(i => <button key={i.id} aria-pressed={i===item} onClick={() => pick(i.id)}>
          {assetFor(i.asset)?.label || "素材不可用"} <span>{i.locked_until != null ? "固定 · " : ""}{where(i.slot)}</span>
        </button>)}
      </div>
      <div className={styles.inspect}>
        <div className={styles.line}>
          <strong>{current?.label || "素材不可用"}</strong>
          {item.protected && <span>受保护</span>}
          {current?.light && <button onClick={() => send({kind:"light",target:item.id})}>{item.lit?"关灯":"开灯"}</button>}
        </div>
        {item.donor && <p>{item.donor}赠送{item.story && " · "+item.story}</p>}
        {item.suggestion != null && <p>等待角色决定 · 建议放在{where(item.suggestion)}</p>}
        {locked && <p>已固定{item.locked_until ? "至 "+new Date(item.locked_until*1000).toLocaleString() : "，由号主解除"}</p>}
        <div className={styles.line}>
          <select aria-label="摆放位置" value={layout.slot} onChange={e => place({slot:e.target.value,turn:layout.turn,revision:room.revision})}>
            <option value="">收纳箱</option>
            {room.sockets.filter(s => current?.sockets.includes(s.id)).map(s => {
              const busy = room.items.some(i => i !== item && i.slot === s.id);
              return <option key={s.id} value={s.id} disabled={busy}>{s.label}{busy?" · 已占用":""}</option>;
            })}
          </select>
          <button onClick={() => place({slot:layout.slot,turn:((layout.turn+90)%360) as Item["turn"], revision:room.revision})}>旋转 · {layout.turn}°</button>
          <button disabled={layout === item || locked} className={styles.save} onClick={() => send({kind:"place",...position})}>保存布置</button>
          <button disabled={!preview} onClick={() => place(undefined)}>取消预览</button>
        </div>
        <div className={styles.line}>
          <button disabled={locked || layout === item} onClick={() => send({kind:"suggest",target:item.id,slot:layout.slot})}>建议这个位置</button>
          <button disabled={locked || !room.enabled} onClick={() => send({kind:"consider",target:item.id})}>让角色布置</button>
          <button disabled={!room.undo_revision} onClick={() => send({kind:"undo",target:String(room.undo_revision)})}>撤销上次布置</button>
        </div>
        <details>
          <summary>号主指令 · 固定位置</summary>
          <div className={styles.line}>
            <select aria-label="固定时长" value={duration} onChange={e => limit(e.target.value)}>
              <option value="">直到解除</option><option value="60">1 小时</option><option value="1440">1 天</option>
            </select>
            <button disabled={!layout.slot} onClick={() => send({kind:"lock",...position,duration_minutes:duration?Number(duration):null})}>
              {locked?"更新固定":"固定到"+where(layout.slot)}
            </button>
            {locked && <button onClick={() => send({kind:"unlock",target:item.id})}>解除固定</button>}
          </div>
        </details>
        <Permissions key={item.id+":"+room.revision} item={item} send={send} />
        {current && <small>{current.source} v{current.version} · {current.size.join(" × ")} 米</small>}
      </div>
    </fieldset>
    <details>
      <summary>赠送物品</summary>
      <div className={styles.line}>
        <select aria-label="选择礼物" value={asset} onChange={e => gift(e.target.value)}>
          {room.assets.map(a => <option key={a.id} value={a.id}>{a.label}</option>)}
        </select>
        <input aria-label="赠礼故事" placeholder="私有赠礼故事（可选）" value={story} maxLength={240} onChange={e => write(e.target.value)} />
        <button className={styles.save} disabled={busy} onClick={() => send({kind:"gift",target:asset,story})}>赠送到收纳箱</button>
      </div>
    </details>
    {room.recent.length > 0 && <details>
      <summary>最近变化 · {room.recent[0]}</summary>
      {room.recent.map((entry,i) => <p key={i}>第 {room.revision-i} 版 · {entry}</p>)}
    </details>}
    {!room.enabled && <p role="status">家园插件已停用，保留私有清单，可撤回全部许可。</p>}
    </>}
    {(notice || busy) && <p role="status">{busy?"正在处理…":notice}</p>}
    {preview && layout === item && <p role="alert">房间已有新变化，请核对最近改动并重新预览。</p>}
    {error && <p role="alert">{error}</p>}
  </div>;
}

export function HomePanel({scopeKey}: {scopeKey: string}) {
  const [open, setOpen] = useState(() => parseHashRoute(location.hash).anchor === "home");
  useEffect(() => {
    const deepLink = () => {
      if (parseHashRoute(location.hash).anchor === "home") {
        prepareRoom();
        setOpen(true);
      }
    };
    deepLink();
    window.addEventListener("hashchange", deepLink);
    return () => window.removeEventListener("hashchange", deepLink);
  }, []);
  return <section id="home" className={styles.panel} aria-label="互动家园">
    <button className={styles.heading} aria-expanded={open} onClick={() => {
      if (!open) prepareRoom();
      setOpen(!open);
    }}>
      <span aria-hidden="true">{open?"▾":"▸"}</span> 互动家园
    </button>
    {!open && <span>阁楼、礼物与公开取景</span>}
    {open && <Workshop key={scopeKey} />}
  </section>;
}
