import type { ChatTurn } from "./types";

export function isCompletedChatDelivery(data: unknown): boolean {
  if (!data || typeof data !== "object" || !("request_id" in data) ||
      typeof data.request_id !== "string" || !data.request_id) return false;
  const turn = data as ChatTurn;
  if (turn.stopped) return false;
  const cardStatus = turn.card?.data?.status;
  if (turn.task_delivery) {
    return turn.task_delivery.status === "completed" &&
      (cardStatus == null || cardStatus === "completed");
  }
  return cardStatus === "completed";
}
