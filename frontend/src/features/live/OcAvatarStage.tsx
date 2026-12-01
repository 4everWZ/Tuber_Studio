import { useEffect, useRef, useState } from "react";
import { studioPath } from "@/shared/api/client";
import type { OcAvatarManifest } from "./types";

export interface OcAvatarStageProps {
  manifest: OcAvatarManifest;
  mouthSample: number;
  characterName: string;
  reducedMotion: boolean;
  className?: string;
  onError?: (failedUrl: string) => void;
}

export function OcAvatarStage({
  manifest,
  mouthSample,
  characterName,
  reducedMotion,
  className,
  onError,
}: OcAvatarStageProps) {
  const [blinking, setBlinking] = useState(false);
  const preloadCacheRef = useRef<HTMLImageElement[]>([]);

  const idleSrc = manifest.idle_url ? studioPath(manifest.idle_url) : "";
  const talkingSrc = manifest.talking_url ? studioPath(manifest.talking_url) : "";
  const blinkSrc = manifest.blink_url ? studioPath(manifest.blink_url) : "";

  useEffect(() => {
    if (typeof Image === "undefined") return undefined;
    const preloads: HTMLImageElement[] = [];
    for (const url of [idleSrc, talkingSrc, blinkSrc]) {
      if (url) {
        const preload = new Image();
        preload.src = url;
        preloads.push(preload);
      }
    }
    preloadCacheRef.current = preloads;
    return () => {
      preloadCacheRef.current = [];
    };
  }, [idleSrc, talkingSrc, blinkSrc]);

  useEffect(() => {
    if (reducedMotion || !blinkSrc) {
      setBlinking(false);
      return undefined;
    }
    let blinkTimeout: ReturnType<typeof setTimeout> | null = null;
    const interval = setInterval(() => {
      setBlinking(true);
      blinkTimeout = setTimeout(() => {
        setBlinking(false);
      }, 140);
    }, 4000);
    return () => {
      clearInterval(interval);
      if (blinkTimeout) clearTimeout(blinkTimeout);
    };
  }, [reducedMotion, blinkSrc]);

  const isTalking = mouthSample > 0.08 && Boolean(talkingSrc);
  const ocState = isTalking
    ? "talking"
    : blinking && !reducedMotion && Boolean(blinkSrc)
      ? "blink"
      : "idle";
  const src = ocState === "talking" ? talkingSrc : ocState === "blink" ? blinkSrc : idleSrc;

  return (
    <img
      className={className}
      src={src}
      alt={characterName}
      draggable={false}
      data-oc-avatar=""
      data-oc-variant={manifest.variant}
      data-oc-state={ocState}
      onError={() => {
        if (ocState === "idle" || src === idleSrc) {
          onError?.(src);
          return;
        }
        if (ocState === "blink") {
          setBlinking(false);
        }
      }}
    />
  );
}
