import { lazy, Suspense, useEffect, useState } from "react";
import { apiGet, apiPost } from "@/shared/api/client";
import { initialCamera, type Camera, type Scene } from "./types";

export const RoomCanvas = lazy(() => import("./RoomCanvas"));

// Public rendering has its own lifetime. Never fetch a private snapshot here, even as fallback.
export function SceneSource({ purpose, camera = initialCamera, overlay = false, version, onScene }: {
  purpose: Scene["purpose"]; camera?: Camera; overlay?: boolean; version?: string;
  onScene?: (scene: Scene | undefined) => void;
}) {
  const [scene, set] = useState<Scene>();
  const [unavailable, setUnavailable] = useState(false);
  useEffect(() => {
    onScene?.(scene);
    return () => onScene?.(undefined);
  }, [scene,onScene]);
  useEffect(() => {
    let closed = false;
    let timer = 0;
    let request: AbortController | undefined;
    async function read() {
      request?.abort();
      clearTimeout(timer);
      const controller = new AbortController();
      request = controller;
      const {signal} = controller;
      const watchdog = window.setTimeout(() => {
        if (!signal.aborted && !closed) { set(undefined); setUnavailable(true); controller.abort(); }
      }, 3500);
      try {
        if (overlay) {
          const token = new URLSearchParams(location.hash.slice(1)).get("token");
          if (token) {
            await apiPost("/api/v1/system/auth/overlay", { body: {token}, signal });
            if (!signal.aborted) history.replaceState(null,"",location.pathname+location.search);
          }
        }
        const next = await apiGet("/api/v1/persona/home/scenes/{purpose}", {
          pathParams: {purpose}, cache: "no-store", signal,
        });
        if (!closed && !signal.aborted) {
          const valid = next.available && (version === undefined || next.version === version);
          set(previous => !valid ? undefined : previous?.version === next.version ? previous : next);
          setUnavailable(!valid);
        }
      } catch {
        if (!closed && !signal.aborted) { set(undefined); setUnavailable(true); }
      } finally {
        clearTimeout(watchdog);
        if (!closed && request === controller && !document.hidden) timer = window.setTimeout(read, 1500);
      }
    }
    function visibility() {
      if (document.hidden) {
        clearTimeout(timer); request?.abort(); set(undefined);
      } else void read();
    }
    document.addEventListener("visibilitychange",visibility);
    visibility();
    return () => {
      closed = true;
      request?.abort();
      clearTimeout(timer);
      document.removeEventListener("visibilitychange",visibility);
    };
  }, [purpose, overlay, version]);
  return <>
    {scene && scene.purpose === purpose ? <Suspense fallback={null}>
      <RoomCanvas scene={scene} camera={camera} selected={scene.items[0]?.id || ""} />
      {!overlay && <small style={{position:"absolute",left:10,bottom:10,color:"#fff",background:"#241c28cc",padding:"5px 8px"}}>
        已授权 {scene.items.length} 件 · 画面 {scene.version.slice(0,8)}
      </small>}
    </Suspense> : !overlay && <p role="status">{unavailable ? "取景不可用，已切到安全背景" : "正在核验取景权限…"}</p>}
  </>;
}

export default function HomeSource() {
  const query = new URLSearchParams(location.search);
  const requested = query.get("home");
  const purpose = requested === "dynamic" || requested === "video" ? requested : "live";
  const lens = query.get("shot");
  return <div style={{position:"fixed", inset:0, background:"#29293e"}}>
    <SceneSource purpose={purpose} camera={{...initialCamera, lens:lens === "desk" || lens === "detail" ? lens : "wide"}}
      overlay version={purpose === "live" ? undefined : query.get("version") || ""} />
  </div>;
}
