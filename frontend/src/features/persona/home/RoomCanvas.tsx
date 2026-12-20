import { useEffect, useRef, useState } from "react";
import * as T from "three";
import { Attic } from "./attic";
import type { Camera, Room, Scene } from "./types";

export type RoomCanvasProps = {
  scene: Room | Scene;
  camera: Camera;
  selected: string;
  pick?: (id: string) => void;
  move?: (yaw: number, pitch: number) => void;
};

function roomRenderer(canvas: HTMLCanvasElement, fallback: () => void) {
  const renderer = new T.WebGLRenderer({ canvas, antialias: true, alpha: false, powerPreference: "low-power" });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, 1.75));
  renderer.shadowMap.enabled = true;
  renderer.shadowMap.type = T.PCFShadowMap;
  renderer.shadowMap.autoUpdate = false;
  const room = new Attic();
  const camera = new T.PerspectiveCamera(42, 1, .035, 60);
  const aim = new T.Vector3();
  const eye = new T.Vector3();
  const look = new T.Vector3();
  const reduce = matchMedia("(prefers-reduced-motion: reduce)");
  const ray = new T.Raycaster();
  let current: RoomCanvasProps | undefined;
  let frame = 0, last = 0, moved = false;
  let drag: {x: number; y: number; yaw: number; pitch: number} | undefined;

  function draw(now: number) {
    frame = 0;
    if (document.hidden || !current) return;
    const blend = !last || reduce.matches || drag ? 1 : 1 - Math.exp(-Math.max(12, now-last) / 72);
    last = now;
    camera.position.lerp(eye,blend);
    look.lerp(aim,blend);
    camera.lookAt(look);
    renderer.render(room.scene, camera);
    if (camera.position.distanceToSquared(eye)+look.distanceToSquared(aim) > .00004) {
      frame = requestAnimationFrame(draw);
    } else {
      canvas.dataset.lens = current.camera.lens;
    }
  }

  function update(value: RoomCanvasProps, resize = false) {
    if (value.scene !== current?.scene) {
      room.sync(value.scene);
      renderer.shadowMap.needsUpdate = true;
    }
    const {camera: view, scene, selected} = value;
    const item = scene.items.find(i => i.id === selected && i.slot);
    const socket = scene.sockets.find(s => s.id === item?.slot);
    const height = scene.assets.find(a => a.id === item?.asset)?.size[1] || .4;
    const first = !current;
    current = value;
    if (first || resize) {
      const { clientWidth: w, clientHeight: h } = canvas;
      if (!w || !h) return;
      renderer.setSize(w,h,false);
      camera.aspect = w/h;
      camera.updateProjectionMatrix();
    }
    if (view.lens === "wide") {
      aim.set(0,1.53,-.22);
      eye.set(0,3.18,Math.max(7.03, 10.92/camera.aspect));
    } else if (view.lens === "desk") {
      aim.set(-1.34,1.05,-1.42);
      eye.set(-.41,1.42,1.04);
    } else {
      if (socket) aim.set(...socket.position).add(new T.Vector3(0,height*.49,0));
      else aim.set(.14,.47,.78);
      const reach = Math.max(.71,height*2.1);
      eye.set(aim.x+(aim.x < -1.5 ? .49 : -.23)*reach,aim.y+reach*.39,aim.z+reach);
    }
    const offset = eye.sub(aim);
    offset.applyAxisAngle(new T.Vector3(1,0,0),-view.pitch);
    offset.applyAxisAngle(new T.Vector3(0,1,0),view.yaw);
    eye.add(aim);
    if (resize || first || !frame) last = first || resize ? 0 : performance.now();
    if (!frame) frame = requestAnimationFrame(draw);
  }

  function down(e: PointerEvent) {
    if (!current?.pick || e.button !== 0) return;
    drag = {x:e.clientX,y:e.clientY,yaw:current.camera.yaw,pitch:current.camera.pitch};
    moved = false;
    canvas.setPointerCapture(e.pointerId);
  }

  function pointer(e: PointerEvent) {
    if (!drag || !current) return;
    const dx = e.clientX-drag.x, dy = e.clientY-drag.y;
    if (Math.abs(dx)+Math.abs(dy) > 4) moved = true;
    if (moved) current.move?.(drag.yaw-dx*.005, drag.pitch+dy*.004);
  }

  function up(e: PointerEvent) {
    if (!drag) return;
    drag = undefined;
    if (moved) return;
    const rect = canvas.getBoundingClientRect();
    ray.setFromCamera(new T.Vector2(2*(e.clientX-rect.left)/rect.width-1,1-2*(e.clientY-rect.top)/rect.height), camera);
    const hit = ray.intersectObjects(room.scene.children,true).find(h => h.object.visible && h.object.parent?.visible);
    const id = hit?.object.parent?.userData.item;
    if (id) current?.pick?.(id);
  }

  function cancel() { drag = undefined; }
  function resume() { if (current && !document.hidden) update(current,true); }
  const observer = new ResizeObserver(resume);
  observer.observe(canvas);
  document.addEventListener("visibilitychange",resume);
  canvas.addEventListener("webglcontextlost",fallback);
  canvas.addEventListener("pointerdown",down);
  canvas.addEventListener("pointermove",pointer);
  canvas.addEventListener("pointerup",up);
  canvas.addEventListener("pointercancel",cancel);
  return {
    update,
    dispose() {
      observer.disconnect();
      document.removeEventListener("visibilitychange",resume);
      canvas.removeEventListener("webglcontextlost",fallback);
      canvas.removeEventListener("pointerdown",down);
      canvas.removeEventListener("pointermove",pointer);
      canvas.removeEventListener("pointerup",up);
      canvas.removeEventListener("pointercancel",cancel);
      cancelAnimationFrame(frame);
      room.dispose();
      renderer.dispose();
      queueMicrotask(() => { if (!canvas.isConnected) renderer.forceContextLoss(); });
    },
  };
}

export default function RoomCanvas(props: RoomCanvasProps) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const room = useRef<ReturnType<typeof roomRenderer> | null>(null);
  const [failed, fail] = useState(false);
  useEffect(() => {
    if (!canvas.current || failed) return;
    try {
      room.current = roomRenderer(canvas.current, () => fail(true));
      return () => { room.current?.dispose(); room.current = null; };
    } catch {
      fail(true);
    }
  }, [failed]);
  useEffect(() => { room.current?.update(props); });
  if (failed) return props.pick ? <p role="alert">三维画面不可用，仍可在物品清单中布置房间。</p> : null;
  return <canvas ref={canvas} aria-label="阁楼三维画面" role="img"
    style={{ width: "100%", height: "100%", display: "block", touchAction: "none", cursor: props.pick ? "grab" : "auto" }} />;
}
