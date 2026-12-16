/* global AbortController */
import { speechToViseme } from '../../packages/engine/sprite-manifest.mjs';

const QUAD_INDICES = new Uint16Array([0, 1, 2, 1, 3, 2]);

function disposeImage(image) {
  if (!image) return;
  if (typeof image.removeAttribute === 'function') image.removeAttribute('src');
  else if ('width' in image && typeof image.width === 'number') image.width = 0;
}

function pickKey(record, candidates) {
  if (!record) return null;
  for (const key of candidates) {
    if (key && Object.hasOwn(record, key)) return key;
  }
  const keys = Object.keys(record);
  return keys.length > 0 ? keys[0] : null;
}

function emotionMouth(emotion) {
  if (emotion === 'joy') return 'smile';
  if (emotion === 'fun') return 'cat';
  if (emotion === 'sorrow' || emotion === 'angry') return 'frown';
  if (emotion === 'surprised') return 'surprised';
  return 'closed';
}

function inZone(x, y, [x0, y0, x1, y1]) {
  return x >= x0 && x <= x1 && y >= y0 && y <= y1;
}

function classifyHitZone(x, y, hitZones) {
  if (inZone(x, y, hitZones.head)) return 'pet';
  if (inZone(x, y, hitZones.tail)) return 'tail';
  if (inZone(x, y, hitZones.body)) return 'poke';
  return 'poke';
}

function quadUVs([rx, ry, rw, rh], atlas, mirror) {
  const insetX = Math.min(0.5, rw * 0.25);
  const insetY = Math.min(0.5, rh * 0.25);
  const uMin = (rx + insetX) / atlas.width;
  const uMax = (rx + rw - insetX) / atlas.width;
  const vMin = (ry + insetY) / atlas.height;
  const vMax = (ry + rh - insetY) / atlas.height;
  const uLeft = mirror ? uMax : uMin;
  const uRight = mirror ? uMin : uMax;
  return new Float32Array([uLeft, vMin, uRight, vMin, uLeft, vMax, uRight, vMax]);
}

function frameIndexFor(clip, clipTime) {
  const count = clip.frames.length;
  if (count <= 1) return 0;
  const raw = Math.floor(Math.max(0, clipTime) * clip.fps);
  return clip.loop ? raw % count : Math.min(count - 1, raw);
}

