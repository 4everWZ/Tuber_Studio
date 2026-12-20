import { lazy, Suspense, useEffect, type ComponentType } from "react";
import { studioPath } from "@/shared/api/client";
import type { Oc3DAvatarCanvasProps } from "./Oc3DAvatarCanvas";

function Unavailable({ modelUrl, onError }: Oc3DAvatarCanvasProps) {
  useEffect(() => onError?.(studioPath(modelUrl)), [modelUrl, onError]);
  return null;
}

// Both live renderers keep their existing 2D layer until the GLB is ready.
const Canvas = lazy<ComponentType<Oc3DAvatarCanvasProps>>(() => import("./Oc3DAvatarCanvas").then(
  ({ Oc3DAvatarCanvas }) => ({ default: Oc3DAvatarCanvas }),
  () => ({ default: Unavailable }),
));

export function Oc3DAvatarCanvas(props: Oc3DAvatarCanvasProps) {
  return <Suspense fallback={null}><Canvas {...props} /></Suspense>;
}
