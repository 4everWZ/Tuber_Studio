import { lazy, Suspense, useCallback, useEffect, useState, type ComponentType, type ReactNode } from "react";
import { WorkbenchCompanion } from "@/features/chat/WorkbenchCompanion";
import { prepareRoom } from "@/features/persona/home/loadRoom";
import type { OpenManageMemoriesDetail } from "@/features/persona/types";
import { operationsStore } from "@/shared/operations/operationsStore";
import type { AutomationStatus } from "@/shared/operations/types";
import type { PageId, ParsedRoute } from "@/shell/navigation";

type Slot = ComponentType<{ route: ParsedRoute }>;

function workspace(load: () => Promise<Slot>) {
  let request: Promise<{ default: Slot }> | undefined;
  // Reuse the in-flight CSS + JS import during the initial authentication.
  const routeModule = () => request ??= load().then(component => ({ default: component }));
  return {
    View: lazy(routeModule),
    prepare: () => { void routeModule().catch(() => { request = undefined; }); },
  };
}

const chat = workspace(() => import("@/features/chat").then(m => m.ChatFeature));
const operations = workspace(() => import("@/features/operations").then(m => m.OperationsFeature));
const live = workspace(() => import("@/features/live/LiveFeature").then(m => m.LiveFeature));
const persona = workspace(() => import("@/features/persona").then(m => m.PersonaFeature));
const personalization = workspace(() => import("@/features/persona/PersonalizationPage").then(m => m.PersonalizationPage));
const settings = workspace(() => import("@/features/settings").then(m => m.SettingsFeature));
const replay = workspace(async () => {
  const { ReplayStudio } = await import("@/features/live/replay/ReplayStudio");
  return ({ route }) => <ReplayStudio showSpace={route.routeId === "space"} />;
});

const ManageMemoriesModal = lazy(() => import("@/features/persona/ManageMemoriesModal")
  .then(m => ({ default: m.ManageMemoriesModal })));

const slots: Record<PageId, ReturnType<typeof workspace>> = {
  chat, automation: operations, "automation-records": operations, "automation-settings": operations,
  comments: operations, messages: operations, social: operations, dynamics: operations,
  videos: operations, issues: operations,
  live, "live-scene": live, "live-interaction": live, "live-music": live, "live-settings": live,
  characters: persona, voices: persona, assets: persona, personalization,
  settings, accounts: settings, overview: settings,
};

function currentSlot(route: ParsedRoute) {
  return route.page === "videos" && route.routeKind === "replay" ? replay : slots[route.page];
}

// Overlap the requested view's code with session bootstrap. No business requests
// occur until the authenticated workspace mounts.
export function prepareWorkbenchRoute(route: ParsedRoute) {
  currentSlot(route).prepare();
  if (route.anchor === "home") prepareRoom();
}

export function renderWorkbench(route: ParsedRoute, children: ReactNode, accountSignal: string) {
  return (
    <WorkbenchCompanion chatVisible={route.page === "chat"} routeKey={route.page} accountSignal={accountSignal}>
      {children}
    </WorkbenchCompanion>
  );
}

const MANAGE_MEMORIES_HASH_RE = /^#personalization(?:\/|#)(?:manage-memories)$/;

function normalizeScope(scope: string | undefined): "all" | "owner" | "public" {
  if (scope === "owner" || scope === "public") return scope;
  return "all";
}

function hashTriggersMemoryModal(hash: string): boolean {
  return MANAGE_MEMORIES_HASH_RE.test(hash);
}

export function ManageMemoriesHost({ currentHash }: { currentHash: string }) {
  const [open, setOpen] = useState(() => hashTriggersMemoryModal(currentHash));
  const [modalDetail, setModalDetail] = useState<OpenManageMemoriesDetail>({});

  useEffect(() => {
    if (hashTriggersMemoryModal(currentHash)) {
      setModalDetail({});
      setOpen(true);
    }
  }, [currentHash]);

  useEffect(() => {
    if (typeof window === "undefined") return;
    const onOpenManageMemories = (event: Event) => {
      event.preventDefault();
      const custom = event as CustomEvent<OpenManageMemoriesDetail | undefined>;
      setModalDetail(custom.detail ?? {});
      setOpen(true);
    };
    const onHashChange = () => {
      if (hashTriggersMemoryModal(window.location.hash)) {
        setModalDetail({});
        setOpen(true);
      }
    };
    window.addEventListener("aqua:open-manage-memories", onOpenManageMemories);
    window.addEventListener("hashchange", onHashChange);
    return () => {
      window.removeEventListener("aqua:open-manage-memories", onOpenManageMemories);
      window.removeEventListener("hashchange", onHashChange);
    };
  }, []);

  const handleClose = useCallback(() => {
    setOpen(false);
    setModalDetail({});
    if (typeof window !== "undefined" && hashTriggersMemoryModal(window.location.hash)) {
      window.history.replaceState(null, "", "#personalization");
    }
  }, []);

  if (!open) return null;
  return (
    <Suspense fallback={<p role="status">正在打开管理记忆…</p>}>
      <ManageMemoriesModal
        open={open}
        initialScope={normalizeScope(modalDetail.scope)}
        highlightMemoryId={modalDetail.memoryId ?? null}
        highlightSnippet={modalDetail.snippet ?? null}
        onClose={handleClose}
      />
    </Suspense>
  );
}

interface AutomationStatusEventDetail {
  automation?: AutomationStatus | {
    state?: string | null;
    enabled?: boolean;
    emergency?: boolean;
    epoch?: number;
    inbox_enabled?: boolean;
    discovery_enabled?: boolean;
    comment_cooldown_until?: number | null;
  } | null;
  refresh?: boolean;
}

export function AutomationStatusBridge() {
  useEffect(() => {
    if (typeof window === "undefined") return;
    const onAutomationStatus = (event: Event) => {
      const detail = (event as CustomEvent<AutomationStatusEventDetail | undefined>).detail;
      if (!detail) return;
      if (detail.automation) {
        const candidate = detail.automation;
        if ("policy" in candidate || "settings" in candidate || "effective" in candidate) {
          operationsStore.applyAutomationStatus(candidate as AutomationStatus);
        } else {
          operationsStore.applyLiveStatus({
            ...candidate,
            state: candidate.state ?? undefined,
          });
        }
      }
      if (detail.refresh) {
        void operationsStore.refreshStatus();
      }
    };
    window.addEventListener("aqua:automation-status", onAutomationStatus);
    return () => {
      window.removeEventListener("aqua:automation-status", onAutomationStatus);
    };
  }, []);

  return null;
}

export function renderWorkbenchRoute(route: ParsedRoute): ReactNode {
  const { View } = currentSlot(route);
  return (
    <>
      <View route={route} />
      <ManageMemoriesHost currentHash={route.hash} />
      <AutomationStatusBridge />
    </>
  );
}
