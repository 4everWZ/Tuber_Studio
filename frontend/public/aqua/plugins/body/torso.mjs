/* global Path2D */
import { clamp, makeGridMesh, mapMesh, mix, smoothstep } from '../../packages/engine/mesh.mjs';

const RAD = Math.PI / 180;

function sectionAt(sections, y) {
  let i = 0;
  while (i < sections.length - 2 && y > sections[i + 1][0]) i++;
  const a = sections[i];
  const b = sections[i + 1];
  const t = clamp((y - a[0]) / (b[0] - a[0]));
  return [mix(a[1], b[1], t), mix(a[2], b[2], t), mix(a[3], b[3], t)];
}

// Orthographic projection of the vertical axis, the front meridian and
// the silhouette of each elliptical section of the costume. Keep a narrow
// rigid panel around the clasp and buttons. Only the side panels have to
// turn around the meridian to meet the new silhouette.
export function turnTorso(profile, body, motion) {
  const shoulder = clamp(motion.shoulders.value, -1, 1) * 55 * RAD;
  const hip = clamp(motion.pelvis.value, -1, 1) * 46 * RAD;
  const hem = clamp(motion.hem.value, -1, 1) * 26 * RAD;
  if (!shoulder && !hip && !hem) return null;
  const { chest, waist, stance, skirtWidth } = body;
  const { center, sections } = profile;
  return (x, y, joint) => {
    const skirt = smoothstep(waist, stance.thigh, y);
    const angle = mix(mix(shoulder, hip, smoothstep(chest, waist, y)), hem, skirt);
    const cosine = Math.cos(angle);
    const sine = Math.sin(angle);
    const balance = skirtWidth * (hip * 0.038 + shoulder * 0.031 * (1 - skirt));
    const radial = x - center;
    if (joint) return [x + balance, y];
    const [radius, depth, panel] = sectionAt(sections, y);
    const length = Math.abs(radial);
    const fade = 1 - smoothstep(0.83, 1, skirt);
    const outline = mix(radius, Math.max(0.94 * radius, Math.hypot(radius * cosine, depth * sine)), fade);
    const belt = smoothstep(chest, waist, y) * (1 - skirt);
    const inner = 1 - (0.08 + 0.77 * belt) * (1 - cosine);
    const face = Math.min(depth, (radius - panel * inner) * 0.81) * sine;
    const u = clamp((length - panel) / (radius - panel));
    const tangent = u * (0.94 + 0.06 * u);
    const side = Math.sign(radial);
    const central = Math.min(length, panel) * (inner - 1);
    const movement = mix(central, outline - radius, u) * side + face * (1 - tangent);
    const front = Math.min(depth, 100) * (0.18 + 0.1 * belt) * sine * (1 - skirt);
    return [x + balance + movement + front, y - sine * clamp(radial, -radius, radius) * 0.056 * fade];
  };
}

// Copy each original sleeve, shoulder and hand once. The material below the
// cuff was occluded in the atlas. Continue the dress under the moving hand.
function extractArm(source, createCanvas, origin, profile, side) {
  const { center, arm } = profile;
  const [x, y, width, height] = arm.rect;
  const left = side < 0 ? x : 2 * center - x - width;
  const sleeve = createCanvas(width, height);
  const paint = sleeve.getContext('2d');
  const body = source.getContext('2d');
  const mask = new Path2D(arm.contour);
  paint.save();
  paint.translate(side < 0 ? -left : 2 * center - left, -y);
  paint.scale(-side, 1);
  paint.clip(mask);
  paint.resetTransform();
  paint.drawImage(source, origin[0] - left, origin[1] - y);
  paint.restore();
  body.save();
  body.translate(side < 0 ? -origin[0] : 2 * center - origin[0], -origin[1]);
  body.scale(-side, 1);
  body.globalCompositeOperation = 'destination-out';
  body.fillStyle = '#000';
  body.fill(mask);
  body.globalCompositeOperation = 'destination-over';
  const fill = (path, axis) => {
    const tint = body.createLinearGradient(...axis);
    arm.cloth.forEach((color, index) => tint.addColorStop(index / (arm.cloth.length - 1), color));
    body.fillStyle = tint;
    body.fill(new Path2D(path));
  };
  fill(arm.shoulderBack, [arm.shoulder[0] - 30, 0, arm.shoulder[0] + 45, 0]);
  body.globalCompositeOperation = 'source-over';
  fill(arm.edge + arm.skirt, arm.weave);
  body.strokeStyle = arm.cloth[0];
  body.lineWidth = 3;
  body.stroke(new Path2D(arm.edge));
  body.restore();
  return sleeve;
}

