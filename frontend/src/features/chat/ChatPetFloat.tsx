import { useCallback, useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { apiGet, apiPut, studioPath } from "@/shared/api/client";
import { useCharacterDisplay } from "@/shared/hooks/useCharacterDisplay";
import type { LocalPetPack, PetForm } from "@/shared/avatar/localPetPack";
import { defaultMemePreviewUrl, MemePickerModal, type MemeAsset, type MemeListResponse } from "@/shared/ui/MemePickerModal";
import { LocalPetCanvas, type PetFrame } from "./LocalPetCanvas";
import type { LocalPetPackageState } from "./LocalPetPackage";
import styles from "./Companion.module.css";
import type { PetAssetRef, PetCharacterInfo, PetSelectionState } from "./types";

export function hasPetSource(asset: {
  source?: { author?: string | null; url?: string | null } | null;
  license?: { name?: string | null; url?: string | null } | null;
}): boolean {
  return Boolean(
    asset.source?.author?.trim() &&
      asset.license?.name?.trim() &&
      [asset.source?.url, asset.license?.url].every((value) => {
        try {
          return typeof value === "string" && new URL(value).protocol === "https:";
        } catch {
          return false;
        }
      })
  );
}

function useReducedMotion(): boolean {
  const [reduced, setReduced] = useState(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return false;
    return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  });

  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return;
    const mq = window.matchMedia("(prefers-reduced-motion: reduce)");
    const update = () => setReduced(mq.matches);
    update();
    mq.addEventListener?.("change", update);
    return () => mq.removeEventListener?.("change", update);
  }, []);

  return reduced;
}

export interface ChatPetFloatProps {
  character: PetCharacterInfo | null;
  callDialogOpen?: boolean;
  petSlotEl?: HTMLElement | null;
  localPack?: LocalPetPackageState;
  localForm?: PetForm | null;
  wardrobePending?: boolean;
  wardrobeMismatch?: boolean;
  wardrobeNotice?: string;
  readFrame?: () => PetFrame;
}

