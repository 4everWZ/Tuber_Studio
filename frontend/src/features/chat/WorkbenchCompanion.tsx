import { useCallback, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { apiGet } from "@/shared/api/client";
import { DAFEIYU_PET_CHARACTER_ID } from "@/shared/avatar/dafeiyuPet";
import { useAppSession } from "@/shared/hooks/useAppSession";
import { characterDisplayStore } from "@/shared/hooks/useCharacterDisplay";
import { CONTROL_SYNC_EVENT, type ControlSyncEventDetail } from "@/shared/ui/SessionOverrideBanner";
import { ChatPetFloat } from "./ChatPetFloat";
import { isCompletedChatDelivery } from "./chatDelivery";
import { CompanionContext, type ChatEventListener, type CompanionContextValue } from "./CompanionContext";
import { LocalPetPackage, type LocalPetPackageState } from "./LocalPetPackage";
import type { PetFrame } from "./LocalPetCanvas";
import { IncomingCallBanner } from "./call/IncomingCallBanner";
import { PrivateCallSurface } from "./call/PrivateCallSurface";
import { PRIVATE_SPEECH_RMS_THRESHOLD } from "./call/PrivatePlayback";
import { useIncomingCalls } from "./call/useIncomingCalls";
import { usePrivateCallSession } from "./call/usePrivateCallSession";
import { usePetWardrobe } from "./usePetWardrobe";
import { useWorkbenchChatEvents } from "./useWorkbenchChatEvents";
import styles from "./Companion.module.css";
import type { ChatHistoryResponse, PetCharacterInfo } from "./types";

interface ChatIdentity {
  character: PetCharacterInfo | null;
  owner: string | null;
  latestTurnRequestId?: string;
}

function CompanionPet({
  character, local, readFrame, revision, portraitActive,
}: {
  character: PetCharacterInfo;
  local: LocalPetPackageState;
  readFrame: () => PetFrame;
  revision: number;
  portraitActive: boolean;
}) {
  const wardrobe = usePetWardrobe(character.character_id, Boolean(local.pack), revision);
  return (
    <ChatPetFloat
      character={character}
      localPack={local}
      localForm={portraitActive ? null : wardrobe?.skin?.form}
      wardrobeNotice={wardrobe?.skin?.notice}
      wardrobePending={wardrobe?.pending}
      wardrobeMismatch={Boolean(wardrobe && !wardrobe.pending && !wardrobe.skin)}
      readFrame={readFrame}
    />
  );
}

export function WorkbenchCompanion({ children, chatVisible, routeKey = "", accountSignal = "" }: {
  children: ReactNode;
  chatVisible: boolean;
  routeKey?: string;
  accountSignal?: string;
}) {
  const { status, onUnauthorized, refreshStatus } = useAppSession();
  const [identity, setIdentity] = useState<ChatIdentity | null>(null);
  const [audioSlot, setAudioSlot] = useState<HTMLDivElement | null>(null);
  const [chatSlot, setChatSlot] = useState<HTMLDivElement | null>(null);
  const [dockSlot, setDockSlot] = useState<HTMLDivElement | null>(null);
  const [revision, setRevision] = useState(0);
  const [petHost] = useState(() => {
    const node = document.createElement("div");
    node.className = styles.petHost;
    return node;
  });
  const listeners = useRef(new Set<ChatEventListener>());
  const reconciliation = useRef<AbortController | null>(null);
  const previousAccountSignal = useRef(accountSignal);
  const successUntil = useRef(0);
  const chatActivity = useRef<"idle" | "thinking" | "working">("idle");
  const characterId = status?.character?.id;
  const characterVersion = status?.character?.version;

  const publishHistory = useCallback((history: ChatHistoryResponse) => {
    const id = history.character_id || history.character;
    setIdentity({
      character: id ? {
        character_id: id,
        character_version: history.character_version,
        avatar: history.avatar,
        avatar_still: history.avatar_still,
        pet: history.pet,
      } : null,
      owner: history.character_id && history.account_id ? history.account_id : null,
      latestTurnRequestId: history.turns?.at(-1)?.request_id,
    });
  }, []);
  const publishLatestTurn = useCallback((requestId: string) => {
    setIdentity((current) => current && current.latestTurnRequestId !== requestId
      ? { ...current, latestTurnRequestId: requestId } : current);
  }, []);
  const markChatSuccess = useCallback((turn: unknown) => {
    if (isCompletedChatDelivery(turn)) successUntil.current = performance.now() + 1700;
  }, []);
  const refreshIdentity = useCallback(() => {
    reconciliation.current?.abort();
    const controller = new AbortController();
    reconciliation.current = controller;
    void apiGet<"/api/v1/agent/chat", ChatHistoryResponse>("/api/v1/agent/chat", {
      query: { limit: 1 }, signal: controller.signal,
    }).then((result) => {
      if (!controller.signal.aborted) publishHistory(result);
    }).catch(() => {});
  }, [publishHistory]);

  const chatVisibleRef = useRef(chatVisible);
  useLayoutEffect(() => {
    chatVisibleRef.current = chatVisible;
  }, [chatVisible]);
  const subscribe = useCallback((listener: ChatEventListener) => {
    listeners.current.add(listener);
    return () => { listeners.current.delete(listener); };
  }, []);
  const handleStream = useCallback<ChatEventListener>((event, data) => {
    if (event === "ready" || event === "control_updated") {
      if (!chatVisibleRef.current) refreshIdentity();
    }
    if (event === "ready") {
      setRevision((value) => value + 1);
      void characterDisplayStore.refresh().catch(() => {});
      void refreshStatus().catch(() => {});
    }
    if (event === "delivery") {
      markChatSuccess(data);
      if (!chatVisibleRef.current) refreshIdentity();
    }
    for (const listener of listeners.current) listener(event, data);
  }, [markChatSuccess, refreshIdentity, refreshStatus]);
  useWorkbenchChatEvents(onUnauthorized, handleStream);

  useEffect(() => {
    if (!chatVisible) refreshIdentity();
    return () => reconciliation.current?.abort();
  }, [chatVisible, characterId, characterVersion, refreshIdentity, routeKey]);

  useEffect(() => {
    const previous = previousAccountSignal.current;
    previousAccountSignal.current = accountSignal;
    if (previous && accountSignal && previous !== accountSignal) refreshIdentity();
  }, [accountSignal, refreshIdentity]);

  useEffect(() => {
    const onChatChanged = () => {
      if (!chatVisibleRef.current) refreshIdentity();
    };
    const onCharacterChanged = () => {
      reconciliation.current?.abort();
      setIdentity(null);
      successUntil.current = 0;
      void refreshStatus().catch(() => {});
      if (chatVisibleRef.current) {
        for (const listener of listeners.current) listener("ready", null);
      } else {
        refreshIdentity();
      }
    };
    const onControl = (event: Event) => {
      const { domain, domains } = (event as CustomEvent<ControlSyncEventDetail>).detail ?? {};
      if ((!domain && !domains?.length) || domain === "persona" || domains?.includes("persona")) {
        void characterDisplayStore.refresh().catch(() => {});
      }
    };
    const onVisible = () => {
      if (!document.hidden && !chatVisibleRef.current) {
        refreshIdentity();
        void characterDisplayStore.refresh().catch(() => {});
      }
    };
    document.addEventListener("studio-character-change", onCharacterChanged);
    document.addEventListener("operator-chat-changed", onChatChanged);
    document.addEventListener("visibilitychange", onVisible);
    window.addEventListener(CONTROL_SYNC_EVENT, onControl);
    return () => {
      document.removeEventListener("studio-character-change", onCharacterChanged);
      document.removeEventListener("operator-chat-changed", onChatChanged);
      document.removeEventListener("visibilitychange", onVisible);
      window.removeEventListener(CONTROL_SYNC_EVENT, onControl);
    };
  }, [refreshIdentity, refreshStatus]);

  const candidate = identity?.character;
  const character = candidate && (!characterId || candidate.character_id === characterId) &&
    (characterVersion == null || candidate.character_version == null ||
      String(candidate.character_version) === String(characterVersion)) ? candidate : null;
  const owner = character ? identity?.owner ?? null : null;
  const notifyChatChanged = useCallback(() => {
    document.dispatchEvent(new Event("operator-chat-changed"));
  }, []);
  const characterKey = JSON.stringify([owner, character?.character_id, character?.character_version]);
  const call = usePrivateCallSession({
    active: Boolean(character),
    characterKey,
    latestTurnRequestId: character ? identity?.latestTurnRequestId : undefined,
    onChatChanged: notifyChatChanged,
  });
  const incoming = useIncomingCalls({
    active: Boolean(character),
    characterKey,
    onUnauthorized,
  });
  const handleAcceptIncoming = useCallback(async (record: { call_id: string }) => {
    const answered = await incoming.acceptRinging(record.call_id);
    if (answered) {
      call.answerIncomingCall(answered);
    }
  }, [call, incoming]);
  const handleRejectIncoming = useCallback((record: { call_id: string }) => {
    void incoming.rejectRinging(record.call_id);
  }, [incoming]);
  const setChatActivity = useCallback<CompanionContextValue["setChatActivity"]>((activity) => {
    chatActivity.current = activity;
  }, []);

  const callActivity = useRef<PetFrame["activity"]>("idle");
  useLayoutEffect(() => {
    callActivity.current = call.workSending ? "working" : call.callReady && !call.muted ? "listening"
      : call.inCall && !call.callReady ? "thinking" : "idle";
  }, [call.callReady, call.inCall, call.muted, call.workSending]);
  const readSpeech = call.readSpeech;
  const readFrame = useCallback((): PetFrame => {
    const rms = readSpeech();
    const speech = rms > PRIVATE_SPEECH_RMS_THRESHOLD ? Math.min(1, rms * 5) : 0;
    if (speech) return { speech, activity: "speaking" };
    if (chatActivity.current !== "idle") return { speech, activity: chatActivity.current };
    if (performance.now() < successUntil.current) return { speech, activity: "success" };
    return { speech, activity: callActivity.current };
  }, [readSpeech]);

  const destination = (call.dialogOpen && audioSlot) || (chatVisible && chatSlot) || dockSlot;
  useLayoutEffect(() => {
    destination?.appendChild(petHost);
  }, [destination, petHost]);
  useLayoutEffect(() => () => petHost.remove(), [petHost]);

  return (
    <CompanionContext.Provider value={{
      character, callAvailable: call.available, openCall: call.openDialog,
      setChatSlot, publishHistory, publishLatestTurn, markChatSuccess, subscribe, setChatActivity,
    }}>
      {children}
      <aside className={styles.companionDock} aria-label="工作台宠物与通话" hidden={chatVisible && !call.minimized}>
        <div ref={setDockSlot} />
        {call.minimized ? (
          <div className={styles.callDockActions}>
            <span role="status">{call.statusText}</span>
            <button type="button" onClick={call.openDialog}>恢复通话窗口</button>
            {call.showMute && <button type="button" onClick={call.toggleMute}>{call.muted ? "取消静音" : "静音"}</button>}
            <button type="button" onClick={call.endOrCloseDialog}>{call.inCall ? "挂断" : "关闭通话"}</button>
          </div>
        ) : !chatVisible && call.available && (
          <button type="button" onClick={call.openDialog}>私有语音通话</button>
        )}
      </aside>
      {incoming.ringing && !call.inCall && (
        <IncomingCallBanner
          call={incoming.ringing}
          characterName={call.availability?.character || status?.character?.name || undefined}
          remainingSeconds={incoming.remainingSeconds}
          busyAction={incoming.busyAction}
          errorText={incoming.errorText}
          onAccept={(record) => void handleAcceptIncoming(record)}
          onReject={handleRejectIncoming}
        />
      )}
      <PrivateCallSurface callSession={call} setPetSlotEl={setAudioSlot} />
      {createPortal(
        character?.character_id === DAFEIYU_PET_CHARACTER_ID ? (
          <LocalPetPackage key={owner ?? ""} account={owner}>
            {(local) => (
              <CompanionPet
                character={character}
                local={local}
                readFrame={readFrame}
                revision={revision}
                portraitActive={call.portraitActive && call.dialogOpen}
              />
            )}
          </LocalPetPackage>
        ) : <ChatPetFloat character={character} />,
        petHost,
      )}
    </CompanionContext.Provider>
  );
}
