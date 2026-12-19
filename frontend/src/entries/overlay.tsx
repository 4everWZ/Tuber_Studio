import { lazy, StrictMode, Suspense } from "react";
import { createRoot } from "react-dom/client";
import { OverlayPlayerApp } from "@/features/live";

const rootEl = document.getElementById("root");
const HomeSource = lazy(() => import("@/features/persona/home/SceneSource"));
if (rootEl) {
  createRoot(rootEl).render(
    <StrictMode>
      {new URLSearchParams(location.search).has("home")
        ? <Suspense fallback={null}><HomeSource /></Suspense>
        : <OverlayPlayerApp />}
    </StrictMode>
  );
}
