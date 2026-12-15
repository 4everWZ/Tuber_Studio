import { createContext, useContext } from "react";
import type { ChatHistoryResponse, PetCharacterInfo } from "./types";

export type ChatEventListener = (event: string, data: unknown) => void;

export interface CompanionContextValue {
  character: PetCharacterInfo | null;
  callAvailable: boolean;
  openCall: () => void;
  setChatSlot: (slot: HTMLDivElement | null) => void;
  publishHistory: (history: ChatHistoryResponse) => void;
  publishLatestTurn: (requestId: string) => void;
  markChatSuccess: (turn: unknown) => void;
  subscribe: (listener: ChatEventListener) => () => void;
  setChatActivity: (activity: "idle" | "thinking" | "working") => void;
}

export const CompanionContext = createContext<CompanionContextValue | null>(null);

export function useCompanion() {
  return useContext(CompanionContext);
}
