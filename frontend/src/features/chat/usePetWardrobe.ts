import { useEffect, useState } from "react";
import { apiRequest } from "@/shared/api/client";
import { matchLocalPetWardrobe } from "@/shared/avatar/dafeiyuPet";
import { CONTROL_SYNC_EVENT, type ControlSyncEventDetail, type DomainOverrideState } from "@/shared/ui/SessionOverrideBanner";

interface WardrobeState {
  character_id: string;
  active_form: string;
  active_outfit_id: string;
}

export function usePetWardrobe(characterId: string, installed: boolean, revision: number) {
  const [match, setMatch] = useState<{
    characterId: string;
    skin: ReturnType<typeof matchLocalPetWardrobe>;
    pending: boolean;
  } | null>(null);
  useEffect(() => {
    if (!installed || !characterId) return;
    let pending: AbortController | undefined;
    const refresh = () => {
      pending?.abort();
      const controller = new AbortController();
      pending = controller;
      const { signal } = controller;
      setMatch((current) => current?.characterId === characterId
        ? { ...current, pending: true }
        : { characterId, skin: null, pending: true });
      void Promise.all([
        apiRequest<WardrobeState>("/api/v1/persona/embodiment/{character_id}", {
          pathParams: { character_id: characterId }, signal,
        }),
        apiRequest<{ overrides?: { persona?: DomainOverrideState } }>("/api/v1/control/overrides", { signal }),
      ]).then(([state, result]) => {
        if (signal.aborted) return;
        const overrides = result.overrides?.persona?.flat_overrides;
        // A temporary wardrobe override can choose an outfit by form. Conservatively
        // show the static Pet until the base outfit is again authoritative.
        const overridden = overrides?.["embodiment.active_form"] != null ||
          overrides?.["embodiment.active_outfit_id"] != null;
        setMatch({
          characterId,
          skin: !overridden && state.character_id === characterId
            ? matchLocalPetWardrobe(characterId, state.active_form, state.active_outfit_id)
            : null,
          pending: false,
        });
      }).catch(() => {
        if (!signal.aborted) setMatch({ characterId, skin: null, pending: false });
      });
    };
    const onControl = (event: Event) => {
      const detail = (event as CustomEvent<ControlSyncEventDetail>).detail;
      const domains = detail?.domains ?? (detail?.domain ? [detail.domain] : []);
      if (!domains.length || domains.includes("persona")) refresh();
    };
    const onVisible = () => {
      if (!document.hidden) refresh();
    };
    window.addEventListener(CONTROL_SYNC_EVENT, onControl);
    document.addEventListener("visibilitychange", onVisible);
    refresh();
    return () => {
      pending?.abort();
      window.removeEventListener(CONTROL_SYNC_EVENT, onControl);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [characterId, installed, revision]);
  return installed && match?.characterId === characterId ? match : null;
}
