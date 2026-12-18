import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "@/shared/styles/global.css";
import { renderWorkbench, renderWorkbenchRoute } from "@/app/routes";
import { ActiveReplayGuard } from "@/features/live/ReplayCapture";
import { AppShell } from "@/shell/AppShell";

const rootEl = document.getElementById("root");
if (rootEl) {
  createRoot(rootEl).render(
    <StrictMode>
      <ActiveReplayGuard />
      <AppShell renderRoute={renderWorkbenchRoute} renderWorkspace={renderWorkbench} />
    </StrictMode>
  );
}
