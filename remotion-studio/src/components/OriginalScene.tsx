import React from "react";
import { AbsoluteFill, OffthreadVideo, staticFile, useCurrentFrame, useVideoConfig } from "remotion";
import { CJK_FONT_STACK, type OriginalCut } from "../types";

// Sequence provides a cut-local clock. Original sound is already in the master track.
export const OriginalScene: React.FC<{ cut: OriginalCut }> = ({ cut }) => {
  const frame = useCurrentFrame();
  const { fps, width } = useVideoConfig();
  const ms = (frame * 1000) / fps;
  const comments = cut.events.filter(
    (event) => event.kind === "barrage" && event.at_ms <= ms && ms - event.at_ms < 3000
  ).slice(-3);
  return (
    <AbsoluteFill style={{ background: "#080d1a" }}>
      <OffthreadVideo
        muted
        src={staticFile(cut.video_file)}
        style={{ width: "100%", height: "100%", objectFit: "contain" }}
      />
      <div style={{
        position: "absolute", top: "6%", right: "5%", display: "flex",
        flexDirection: "column", alignItems: "flex-end", gap: 10, maxWidth: "68%",
      }}>
        {comments.map((comment, index) => (
          <div key={index} style={{
            color: "#fff", font: "600 " + Math.round(width / 47) + "px " + CJK_FONT_STACK,
            background: "rgba(10, 18, 32, .8)", borderLeft: "4px solid #48e4cb",
            padding: "10px 18px", borderRadius: 6, maxWidth: "100%", overflowWrap: "anywhere",
            opacity: Math.min(1, (3000 + comment.at_ms - ms) / 250),
          }}>
            {comment.text}
          </div>
        ))}
      </div>
    </AbsoluteFill>
  );
};