export const spritePetPlugin = {
  id: 'sprite-pet',
  domain: 'rig',
  apiVersion: 1,
  create({ spriteManifest, initialAtlases, loadAtlas, maxCachedAtlases = 3, releaseTexture } = {}) {
    if (!spriteManifest?.clips || !spriteManifest?.atlases) {
      throw new TypeError('sprite-pet plugin requires a valid spriteManifest.');
    }
    const manifest = spriteManifest;
    const defaultClipId = manifest.defaultClip || 'idle';
    const maxCached = Number.isInteger(maxCachedAtlases) && maxCachedAtlases >= 1 ? maxCachedAtlases : 3;

    const pinnedIds = new Set();
    for (const frame of manifest.clips[defaultClipId].frames) pinnedIds.add(frame.atlas);
    if (manifest.face) {
      for (const view of Object.values(manifest.face)) pinnedIds.add(view.atlas);
    }

    const atlasCache = new Map();
    const inflight = new Map();
    const failedAtlases = new Set();
    let disposed = false;

    if (initialAtlases instanceof Map) {
      for (const [id, image] of initialAtlases) atlasCache.set(id, { image });
    } else if (initialAtlases && typeof initialAtlases === 'object') {
      for (const [id, image] of Object.entries(initialAtlases)) atlasCache.set(id, { image });
    }

    function touchAtlas(id) {
      const entry = atlasCache.get(id);
      if (!entry) return null;
      atlasCache.delete(id);
      atlasCache.set(id, entry);
      return entry;
    }

    function evictOverflow(protectedIds = new Set()) {
      for (const [id, entry] of atlasCache) {
        if (atlasCache.size <= maxCached) break;
        if (pinnedIds.has(id) || protectedIds.has(id)) continue;
        atlasCache.delete(id);
        releaseTexture?.(id);
        disposeImage(entry.image);
      }
    }

    function requestAtlas(atlasId) {
      if (disposed || !loadAtlas || atlasCache.has(atlasId) || inflight.has(atlasId) || failedAtlases.has(atlasId)) {
        return;
      }
      const controller = new AbortController();
      inflight.set(atlasId, controller);
      let pending;
      try {
        pending = Promise.resolve(loadAtlas(atlasId, controller.signal));
      } catch (error) {
        pending = Promise.reject(error);
      }
      pending
        .then((image) => {
          inflight.delete(atlasId);
          if (disposed || controller.signal.aborted) {
            disposeImage(image);
            return;
          }
          atlasCache.set(atlasId, { image });
          evictOverflow(new Set([atlasId]));
        })
        .catch(() => {
          inflight.delete(atlasId);
          if (!disposed && !controller.signal.aborted) failedAtlases.add(atlasId);
        });
    }

    function requestClipAtlases(clip) {
      const needed = new Set(clip.frames.map((frame) => frame.atlas));
      if (clip.faceOverlay !== 'none' && clip.faceView && manifest.face?.[clip.faceView]) {
        needed.add(manifest.face[clip.faceView].atlas);
      }
      for (const atlasId of needed) requestAtlas(atlasId);
    }

    for (const pinnedId of pinnedIds) {
      if (!atlasCache.has(pinnedId)) requestAtlas(pinnedId);
    }

    let lastReady = { clipId: defaultClipId, frameIndex: 0 };
    let prevDrawKey = '';

    function buildBodyCommand(clip, frameSpec, atlasId, image, facing, squashX, squashY) {
      const atlas = manifest.atlases[atlasId];
      const [, , rw, rh] = frameSpec.rect;
      const [dx, dy] = frameSpec.offset;
      const mirror = facing === -1 && clip.mirrorable;
      const anchorX = clip.pivot[0] * manifest.designWidth;
      const anchorY = clip.pivot[1] * manifest.designHeight;

      let localLeft = dx;
      let localRight = dx + rw;
      const localTop = dy;
      const localBottom = dy + rh;
      if (mirror) [localLeft, localRight] = [-localRight, -localLeft];

      const x0 = anchorX + localLeft * squashX;
      const x1 = anchorX + localRight * squashX;
      const y0 = anchorY + localTop * squashY;
      const y1 = anchorY + localBottom * squashY;

      return {
        order: 10,
        source: image,
        sourceKey: atlasId,
        maxExtent: 2048,
        uvRegion: [0, 0, 1, 1],
        mesh: {
          positions: new Float32Array([x0, y0, x1, y0, x0, y1, x1, y1]),
          uvs: quadUVs(frameSpec.rect, atlas, mirror),
          indices: QUAD_INDICES,
        },
      };
    }

    function buildFaceCommands(clip, frameSpec, pose, emotion, viseme, facing, squashX, squashY) {
      if (clip.faceOverlay === 'none' || !clip.faceView || !frameSpec.head) return [];
      const faceView = manifest.face?.[clip.faceView];
      if (!faceView) return [];
      const faceEntry = touchAtlas(faceView.atlas);
      if (!faceEntry) return [];

      const faceAtlas = manifest.atlases[faceView.atlas];
      const mirror = facing === -1 && clip.mirrorable;
      const anchorX = clip.pivot[0] * manifest.designWidth;
      const anchorY = clip.pivot[1] * manifest.designHeight;
      const head = frameSpec.head;
      const headDesignX = head.x * manifest.designWidth;
      const headDesignY = head.y * manifest.designHeight;

      const hx = anchorX + (mirror ? -(headDesignX - anchorX) : (headDesignX - anchorX)) * squashX;
      const hy = anchorY + (headDesignY - anchorY) * squashY;
      const hScaleX = head.scale * squashX;
      const hScaleY = head.scale * squashY;
      const hRot = mirror ? -head.rot : head.rot;
      const cosR = Math.cos(hRot);
      const sinR = Math.sin(hRot);

      const [bw, bh] = faceView.baseSize;
      const [ax, ay] = faceView.anchor;
      const normCheck = ax > 0 && ax <= 1 && ay > 0 && ay <= 1 && bw > 2 && bh > 2;
      const normAx = normCheck ? ax : ax / bw;
      const normAy = normCheck ? ay : ay / bh;

      const emitPart = (rect, order, dx = 0, dy = 0) => {
        const [, , rw, rh] = rect;
        let lx0 = -normAx * rw;
        let lx1 = lx0 + rw;
        if (mirror) [lx0, lx1] = [-lx1, -lx0];
        lx0 += dx;
        lx1 += dx;
        const ly0 = -normAy * rh + dy;
        const ly1 = ly0 + rh;

        const xf = (lx, ly) => [
          hx + (lx * cosR - ly * sinR) * hScaleX,
          hy + (lx * sinR + ly * cosR) * hScaleY,
        ];
        const [p0x, p0y] = xf(lx0, ly0);
        const [p1x, p1y] = xf(lx1, ly0);
        const [p2x, p2y] = xf(lx0, ly1);
        const [p3x, p3y] = xf(lx1, ly1);

        return {
          order,
          source: faceEntry.image,
          sourceKey: faceView.atlas,
          maxExtent: 2048,
          uvRegion: [0, 0, 1, 1],
          mesh: {
            positions: new Float32Array([p0x, p0y, p1x, p1y, p2x, p2y, p3x, p3y]),
            uvs: quadUVs(rect, faceAtlas, mirror),
            indices: QUAD_INDICES,
          },
        };
      };

      const commands = [];
      const mouthKey = pickKey(faceView.mouths, [viseme, emotionMouth(emotion), 'closed', 'neutral']);
      if (clip.faceOverlay === 'mouth-only') {
        if (mouthKey) commands.push(emitPart(faceView.mouths[mouthKey], 26));
        return commands;
      }

      const blink = pose.blink ?? 0;
      const eyeKey = blink >= 0.72
        ? pickKey(faceView.eyes, ['closed', 'blink', 'close', emotion, 'open', 'neutral'])
        : blink >= 0.32
          ? pickKey(faceView.eyes, ['half', 'squint', emotion, 'open', 'neutral'])
          : pickKey(faceView.eyes, [emotion, 'open', 'neutral']);
      const eyesClosed = blink >= 0.72 && (eyeKey === 'closed' || eyeKey === 'blink' || eyeKey === 'close');

      if (!eyesClosed && faceView.iris) {
        const gx = (pose.gazeX ?? 0) * faceView.irisRange[0];
        const gy = (pose.gazeY ?? 0) * faceView.irisRange[1];
        commands.push(emitPart(faceView.iris, 20, gx, gy));
      }
      if (eyeKey) commands.push(emitPart(faceView.eyes[eyeKey], 22));
      const browKey = pickKey(faceView.brows, [emotion, 'neutral', 'default']);
      if (browKey) commands.push(emitPart(faceView.brows[browKey], 24));
      if (mouthKey) commands.push(emitPart(faceView.mouths[mouthKey], 26));
      if (faceView.bangs) commands.push(emitPart(faceView.bangs, 28));
      return commands;
    }

    return {
      buildFrame(frame = {}) {
        if (disposed) return [];
        const pose = frame.pose ?? {};
        const behavior = frame.behavior ?? {};
        const time = frame.time ?? 0;

        const targetClipId = Object.hasOwn(manifest.clips, behavior.clip) ? behavior.clip : defaultClipId;
        const targetClip = manifest.clips[targetClipId];
        const targetClipTime = behavior.clipTime ?? time;
        const targetIndex = frameIndexFor(targetClip, targetClipTime);
        const targetFrame = targetClip.frames[targetIndex];
        const targetFaceAtlas = targetClip.faceOverlay !== 'none' && targetClip.faceView
          ? manifest.face?.[targetClip.faceView]?.atlas
          : null;

        const readyTarget = atlasCache.has(targetFrame.atlas)
          && (!targetFaceAtlas || atlasCache.has(targetFaceAtlas));

        let drawClipId = targetClipId;
        let drawIndex = targetIndex;
        if (readyTarget) {
          lastReady = { clipId: targetClipId, frameIndex: targetIndex };
        } else {
          requestClipAtlases(targetClip);
          const readyFrame = manifest.clips[lastReady.clipId]?.frames[lastReady.frameIndex];
          if (readyFrame && atlasCache.has(readyFrame.atlas)) {
            drawClipId = lastReady.clipId;
            drawIndex = lastReady.frameIndex;
          } else {
            drawClipId = defaultClipId;
            drawIndex = 0;
          }
        }

        const clip = manifest.clips[drawClipId];
        const frameSpec = clip.frames[drawIndex] ?? clip.frames[0];
        const facing = behavior.facing ?? 1;
        const squashX = behavior.squashX ?? 1;
        const squashY = behavior.squashY ?? 1;
        const emotion = behavior.emotion ?? frame.expression?.emotion ?? 'neutral';
        const viseme = behavior.viseme ?? frame.expression?.viseme ?? speechToViseme(pose.speech, time);
        const mirror = facing === -1 && clip.mirrorable;

        const protectedIds = new Set([frameSpec.atlas]);
        if (clip.faceOverlay !== 'none' && clip.faceView && manifest.face?.[clip.faceView]) {
          protectedIds.add(manifest.face[clip.faceView].atlas);
        }
        const bodyEntry = touchAtlas(frameSpec.atlas);
        if (!bodyEntry) throw new Error(`Missing pinned sprite atlas: ${frameSpec.atlas}`);
        evictOverflow(protectedIds);

        if (frame.contact) {
          const nx = frame.contact.x / manifest.designWidth;
          const ny = frame.contact.y / manifest.designHeight;
          const testX = mirror ? 2 * clip.pivot[0] - nx : nx;
          frame.contact.type = classifyHitZone(testX, ny, manifest.hitZones);
          frame.contact.side = nx < clip.pivot[0] ? -1 : 1;
        }

        const commands = [
          buildBodyCommand(clip, frameSpec, frameSpec.atlas, bodyEntry.image, facing, squashX, squashY),
          ...buildFaceCommands(clip, frameSpec, pose, emotion, viseme, facing, squashX, squashY),
        ];

        const drawKey = `${drawClipId}:${drawIndex}:${facing}:${emotion}:${viseme}:${Math.round((pose.blink ?? 0) * 20)}:${Math.round((pose.gazeX ?? 0) * 50)}:${Math.round((pose.gazeY ?? 0) * 50)}:${squashX.toFixed(3)}:${squashY.toFixed(3)}`;
        frame.spriteStatic = Boolean(behavior.static) && drawKey === prevDrawKey && readyTarget;
        prevDrawKey = drawKey;
        return commands;
      },
      dispose() {
        if (disposed) return;
        disposed = true;
        for (const controller of inflight.values()) controller.abort();
        inflight.clear();
        for (const [id, entry] of atlasCache) {
          releaseTexture?.(id);
          disposeImage(entry.image);
        }
        atlasCache.clear();
      },
    };
  },
};
