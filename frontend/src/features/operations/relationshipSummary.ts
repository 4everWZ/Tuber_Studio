import type { CommentRelationship } from "./types";

/**
 * Format discrete relationship state (`stage`, `tier`, `verified_sessions`,
 * `verified_beliefs`, `strategy_hint`) for operations UI summaries.
 * Returns an empty string when no discrete relationship fields are present.
 */
export function formatRelationshipSummary(
  relationship: CommentRelationship | null | undefined
): string {
  if (!relationship) return "";

  const stage = typeof relationship.stage === "string" ? relationship.stage.trim() : "";
  const tier = typeof relationship.tier === "string" ? relationship.tier.trim() : "";
  const stageTier = stage && tier ? `${stage} (${tier})` : stage || tier;

  const parts: string[] = [];
  if (stageTier) {
    parts.push(stageTier);
  }
  if (
    typeof relationship.verified_sessions === "number" &&
    Number.isFinite(relationship.verified_sessions)
  ) {
    parts.push(`已核实会话 ${relationship.verified_sessions} 次`);
  }
  if (Array.isArray(relationship.verified_beliefs) && relationship.verified_beliefs.length > 0) {
    parts.push(`已核实认知 ${relationship.verified_beliefs.length} 条`);
  }
  const strategyHint =
    typeof relationship.strategy_hint === "string" ? relationship.strategy_hint.trim() : "";
  if (strategyHint) {
    parts.push(`策略：${strategyHint}`);
  }

  return parts.join(" · ");
}
