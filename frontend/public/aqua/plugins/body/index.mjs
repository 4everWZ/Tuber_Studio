import { clamp, makeGridMesh, mapMesh, smoothstep } from '../../packages/engine/mesh.mjs';
import { articulateMotion } from './springs.mjs';
import { createTailMesh } from './tail.mjs';

const STEP = 1 / 120;
const TAU = Math.PI * 2;

function makeBodyMap(shape, motion, time) {
  const [centerX, neckY] = shape.neck;
  const { waist, skirtEnd, chest, sole, amplitude } = shape;
  const breathing = Math.sin(time * TAU / 4.2);
  const hips = clamp(motion.lean.value, -1.5, 1.5);
  const cloth = clamp(motion.fabric.value, -1.6, 1.6);
  const shiftX = hips * 31 * amplitude;
  const jump = clamp(motion.lift.value, -1, 1.6) * 52 * amplitude;
  return (x, y) => {
    const mobile = 1 - smoothstep(skirtEnd - 20, sole - 36, y);
    const high = 1 - smoothstep(neckY, waist, y);
    const diaphragm = Math.exp(-(((y - chest) / ((waist - neckY) * 0.58)) ** 2));
    const fabricZone = smoothstep(waist + 15, skirtEnd - 45, y) * (1 - smoothstep(skirtEnd - 25, skirtEnd + 90, y));
    const relativeX = x - centerX;
    const ribcage = breathing * diaphragm * amplitude;
    const tuck = Math.min(1, Math.abs(relativeX) / shape.skirtWidth);
    const dx = shiftX * (1.12 + high * 0.3) * mobile
      + relativeX * ribcage * 0.009
      + cloth * 24 * amplitude * fabricZone * tuck;
    const dy = -jump * mobile - ribcage * 6.5
      + relativeX * hips * 0.028 * mobile
      + relativeX * cloth * 0.036 * fabricZone;
    return [x + dx, y + dy];
  };
}

export const bodyPlugin = {
  id: 'articulated-body',
  domain: 'rig',
  apiVersion: 1,
  layerIds: ['01', '03'],
  create({ rig, images, createCanvas }) {
    const [x, y, right, bottom] = rig.textureRegions['03'];
    const tail = createTailMesh(rig, images?.['01'], createCanvas);
    let motion = articulateMotion();
    let simulated;
    let point;
    const body = mapMesh(makeGridMesh({
      x, y, width: right - x, height: bottom - y, columns: 24, rows: 27,
      imageWidth: rig.width, imageHeight: rig.height,
    }), (px, py) => point(px, py));

    function advance(frame, reset) {
      if (reset || simulated == null || frame.time - simulated > 0.35) {
        motion = articulateMotion();
        simulated = Math.max(-3.25, frame.time - 3.25);
      }
      while (simulated + STEP < frame.time) {
        simulated += STEP;
        motion.update(simulated, STEP, frame.poseAt(simulated), frame.touch);
      }
      if (simulated < frame.time && (reset || frame.dt > 0)) {
        motion.update(frame.time, frame.time - simulated, frame.pose, frame.touch);
        simulated = frame.time;
      }
    }

    return {
      seek(frame) {
        advance(frame, true);
      },
      contributeFrame(frame) {
        advance(frame, false);
        point = makeBodyMap(rig.body, motion, frame.time);
        const [pivotX, pivotY] = rig.body.neck;
        const [attachedX, attachedY] = point(pivotX, pivotY);
        const dx = attachedX - pivotX;
        const dy = attachedY - pivotY;
        const rotation = motion.lean.value * 0.037;
        const sine = Math.sin(rotation);
        const cosine = Math.cos(rotation);
        return {
          body: {
            dx, dy, rotation, pivotX, pivotY,
            headPoint(x, y) {
              const px = x - pivotX;
              const py = y - pivotY;
              return [attachedX + px * cosine - py * sine, attachedY + px * sine + py * cosine];
            },
          },
        };
      },
      buildFrame() {
        return [
          { layer: '01', order: 10, source: tail.source, mesh: tail.build(motion, point) },
          { layer: '03', order: 30, mesh: body.update() },
        ];
      },
    };
  },
};
