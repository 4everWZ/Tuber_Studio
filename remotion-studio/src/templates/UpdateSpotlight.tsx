import React from "react";
import { Img, interpolate, spring, staticFile, useCurrentFrame, useVideoConfig } from "remotion";
import { getAvatarRightClearance, getThemePalette } from "../theme";
import {
  CJK_FONT_STACK,
  MONO_FONT_STACK,
  type BeforeAfterItem,
  type SceneTemplateProps,
} from "../types";
import { getRevealStep } from "../utils/beatSync";

export const UpdateSpotlight: React.FC<SceneTemplateProps> = ({
  scene,
  activeCue,
  sceneCues = [],
  activeLineIndex = 0,
  avatarLayout = "compact",
  includeAvatar = true,
}) => {
  const frame = useCurrentFrame();
  const { fps, width, height } = useVideoConfig();
  const isVertical = height > width;
  const palette = getThemePalette(scene.theme);
  const vp = scene.visual_props || {};

  const rawPairs = vp.before_after ?? [];
  const pairs: BeforeAfterItem[] =
    rawPairs.length > 0
      ? rawPairs
      : [
          {
            label: "迭代变化",
            before: vp.bullets?.[0] || "旧版本行为与手动流程",
            after: vp.bullets?.[1] || vp.subtitle || scene.heading,
            delta: vp.stat_callout || undefined,
          },
        ];

  const spotlightPoints = (vp.spotlight_points && vp.spotlight_points.length > 0
    ? vp.spotlight_points
    : vp.bullets ?? []
  ).slice(0, 4);

  const revealStep = getRevealStep(
    activeCue,
    activeLineIndex,
    Math.max(1, pairs.length),
    frame,
    scene.duration_frames,
    sceneCues.length
  );

  const effectiveLayout = includeAvatar ? avatarLayout : "hidden";
  const rightClearance = isVertical ? 36 : getAvatarRightClearance(effectiveLayout);
  const paddingBottom = isVertical ? (effectiveLayout === "hidden" ? 190 : 284) : 128;

  const headerEnter = spring({ frame, fps, config: { damping: 16, stiffness: 125 } });

  return (
    <div
      style={{
        flex: 1,
        minHeight: 0,
        display: "flex",
        flexDirection: "column",
        justifyContent: "center",
        gap: isVertical ? 16 : 16,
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
            backgroundColor: palette.secondarySoft,
            border: `1px solid ${palette.borderStrong}`,
            fontSize: isVertical ? 15 : 14,
            fontWeight: 800,
            color: palette.pillText,
            letterSpacing: 0.8,
            marginBottom: 8,
          }}
        >
          <span>✨ UPDATE SPOTLIGHT · 迭代对比</span>
          {vp.stat_callout ? (
            <span style={{ fontFamily: MONO_FONT_STACK, color: palette.highlight, fontWeight: 900 }}>
              · {vp.stat_callout}
            </span>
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
        {vp.subtitle ? (
          <div style={{ fontSize: isVertical ? 22 : 21, fontWeight: 600, color: palette.inkSoft, marginTop: 4 }}>
            {vp.subtitle}
          </div>
        ) : null}
      </div>

      <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
        {pairs.slice(0, 3).map((pair, idx) => {
          const isCurrent = idx === revealStep;
          const cardEnter = spring({
            frame: Math.max(0, frame - idx * 5),
            fps,
            config: { damping: 16, stiffness: 140 },
          });
          return (
            <div
              key={`${pair.label || idx}-${idx}`}
              style={{
                borderRadius: 20,
                padding: isVertical ? "16px 18px" : "18px 24px",
                backgroundColor: isCurrent ? palette.surfaceElevated : palette.surface,
                border: `1.5px solid ${isCurrent ? palette.accent : palette.border}`,
                boxShadow: isCurrent ? `0 12px 30px ${palette.accent}22` : palette.cardShadow,
                backdropFilter: "blur(10px)",
                display: "flex",
                flexDirection: "column",
                gap: 10,
                opacity: cardEnter,
                transform: `translateY(${interpolate(cardEnter, [0, 1], [14, 0]).toFixed(1)}px)`,
              }}
            >
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 10 }}>
                <span style={{ fontSize: 17, fontWeight: 800, color: palette.accent }}>
                  {pair.label || `变化项 #${idx + 1}`}
                </span>
                {pair.delta ? (
                  <span
                    style={{
                      fontFamily: MONO_FONT_STACK,
                      padding: "2px 12px",
                      borderRadius: 999,
                      backgroundColor: palette.highlightSoft,
                      border: `1px solid ${palette.highlight}`,
                      fontSize: 14,
                      fontWeight: 800,
                      color: palette.ink,
                    }}
                  >
                    {pair.delta}
                  </span>
                ) : null}
              </div>

              <div
                style={{
                  display: "grid",
                  gridTemplateColumns: isVertical ? "1fr" : "1fr auto 1fr",
                  gap: isVertical ? 10 : 16,
                  alignItems: "center",
                }}
              >
                <div
                  style={{
                    padding: "12px 16px",
                    borderRadius: 14,
                    backgroundColor: palette.dangerSoft,
                    border: `1px solid ${palette.danger}55`,
                  }}
                >
                  <div style={{ fontSize: 12, fontWeight: 800, color: palette.danger, marginBottom: 4 }}>
                    BEFORE · 调整前
                  </div>
                  <div style={{ fontSize: isVertical ? 22 : 20, fontWeight: 600, color: palette.inkSoft, lineHeight: 1.4 }}>
                    {pair.before}
                  </div>
                </div>

                {!isVertical ? (
                  <div style={{ fontSize: 26, fontWeight: 900, color: palette.secondary }}>→</div>
                ) : null}

                <div
                  style={{
                    padding: "12px 16px",
                    borderRadius: 14,
                    backgroundColor: palette.secondarySoft,
                    border: `1.5px solid ${palette.secondary}`,
                  }}
                >
                  <div style={{ fontSize: 12, fontWeight: 800, color: palette.secondary, marginBottom: 4 }}>
                    NOW · 当前版本
                  </div>
                  <div style={{ fontSize: isVertical ? 22 : 20, fontWeight: 800, color: palette.ink, lineHeight: 1.4 }}>
                    {pair.after}
                  </div>
                </div>
              </div>
            </div>
          );
        })}
      </div>

      {vp.uploaded_image_file ? (
        <div
          style={{
            borderRadius: 18,
            padding: 8,
            backgroundColor: palette.surface,
            border: `1px solid ${palette.border}`,
            boxShadow: palette.cardShadow,
            display: "flex",
            justifyContent: "center",
            alignItems: "center",
            maxHeight: isVertical ? 280 : 210,
            overflow: "hidden",
          }}
        >
          <Img
            src={staticFile(vp.uploaded_image_file)}
            alt={scene.heading}
            style={{ width: "100%", maxHeight: isVertical ? 260 : 190, objectFit: "contain", borderRadius: 10 }}
          />
        </div>
      ) : null}

      {spotlightPoints.length > 0 ? (
        <div style={{ display: "flex", flexWrap: "wrap", gap: 10 }}>
          {spotlightPoints.map((pt, idx) => (
            <div
              key={`${pt}-${idx}`}
              style={{
                padding: "8px 16px",
                borderRadius: 12,
                backgroundColor: palette.surfaceElevated,
                border: `1px solid ${palette.borderStrong}`,
                fontSize: isVertical ? 19 : 18,
                fontWeight: 700,
                color: palette.ink,
              }}
            >
              <span style={{ color: palette.secondary, marginRight: 8 }}>✦</span>
              {pt}
            </div>
          ))}
        </div>
      ) : null}

      {vp.citation_label ? (
        <div style={{ fontSize: 15, fontWeight: 700, color: palette.muted, textAlign: "right" }}>
          📎 {vp.citation_label}
        </div>
      ) : null}
    </div>
  );
};