export function bindArms(rig, bodySource, createCanvas) {
  if (!rig.torso) return [];
  const { center, arm } = rig.torso;
  const mirror = (x, side) => center - side * (x - center);
  const [x, y, width, height] = arm.rect;
  return [-1, 1].map(side => {
    const left = mirror(side < 0 ? x : x + width, side);
    const source = bodySource && extractArm(bodySource, createCanvas, rig.textureRegions['03'], rig.torso, side);
    const sx = mirror(arm.shoulder[0], side);
    const sy = arm.shoulder[1];
    const wx = mirror(arm.wrist[0], side);
    const wy = arm.wrist[1];
    const ex = mirror(arm.elbow[0], side);
    const ey = arm.elbow[1];
    const upper = Math.atan2(ex - sx, ey - sy);
    const lower = Math.atan2(wx - ex, wy - ey);
    const patch = makeGridMesh({ x: 0, y: 0, width, height, columns: 20, rows: 40, imageWidth: width, imageHeight: height });
    let ax, ay, armAngle, forearmAngle;
    const transport = (u, v) => {
      const px = u + left - ex;
      const py = v + y - ey;
      // Use a wider join on the transparent margins of the texture, keeping
      // both the sleeve cap and the hand rigid on their respective bones.
      const blend = Math.max(65, Math.abs(px));
      const turn = mix(armAngle, forearmAngle, smoothstep(-blend, blend, py));
      const c = Math.cos(turn);
      const s = Math.sin(turn);
      return [ax + c * px + s * py, ay + c * py - s * px];
    };
    const sleeve = mapMesh(patch, transport);
    // The inner side of the puff is hidden behind the bodice in the front
    // drawing. Wrap its outer fabric around as the near shoulder advances.
    const [fold, top, span, rise] = arm.cap;
    const mid = mirror(fold, side) - left;
    const lining = makeGridMesh({
      x: mid - Math.max(0, side * span), y: top - y,
      width: span, height: rise, imageWidth: width, imageHeight: height,
    });
    for (let i = 0; i < lining.uvs.length; i += 2) lining.uvs[i] = 2 * mid / width - lining.uvs[i];
    let exposure;
    const cap = mapMesh(lining, (u, v) => transport(mix(mid, u, exposure), v));
    return {
      source,
      draw(motion, point) {
        const angle = clamp(motion.shoulders.value, -1, 1) * 55 * RAD;
        const sin = Math.sin(angle);
        const cos = Math.cos(angle);
        const away = sin * side;
        // Rotate the upper arm and the reaching forearm independently. Both
        // articulate around the same elbow, with an invariant bone length.
        const [bx, by] = point(center, sy, true);
        armAngle = Math.atan2((ex - sx) * cos + (ey - sy) * 0.115 * sin, ey - sy) - upper;
        const reach = arm.reach * (1 - 0.43 * away);
        forearmAngle = Math.atan2((wx - ex) * cos + reach * sin, wy - ey) - lower;
        const c = Math.cos(armAngle);
        const s = Math.sin(armAngle);
        ax = bx + (sx - center) * mix(cos, 1, 0.11) + c * (ex - sx) + s * (ey - sy);
        ay = by - (sx - center) * sin * 0.079 + c * (ey - sy) - s * (ex - sx);
        const command = { source, layer: '03', topologyId: 'sleeve-' + side, mesh: sleeve.update() };
        // Enter the occlusion gradually. The backing draw keeps the exposed
        // outline opaque while the overlapping pixels disappear behind cloth.
        const hidden = smoothstep(0.025, 0.15, away);
        const draws = [];
        exposure = smoothstep(0, 0.62, -away);
        if (exposure > 0.01) draws.push({ source, layer: '03', topologyId: 'puff-' + side, order: 31, mesh: cap.update() });
        if (hidden > 0) draws.push({ ...command, order: 28 });
        if (hidden < 1) draws.push({ ...command, order: 32, opacity: 1 - hidden });
        return draws;
      },
    };
  });
}
