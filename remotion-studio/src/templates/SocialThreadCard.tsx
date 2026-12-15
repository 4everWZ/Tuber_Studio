import React from "react";
import { Img, interpolate, spring, staticFile, useCurrentFrame, useVideoConfig } from "remotion";
import { getAvatarRightClearance, getThemePalette } from "../theme";
import {
  CJK_FONT_STACK,
  MONO_FONT_STACK,
  type SceneTemplateProps,
  type SocialThreadItem,
} from "../types";
import { getRevealStep } from "../utils/beatSync";

const ROLE_BADGE: Record<string, { label: string; tone: "accent" | "secondary" | "highlight" }> = {
  comment: { label: "原楼发言", tone: "accent" },
  reply: { label: "楼内接梗", tone: "secondary" },
  quote: { label: "精选摘录", tone: "highlight" },
};

export const SocialThreadCard: React.FC<SceneTemplateProps> = ({
  scene,
  activeCue,
  sceneCues = [],
  activeLineIndex = 0,
  avatarLayout = "corner_float",
  includeAvatar = true,
}) => {
  const frame = useCurrentFrame();
  const { fps, width, height } = useVideoConfig();
  const isVertical = height > width;
  const palette = getThemePalette(scene.theme);
  const vp = scene.visual_props || {};

  const rawThreads = vp.thread_items ?? [];
  const fallbackItems: SocialThreadItem[] =
    rawThreads.length > 0
      ? rawThreads
      : [
          {
            author: vp.citation_label || "公开评论区",
            content: vp.subtitle || scene.heading,
            role: "comment",
          },
          ...(vp.bullets ?? []).slice(0, 3).map((b, idx) => ({
            author: idx % 2 === 0 ? "互动回应" : "补充视角",
            content: b,
            role: (idx % 2 === 0 ? "reply" : "quote") as "reply" | "quote",
          })),
        ];

  const items = fallbackItems.slice(0, isVertical ? 4 : 4);
  const revealStep = getRevealStep(
    activeCue,
    activeLineIndex,
    Math.max(1, items.length),
    frame,
    scene.duration_frames,
    sceneCues.length
  );

  const effectiveLayout = includeAvatar ? avatarLayout : "hidden";
  const rightClearance = isVertical ? 36 : getAvatarRightClearance(effectiveLayout);
  const paddingBottom = isVertical ? (effectiveLayout === "hidden" ? 190 : 284) : 128;

  const headerEnter = spring({ frame, fps, config: { damping: 16, stiffness: 130 } });

  return (
    <div
      style={{
        flex: 1,
        minHeight: 0,
        display: "flex",
        flexDirection: "column",
        justifyContent: "center",
        gap: isVertical ? 18 : 16,
        padding: isVertical
          ? `28px ${rightClearance}px ${paddingBottom}px 36px`
          : `18px ${rightClearance}px 128px 48px`,
        fontFamily: CJK_FONT_STACK,
      }}
    >
      <div
        style={{
          opacity: headerEnter,
          transform: `translateY(${interpolate(headerEnter, [0, 1], [14, 0]).toFixed(1)}px)`,
        }}
      >
        <div
          style={{
            display: "inline-flex",
            alignItems: "center",
            gap: 8,
            padding: "4px 14px",
            borderRadius: 999,
            backgroundColor: palette.accentSoft,
            border: `1px solid ${palette.borderStrong}`,
            fontSize: isVertical ? 15 : 14,
            fontWeight: 800,
            color: palette.pillText,
            letterSpacing: 0.8,
            marginBottom: 8,
          }}
        >
          <span>💬 SOCIAL THREAD · 评论区现场</span>
          {vp.citation_label ? (
            <span style={{ color: palette.inkSoft, fontWeight: 700 }}>· {vp.citation_label}</span>
          ) : null}
        </div>
        <div
          style={{
            fontSize: isVertical ? 40 : 42,
            fontWeight: 900,
            color: palette.ink,
            lineHeight: 1.18,
          }}
        >
          {scene.heading}
        </div>
      </div>

      <div
        style={{
          display: "flex",
          flexDirection: isVertical ? "column" : vp.uploaded_image_file ? "row" : "column",
          gap: isVertical ? 16 : 20,
          minHeight: 0,
          alignItems: "stretch",
        }}
      >
        <div
          style={{
            flex: 1,
            display: "flex",
            flexDirection: "column",
            gap: isVertical ? 14 : 12,
          }}
        >
          {items.map((item, idx) => {
            const isReply = item.role === "reply";
            const unlocked = idx <= revealStep;
            const isCurrent = idx === revealStep;
            const badge = ROLE_BADGE[item.role || "comment"] ?? ROLE_BADGE.comment;
            const badgeColor =
              badge.tone === "secondary"
                ? palette.secondary
                : badge.tone === "highlight"
                  ? palette.highlight
                  : palette.accent;
            const cardSpring = spring({
              frame: Math.max(0, frame - idx * 5),
              fps,
              config: { damping: 16, stiffness: 145 },
            });
            const targetOpacity = isCurrent
              ? 1
              : unlocked
                ? palette.isDark
                  ? 0.84
                  : 0.9
                : palette.isDark
                  ? 0.56
                  : 0.72;

            return (
              <div
                key={`${item.author}-${idx}`}
                style={{
                  marginLeft: isReply ? (isVertical ? 28 : 42) : 0,
                  borderRadius: 20,
                  padding: isVertical ? "18px 22px" : "16px 24px",
                  backgroundColor: isCurrent ? palette.surfaceElevated : palette.surface,
                  border: `1.5px solid ${isCurrent ? badgeColor : palette.border}`,
                  borderLeft: `5px solid ${badgeColor}`,
                  boxShadow: isCurrent ? `0 12px 30px ${badgeColor}24` : palette.cardShadow,
                  backdropFilter: "blur(10px)",
                  opacity: interpolate(cardSpring, [0, 1], [0, targetOpacity]),
                  transform: `translateY(${interpolate(cardSpring, [0, 1], [14, 0]).toFixed(1)}px) scale(${isCurrent ? 1.015 : 1})`,
                }}
              >
                <div
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 12,
                    marginBottom: 8,
                    flexWrap: "wrap",
                  }}
                >
                  <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
                    <div
                      style={{
                        width: 32,
                        height: 32,
                        borderRadius: "50%",
                        backgroundColor: `${badgeColor}26`,
                        border: `1px solid ${badgeColor}`,
                        color: palette.ink,
                        fontSize: 15,
                        fontWeight: 900,
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "center",
                      }}
                    >
                      {Array.from(item.author || "U")[0]}
                    </div>
                    <span style={{ fontSize: isVertical ? 20 : 19, fontWeight: 800, color: palette.ink }}>
                      {item.author}
                    </span>
                    {item.handle ? (
                      <span
                        style={{
                          fontFamily: MONO_FONT_STACK,
                          fontSize: 14,
                          color: palette.muted,
                          fontWeight: 600,
                        }}
                      >
                        {item.handle}
                      </span>
                    ) : null}
                  </div>
                  <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                    <span
                      style={{
                        padding: "2px 10px",
                        borderRadius: 999,
                        backgroundColor: `${badgeColor}20`,
                        border: `1px solid ${badgeColor}`,
                        fontSize: 12,
                        fontWeight: 800,
                        color: palette.ink,
                      }}
                    >
                      {badge.label}
                    </span>
                    {item.timestamp ? (
                      <span style={{ fontFamily: MONO_FONT_STACK, fontSize: 13, color: palette.muted }}>
                        {item.timestamp}
                      </span>
                    ) : null}
                    {typeof item.likes === "number" && item.likes > 0 ? (
                      <span style={{ fontFamily: MONO_FONT_STACK, fontSize: 13, color: palette.highlight, fontWeight: 700 }}>
                        👍 {item.likes}
                      </span>
                    ) : null}
                  </div>
                </div>
                <div
                  style={{
                    fontSize: isVertical ? 25 : 23,
                    lineHeight: 1.45,
                    fontWeight: isCurrent ? 800 : 600,
                    color: isCurrent ? palette.ink : palette.inkSoft,
                    wordBreak: "break-word",
                  }}
                >
                  {item.content}
                </div>
              </div>
            );
          })}
        </div>

        {vp.uploaded_image_file ? (
          <div
            style={{
              width: isVertical ? "100%" : 340,
              maxHeight: isVertical ? 320 : undefined,
              flexShrink: 0,
              borderRadius: 20,
              padding: 10,
              backgroundColor: palette.surface,
              border: `1.5px solid ${palette.border}`,
              boxShadow: palette.cardShadow,
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              overflow: "hidden",
            }}
          >
            <Img
              src={staticFile(vp.uploaded_image_file)}
              alt={scene.heading}
              style={{
                width: "100%",
                height: "100%",
                maxHeight: isVertical ? 296 : 380,
                objectFit: "contain",
                borderRadius: 12,
              }}
            />
          </div>
        ) : null}
      </div>
    </div>
  );
};
