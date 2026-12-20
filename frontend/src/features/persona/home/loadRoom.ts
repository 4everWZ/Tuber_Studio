import { createElement, lazy, type ComponentType } from "react";
import type { RoomCanvasProps } from "./RoomCanvas";

// Start only on a room intent. Both the public source and owner stage use the
// same module; warming it never requests private data or allocates a renderer.
const load = () => import("./RoomCanvas");
function Offline({ pick }: RoomCanvasProps) {
  return pick ? createElement("p", {role: "alert"}, "三维组件未能加载，仍可在清单中布置房间。") : null;
}
export const RoomCanvas = lazy<ComponentType<RoomCanvasProps>>(() =>
  load().catch(() => ({ default: Offline })));
export function prepareRoom() {
  void load().catch(() => undefined);
}
