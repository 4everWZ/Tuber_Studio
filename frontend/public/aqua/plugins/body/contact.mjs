import { clamp, mix, smoothstep } from '../../packages/engine/mesh.mjs';

// Sample the bound material through the current triangle. This is needed only
// on a touch below the skirt, where the legs may hide a moving fluke.
function covers({ mesh, source, uvRegion = [0, 0, 1, 1] }, x, y) {
  if (!source) return false;
  const { positions: xy, indices, uvs } = mesh;
  for (let i = 0; i < indices.length; i += 3) {
    const a = 2 * indices[i], b = 2 * indices[i + 1], c = 2 * indices[i + 2];
    const ax = xy[a], ay = xy[a + 1];
    const bx = xy[b] - ax, by = xy[b + 1] - ay;
    const cx = xy[c] - ax, cy = xy[c + 1] - ay;
    const det = bx * cy - by * cx;
    if (Math.abs(det) < 1e-6) continue;
    const u = ((x - ax) * cy - (y - ay) * cx) / det;
    if (u < 0 || u > 1) continue;
    const v = ((y - ay) * bx - (x - ax) * by) / det;
    if (v < 0 || u + v > 1) continue;
    const at = d => uvs[a + d] * (1 - u - v) + uvs[b + d] * u + uvs[c + d] * v;
    const sx = Math.floor((at(0) - uvRegion[0]) / uvRegion[2] * source.width);
    const sy = Math.floor((at(1) - uvRegion[1]) / uvRegion[3] * source.height);
    if (sx >= 0 && sy >= 0 && sx < source.width && sy < source.height &&
        source.getContext('2d').getImageData(sx, sy, 1, 1).data[3] > 60) return true;
  }
  return false;
}

export function contactType({ x, y }, body, shape, torso, tail) {
  if (y < body.pivotY + body.dy) return 'pet';
  if (y > shape.tail.pelvis[1] && covers(tail, x, y) && !covers(torso, x, y)) return 'tail';
  return 'poke';
}

// Pose targets are sampled by the body springs at their fixed timestep and
// by the face at display time. Repeated strokes extend one continuous smile.
export function response(pose, time, touch) {
  if (!touch?.gesture || time < touch.at) return pose;
  const t = time - touch.at;
  const away = touch.side ? -touch.side : 1;
  const pulse = (attack, hold, end) => smoothstep(0, attack, t) * (1 - smoothstep(hold, end, t));
  if (touch.type === 'pet') {
    const amount = smoothstep(0, .14, t) * (1 - smoothstep(.22, .66, time - touch.last));
    if (!amount) return pose;
    return {
      ...pose,
      blink: Math.max(pose.blink, amount * .95),
      smile: amount,
      ear: amount * (.56 + .44 * Math.sin(16 * t)),
      pitch: mix(pose.pitch, -.38, amount),
      lean: pose.lean + .28 * amount * Math.sin(6 * t),
      lift: pose.lift + .35 * amount,
    };
  }
  if (touch.type === 'poke') {
    const recoil = pulse(.065, .2, .43);
    if (!recoil) return pose;
    return {
      ...pose,
      blink: Math.max(pose.blink, pulse(.055, .07, .16)),
      speech: Math.max(pose.speech, .79 * recoil),
      pitch: mix(pose.pitch, .48, recoil),
      lean: pose.lean + away * recoil * .78,
      lift: pose.lift - .97 * recoil,
    };
  }
  if (touch.type === 'tail') {
    const glance = pulse(.08, .48, .85);
    const turn = smoothstep(.08, .31, t) * (1 - smoothstep(.48, 1.06, t));
    const flick = pulse(.09, .32, .76);
    if (!(glance || turn || flick)) return pose;
    return {
      ...pose,
      gazeX: mix(pose.gazeX, -.8 * away, glance),
      gazeY: mix(pose.gazeY, .52, glance),
      yaw: mix(pose.yaw, -.83 * away, turn),
      turn: mix(pose.turn, -.43 * away, turn),
      pitch: mix(pose.pitch, .66, turn),
      speech: Math.max(pose.speech, .45 * glance),
      lean: pose.lean + .85 * away * flick,
      lift: pose.lift + .44 * flick,
      tail: away * flick * Math.cos(5 * t),
    };
  }
  // A quick release still completes the pickup. Move the feet with the
  // entire articulated rig until contact, then absorb the landing at the knees.
  const sinceDrop = time - Math.max(touch.at + .15, touch.released ?? Infinity);
  if (sinceDrop > .62) return pose;
  const held = smoothstep(0, .15, t) * (1 - clamp(sinceDrop / .16) ** 2);
  const cushion = smoothstep(.12, .19, sinceDrop) * (1 - smoothstep(.22, .42, sinceDrop));
  const swing = held * (touch.direction * .8 * Math.exp(-2.7 * t) + .31 * Math.sin(t * 5.7));
  return {
    ...pose,
    carried: held,
    lean: pose.lean - swing,
    lift: pose.lift - .88 * cushion,
    tail: .63 * held - swing - .77 * cushion,
    pitch: mix(pose.pitch, .44, held),
    blink: Math.max(pose.blink, .8 * cushion),
    speech: Math.max(pose.speech, .46 * held),
  };
}