export function ChatPetFloat({
  character,
  callDialogOpen = false,
  petSlotEl = null,
  localPack,
  localForm,
  wardrobePending = false,
  wardrobeMismatch = false,
  wardrobeNotice,
  readFrame,
}: ChatPetFloatProps) {
  const display = useCharacterDisplay();
  const reducedMotion = useReducedMotion();

  const [pickerOpen, setPickerOpen] = useState(false);
  const [expressionState, setExpressionState] = useState<{
    characterId: string;
    revision: number;
    selected: PetAssetRef | null;
  } | null>(null);
  const [scopeKey, setScopeKey] = useState("");
  const [failedSrc, setFailedSrc] = useState<string | null>(null);
  const [canvasStatus, setCanvasStatus] = useState<{
    pack: LocalPetPack; form: PetForm; ready: boolean | null;
  } | null>(null);
  const onCanvasStatus = useCallback((pack: LocalPetPack, form: PetForm, ready: boolean | null) => {
    setCanvasStatus({ pack, form, ready });
  }, []);

  const nextScopeKey = character
    ? `${character.character_id}/${character.character_version ?? ""}`
    : "";

  useEffect(() => {
    if (nextScopeKey !== scopeKey) {
      setScopeKey(nextScopeKey);
      setPickerOpen(false);
      setExpressionState(null);
    }
  }, [nextScopeKey, scopeKey]);

  const applySelection = useCallback(
    (state: PetSelectionState | null | undefined) => {
      if (!state || !character || state.character_id !== character.character_id) return;
      setExpressionState((prev) => {
        const currentRev = prev && prev.characterId === character.character_id ? prev.revision : 0;
        if (state.revision < currentRev) return prev;
        return {
          characterId: state.character_id,
          revision: state.revision,
          selected: state.selected,
        };
      });
    },
      [character]
  );

  useEffect(() => {
    if (character?.pet) {
      applySelection(character.pet);
    }
  }, [character, applySelection]);

  useEffect(() => {
    if (reducedMotion) {
      setPickerOpen(false);
    }
  }, [reducedMotion]);

  const activeExpression =
    character && expressionState?.characterId === character.character_id
      ? expressionState.selected
      : null;

  const petHidden = !character || !display.value?.pets_enabled;
  const pack = localPack?.pack;
  const dynamicAllowed = Boolean(
    pack && localForm && readFrame && !petHidden && !reducedMotion && !activeExpression && !localPack?.paused
  );
  useEffect(() => {
    if (!dynamicAllowed) setCanvasStatus(null);
  }, [dynamicAllowed]);
  const attempted = canvasStatus?.pack === pack && canvasStatus?.form === localForm ? canvasStatus : null;
  const animated = Boolean(dynamicAllowed && !wardrobePending && attempted?.ready);
  let packageStatus: string | null = null;
  if (pack && localPack?.paused) packageStatus = "动态形象已暂停。";
  else if (pack && activeExpression) packageStatus = "已选宠物表情，恢复默认形象后可使用动态角色包。";
  else if (pack && reducedMotion) packageStatus = "系统已开启减少动态效果，当前显示静态宠物。";
  else if (pack && wardrobeMismatch) packageStatus = "本机角色包与当前衣橱造型不匹配，已回退到默认宠物。";
  else if (dynamicAllowed && attempted?.ready === false) packageStatus = "动态引擎加载失败，已回退到默认宠物。";

  let url: string | null | undefined = character?.avatar;
  if (reducedMotion) {
    url =
      character?.avatar_still ||
      (url && !url.toLowerCase().endsWith(".gif") ? url : null);
  }
  if (
    activeExpression && (activeExpression.manifest_owned || hasPetSource(activeExpression)) &&
    !(reducedMotion && activeExpression.animated)
  ) {
    url = activeExpression.preview_url;
  }

  const resolvedUrl = url ? studioPath(url) : null;
  const imageHidden = petHidden || animated || !resolvedUrl || failedSrc === resolvedUrl;
  const isPlaceholder = !animated && (!resolvedUrl || failedSrc === resolvedUrl);

  const loadPetItems = useCallback(async (): Promise<MemeListResponse> => {
    if (!character) return { items: [] };
    return apiGet<"/api/v1/persona/pets/{character_id}", MemeListResponse>(
      "/api/v1/persona/pets/{character_id}",
      { pathParams: { character_id: character.character_id } }
    );
  }, [character]);

  const acceptAsset = useCallback(
    (asset: MemeAsset) =>
      Boolean(asset.manifest_owned || hasPetSource(asset)) && !(reducedMotion && asset.animated),
    [reducedMotion]
  );

  const previewUrl = useCallback(
    (asset: MemeAsset) => asset.preview_url || defaultMemePreviewUrl(asset),
    []
  );

  const handleSelect = useCallback(
    async (assetId: string | null) => {
      if (!character) return;
      const saved = await apiPut<
        "/api/v1/persona/pets/{character_id}",
        PetSelectionState,
        { asset_id: string | null }
      >("/api/v1/persona/pets/{character_id}", {
        pathParams: { character_id: character.character_id },
        body: { asset_id: assetId },
      });
      applySelection(saved);
    },
    [character, applySelection]
  );

  const petButton = (
    <button
      type="button"
      id="chat-pet"
      className={isPlaceholder ? "pet-placeholder" : undefined}
      aria-label="为角色宠物选表情"
      title={activeExpression?.title ? `${activeExpression.title} · 换个表情` : "换个表情"}
      hidden={petHidden}
      onClick={() => setPickerOpen(true)}
    >
      <img
        id="chat-agent-avatar"
        alt=""
        draggable={false}
        hidden={imageHidden}
        src={imageHidden || !resolvedUrl ? undefined : resolvedUrl}
        onError={() => {
          if (resolvedUrl) setFailedSrc(resolvedUrl);
        }}
      />
      {dynamicAllowed && pack && localForm && readFrame && (
        <LocalPetCanvas
          pack={pack}
          form={localForm}
          readFrame={readFrame}
          visible={animated}
          onStatus={onCanvasStatus}
        />
      )}
    </button>
  );

  const hideFloat = petHidden || Boolean(callDialogOpen && petSlotEl);

  return (
    <>
      <div className={`chat-pet-float ${styles.petFloat}`} hidden={hideFloat}>
        {!(callDialogOpen && petSlotEl) && petButton}
        {!petHidden && localPack?.controls(packageStatus, animated ? wardrobeNotice : undefined)}
      </div>
      {callDialogOpen && petSlotEl ? createPortal(petButton, petSlotEl) : null}
      <MemePickerModal
        open={pickerOpen && Boolean(character)}
        selectedAssetId={activeExpression?.asset_id}
        title="宠物表情"
        showSources
        resetLabel="恢复默认形象"
        description="选择会保存到当前角色，在其他设备打开对话也会使用。"
        loadItems={loadPetItems}
        previewUrl={previewUrl}
        accept={acceptAsset}
        emptyText="当前角色没有符合条件的宠物图片。"
        onSelect={handleSelect}
        onClose={() => setPickerOpen(false)}
      />
    </>
  );
}
