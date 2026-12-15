import type React from "react";
import type { SceneTemplateProps } from "../types";
import { ArchitectureFlow } from "./ArchitectureFlow";
import { ChapterBumper } from "./ChapterBumper";
import { ChartCompare } from "./ChartCompare";
import { CodeWalkthrough } from "./CodeWalkthrough";
import { KineticStatement } from "./KineticStatement";
import { MemeCutaway } from "./MemeCutaway";
import { QuoteSpotlight } from "./QuoteSpotlight";
import { SocialThreadCard } from "./SocialThreadCard";
import { TimelineSummary } from "./TimelineSummary";
import { TitleCard } from "./TitleCard";
import { UIShowcase } from "./UIShowcase";
import { UpdateSpotlight } from "./UpdateSpotlight";

export const TEMPLATE_REGISTRY: Record<string, React.FC<SceneTemplateProps>> = {
  TitleCard,
  CodeWalkthrough,
  ChartCompare,
  MemeCutaway,
  QuoteSpotlight,
  TimelineSummary,
  ChapterBumper,
  ArchitectureFlow,
  UIShowcase,
  KineticStatement,
  SocialThreadCard,
  UpdateSpotlight,
};

export function getTemplateComponent(id: string | undefined): React.FC<SceneTemplateProps> {
  if (id && Object.prototype.hasOwnProperty.call(TEMPLATE_REGISTRY, id)) {
    return TEMPLATE_REGISTRY[id];
  }
  return QuoteSpotlight;
}
