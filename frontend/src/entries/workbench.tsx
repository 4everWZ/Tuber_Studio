import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "@/shared/styles/global.css";
import { prepareWorkbenchRoute, renderWorkbench, renderWorkbenchRoute } from "@/app/routes";
import { ActiveReplayGuard } from "@/features/live/ReplayCapture";
import { AppShell } from "@/shell/AppShell";
import { parseHashRoute } from "@/shell/navigation";

const rootEl = document.getElementById("root");
if (rootEl) {
  prepareWorkbenchRoute(parseHashRoute(window.location.hash));
  createRoot(rootEl).render(
    <StrictMode>
      <ActiveReplayGuard />
      <AppShell renderRoute={renderWorkbenchRoute} renderWorkspace={renderWorkbench} />
    </StrictMode>
  );
}
