import { clamp, makeGridMesh, mapMesh, mix, smoothstep } from '../../packages/engine/mesh.mjs';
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
  const shoulderAngle = clamp(motion.shoulders.value, -1, 1) * 0.61;
  const hipAngle = clamp(motion.pelvis.value, -1, 1) * 0.43;
  const hemAngle = clamp(motion.hem.value, -1, 1) * 0.18;
  const radius = shape.skirtWidth;
  return (x, y, joint = false) => {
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
    if (!shoulderAngle && !hipAngle && !hemAngle) return [x + dx, y + dy];

    // Lift the painted front off the skeleton. The arms sit either side of
    // the rounded bodice, the apron projects forward and the hem turns last.
    // The hip sockets and the tail share the rotation but not the apron depth.
    const skirt = smoothstep(waist, skirtEnd, y);
    const shoulder = 1 - smoothstep(chest, waist + 0.17 * (skirtEnd - waist), y);
    const angle = mix(mix(hipAngle, shoulderAngle, shoulder), hemAngle, skirt);
    const sine = Math.sin(angle);
    const cosine = Math.cos(angle);
    const width = radius * mix(0.56, 0.94, skirt);
    const u = relativeX / width;
    // The last skirt rows share vertices with the thighs. Transfer the
    // apron displacement back into the support plane before that join.
    const hem = smoothstep(0.56, 1, skirt);
    const depth = joint ? 0 : radius * (0.28 + diaphragm * 0.057 + 0.07 * skirt - 0.31 * hem)
      * Math.exp(-0.86 * u * u);
    const balance = radius * (0.08 * hipAngle + 0.05 * shoulderAngle * shoulder);
    const across = relativeX * (cosine - 1) + depth * sine;
    const away = relativeX * sine + depth * (1 - cosine);
    const sleeve = joint ? 0 : smoothstep(0.5, 0.8, Math.abs(u)) * (1 - shoulder) * (1 - hem);
    return [x + dx + balance + across, y + dy - away * (0.094 + 0.14 * sleeve - 0.066 * skirt)];
  };
}

// The shoes, lower legs and skirt share layer 03. Keep one watertight mesh,
// fixed at each ankle below the join with the projected footwear.
function makeBodyMesh(rig, source) {
  const [x, y, end, bottom] = rig.textureRegions['03'];
  const { thigh, knee, ankle, split, bridge } = rig.body.stance;
  const lines = [y];
  for (const [limit, step] of [[thigh, 46], [knee, 20], [ankle, 23], [bottom, 40]]) {
    const start = lines.at(-1);
    const count = Math.ceil((limit - start) / step);
    for (let i = 1; i <= count; i++) lines.push(mix(start, limit, i / count));
  }
  const columns = 48;
  const mesh = makeGridMesh({
    x, y, width: end - x, height: bottom - y, columns, rows: lines.length - 1,
    imageWidth: rig.width, imageHeight: rig.height,
  });
  for (let i = 0; i < mesh.positions.length; i += 2) {
    const half = columns / 2 - 1;
    const col = i / 2 % (columns + 1);
    const px = col <= half ? mix(x, split - bridge, col / half)
      : col > half + 1 ? mix(split + bridge, end, (col - half - 2) / half) : split;
    const py = lines[Math.floor(i / 2 / (columns + 1))];
    mesh.positions[i] = px;
    mesh.positions[i + 1] = py;
    mesh.uvs[i] = source ? (px - x) / source.width : px / rig.width;
    mesh.uvs[i + 1] = source ? (py - y) / source.height : py / rig.height;
  }
  return mesh;
}

// Local right-handed shoe coordinates: across (positive towards the clasp),
// height off the floor, depth towards the toes. Build the last once at bind.
// The camera looks down on it. Only the final projection is rasterized.
export function shoeModel(stance, turnout) {
  const { shoe, footLength: length, footRadius: width, elevation } = stance;
  const angle = turnout * Math.PI / 180;
  const c = Math.cos(angle), s = Math.sin(angle);
  const ce = Math.cos(elevation), se = Math.sin(elevation);
  const turn = ([x, height, z]) => [x * c + z * s, height, z * c - x * s];
  const curved = v => Math.sign(v) * Math.abs(v) ** 0.94;
  const ring = (height, scale, back, front) => {
    const points = [];
    for (let i = 0; i < 100; i++) {
      const t = i * TAU / 100;
      const k = 0.5 + curved(Math.cos(t)) * 0.5;
      const radius = width * scale * mix(0.88, 1, smoothstep(0.24, 0.56, k));
      points.push([curved(Math.sin(t)) * radius, height, length * mix(back, front, k)]);
    }
    return points;
  };
  const ground = ring(0, 0.945, 0.27, 1);
  const welt = ring(shoe.welt, 1, 0.27, 1.01);
  const heelBase = ring(0, shoe.rearWidth * 0.77, -0.28, 0.19);
  const heelTop = ring(shoe.welt, shoe.rearWidth * 0.80, -0.29, 0.2);
  const toe = [];
  for (let i = 0; i <= 16; i++) {
    const pitch = Math.PI * (i / 16 - 0.21) * 0.66;
    const fraction = (Math.sin(pitch) + 0.42) / 1.42;
    const camber = 0.49 + 0.56 * Math.cos(pitch);
    toe.push(...ring(shoe.welt + 1 + fraction * shoe.toeHeight, camber,
      0.24 + fraction * 0.18, 1.01 - 0.51 * (1 - Math.cos(pitch))));
  }
  const vamp = ring(shoe.welt + shoe.toeHeight * 0.84, 0.86, -0.12, 0.75);
  const heel = ring(shoe.cup, shoe.rearWidth, -0.16, 0.26);
  const maxZ = Math.max(...ground.map(p => turn(p)[2]));
  const project = point => {
    const [x, h, z] = turn(point);
    return [x, se * (z - maxZ) - ce * h];
  };
  const [span, height, thickness, depth, drop] = shoe.strap;
  const strapEdge = offset => Array.from({ length: 33 }, (_, i) => {
    const t = i / 16 - 1;
    return [span * t, height - (drop + depth * length * se * 0.7) * t * t - offset,
      depth * length * (1 - 0.7 * t * t)];
  });
  // Rings at the ankle are circular. Follow the two tangencies visible
  // to the camera, then blend into the forward edge of the toe opening.
  const arc = ([x, h, z], side) => {
    const offset = side * x;
    const alpha = angle * (1 - smoothstep(0.15, 0.52, z / length));
    return [offset * Math.cos(alpha), h, z + offset * Math.sin(alpha)];
  };
  const instep = shoe.opening.map(p => arc(p, -1))
    .concat(shoe.opening.slice(0, -1).reverse().map(p => arc(p, 1)));
  return {
    turn, project, ground, welt, toe, vamp, heelBase, heelTop, heel, instep,
    strap: [...strapEdge(0), ...strapEdge(thickness).reverse()],
    trim: shoe.trim.center, tip: [0, 0, length], pivot: [0, 0, 0],
  };
}

// The envelope of the cross sections gives the visible contour of each
// rounded shell. Projecting the heel and the forefoot separately keeps the
// stitch between the leather and the sole visible at oblique angles.
function hull(points) {
  const sorted = points.slice().sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  function edge(list) {
    const chain = [];
    for (const p of list) {
      while (chain.length > 1) {
        const b = chain.at(-1), a = chain.at(-2);
        if ((b[0] - a[0]) * (p[1] - a[1]) > (b[1] - a[1]) * (p[0] - a[0])) break;
        chain.pop();
      }
      chain.push(p);
    }
    return chain.slice(0, -1);
  }
  return edge(sorted).concat(edge(sorted.reverse()));
}

function shellPath(ctx, loop, step) {
  // Resample by arc length, so a tangent between two widely spaced
  // stations has the same fillet as the more densely sampled toe cap.
  const perimeter = [...loop, loop[0]];
  const samples = [];
  let distance = 0;
  for (let i = 1; i < perimeter.length; i++) {
    const [x, y] = perimeter[i - 1];
    const [u, v] = perimeter[i];
    const length = Math.hypot(u - x, v - y);
    while (distance < length) {
      samples.push([mix(x, u, distance / length), mix(y, v, distance / length)]);
      distance += step;
    }
    distance -= length;
  }
  const last = samples.at(-1);
  const start = [mix(last[0], samples[0][0], 0.5), mix(last[1], samples[0][1], 0.5)];
  trace(ctx, [start, ...samples, start], true);
  ctx.closePath();
}

function trace(ctx, points, smooth = false) {
  ctx.beginPath();
  ctx.moveTo(...points[0]);
  if (smooth) {
    for (let i = 1; i < points.length - 1; i++) {
      const [x, y] = points[i], next = points[i + 1];
      ctx.quadraticCurveTo(x, y, (x + next[0]) / 2, (y + next[1]) / 2);
    }
    ctx.lineTo(...points.at(-1));
  } else {
    for (const point of points.slice(1)) ctx.lineTo(...point);
  }
}

function paintShoe(ctx, stance, leg, index, image) {
  const { shoe, footRadius: radius, footLength: length } = stance;
  const { line, trim, sparkle } = shoe;
  const { project, ground, welt, toe, vamp, heelBase, heelTop, heel, instep, strap } = shoeModel(stance, leg.turnout);
  const sign = index ? 1 : -1;
  const gradient = (start, end, colors) => {
    const value = ctx.createLinearGradient(...start, ...end);
    colors.forEach((color, i) => value.addColorStop(i / (colors.length - 1), color));
    return value;
  };
  const gloss = (x, y, width, height, color, tilt = 0) => {
    ctx.beginPath();
    ctx.ellipse(x, y, width, height, tilt, 0, TAU);
    ctx.fillStyle = color;
    ctx.fill();
  };
  const paint = (fill, edge = '#0d0c2e', weight = line) => {
    ctx.fillStyle = fill;
    ctx.fill();
    ctx.lineWidth = weight;
    ctx.strokeStyle = edge;
    ctx.stroke();
  };
  const span = points => {
    const xs = points.map(p => p[0]);
    return [[Math.min(...xs), 0], [Math.max(...xs), 0]];
  };
  const sole = hull([...ground, ...welt].map(project));
  const back = hull([...heelBase, ...heelTop].map(project));
  const shell = hull([...welt, ...toe, ...vamp, ...heel].map(project));
  ctx.lineJoin = 'round';
  ctx.lineCap = 'round';
  trace(ctx, back);
  ctx.closePath();
  paint(gradient(...span(back), shoe.patent));
  shellPath(ctx, sole, radius * 0.12);
  paint(gradient(...span(sole), ['#565b97', '#1f2352', '#1c1f47', '#282c65', '#373c82', '#23265a', '#171938', '#505798']));
  const [sx, sy] = project([0, shoe.welt, length]);
  ctx.save();
  ctx.clip();
  ctx.strokeStyle = gradient(...span(sole), ['#a4a9ff9f', '#9fa0fd09', '#8e92fb00', '#8e91fa10', '#9c9dfa8f']);
  ctx.lineWidth = line * 3.7;
  ctx.stroke();
  ctx.fillStyle = gradient([sx - radius * 0.1, 0], [sx + radius * 0.1, 0], ['#c6e5ff00', '#b8bfff38', '#c6e5ff00']);
  ctx.fillRect(sx - radius * 0.1, sy, radius * 0.2, shoe.welt);
  ctx.restore();

  shellPath(ctx, shell, radius * 0.26);
  paint(gradient(...span(shell), shoe.patent));
  ctx.save();
  ctx.clip();
  const [left, right] = span(shell);
  ctx.strokeStyle = gradient(left, right, ['#9b9cf37a', '#9aa0ff08', '#909bfa00', '#909bfa10', '#9295fa7a']);
  ctx.lineWidth = line * 3.1;
  ctx.stroke();
  ctx.fillStyle = gradient([0, sy - shoe.toeHeight * 1.3], [0, sy],
    ['#13133400', '#1818371c', '#1516338c', '#171536c7', '#1715328f']);
  ctx.fillRect(-2 * radius, sy - shoe.toeHeight * 1.3, 4 * radius, shoe.toeHeight * 1.5);
  const [cx, cy] = project([0, shoe.welt + shoe.toeHeight * 0.74, length * 0.87]);
  const sheen = ctx.createRadialGradient(cx, cy, 0, cx, cy, radius * 0.95);
  sheen.addColorStop(0, '#8da1fd32');
  sheen.addColorStop(1, '#7678fc00');
  ctx.fillStyle = sheen;
  ctx.fillRect(left[0], cy - radius, right[0] - left[0], radius * 2);
  for (const [x, y, w, h, alpha] of [[0, 0, 0.155, 0.056, 1], [-0.36, -0.09, 0.05, 0.034, 0.93],
    [0.28, -0.02, 0.036, 0.021, 0.23], [0.41, -0.07, 0.05, 0.023, 0.17], [0.53, -0.14, 0.028, 0.026, 0.13]]) {
    ctx.globalAlpha = alpha * sparkle;
    const px = cx + sign * x * radius;
    const py = cy + y * radius;
    gloss(px, py, w * radius * 1.16, h * radius * 1.3, '#7879f8', sign * 0.15);
    gloss(px, py, w * radius, h * radius, '#dce4ff', sign * 0.15);
  }
  ctx.restore();
  gloss(sx, sy + line * 0.85, radius * 0.09, line * 0.33, '#acb1ff');

  // The open top of the sock / foot meets the intact lower leg, with a
  // recessed rim below the strap. Keep the contour open at the join.
  const opening = instep.map(project);
  trace(ctx, opening, true);
  ctx.save();
  ctx.shadowColor = '#839df28f';
  ctx.shadowBlur = line * 1.6;
  ctx.shadowOffsetY = line * 1.4;
  paint(gradient(...span(opening), shoe.lining), '#251832', line * 0.8);
  ctx.restore();
  ctx.save();
  ctx.clip();
  const underside = opening[Math.floor(opening.length * 0.5)][1];
  ctx.fillStyle = gradient([0, underside - radius * 0.6], [0, underside], ['#ffffff00', '#ffffff33']);
  ctx.fillRect(-radius, underside - radius * 0.6, radius * 2, radius * 0.6);
  ctx.restore();
  const band = strap.map(project);
  shellPath(ctx, band, line * 2.3);
  ctx.closePath();
  ctx.shadowColor = '#93245350';
  ctx.shadowBlur = line * 1.9;
  ctx.shadowOffsetY = line * 1.3;
  paint(gradient(...span(band), ['#17183d', '#363c80', '#394284', '#737ed2', '#373f87', '#333979', '#141536']), '#0f0e2a', line * 0.85);
  ctx.shadowColor = 'transparent';
  const [bx, by] = band[16];
  gloss(bx, by + line, radius * 0.074, line * 0.42, '#cfdbff');
  gloss(bx, by + shoe.strap[2] * Math.cos(stance.elevation) - line, radius * 0.063, line * 0.33, '#b4bbfb');

  // The clasp is a separately mounted ornament. Project its attachment only.
  // One original texel per local pixel, with the original lighting on each side.
  const [sampleX, sampleY] = trim.samples[index];
  const [mx, my] = project(trim.center);
  ctx.save();
  ctx.translate(Math.round(mx), Math.round(my));
  ctx.beginPath();
  if (trim.bow) {
    ctx.moveTo(-2, -12);
    ctx.bezierCurveTo(-24, -31, -39, -14, -25, 14);
    ctx.bezierCurveTo(-19, 30, -9, 30, 2, 20);
    ctx.bezierCurveTo(19, 32, 31, 28, 28, 0);
    ctx.bezierCurveTo(28, -29, 14, -34, -2, -12);
  } else {
    ctx.ellipse(0, 0, 12.7, 18.5, -0.3, 0, TAU);
  }
  ctx.closePath();
  ctx.strokeStyle = '#10102d';
  ctx.lineWidth = line;
  ctx.stroke();
  ctx.clip();
  ctx.scale(sign, 1);
  ctx.drawImage(image, -sampleX, -sampleY);
  ctx.restore();
}

function bakeShoes(rig, image, createCanvas) {
  if (!image || !createCanvas) return;
  const [x, y, end, bottom] = rig.textureRegions['03'];
  const { stance, sole } = rig.body;
  const source = createCanvas(end - x, bottom - y);
  const ctx = source.getContext('2d');
  ctx.drawImage(image, -x, -y);
  const start = stance.cut - stance.feather;
  const finish = stance.cut + stance.feather;
  const blend = (context, offset) => {
    const fade = context.createLinearGradient(0, start - offset, 0, finish - offset);
    fade.addColorStop(0, '#0000');
    fade.addColorStop(1, '#000');
    return fade;
  };
  // Blend premultiplied colours at the ankle, including the translucent ink
  // at its silhouette. A normal over-draw would make these outlines darker.
  ctx.globalCompositeOperation = 'destination-out';
  ctx.fillStyle = blend(ctx, y);
  ctx.fillRect(0, start - y, source.width, bottom - start);
  ctx.globalCompositeOperation = 'lighter';
  const pad = stance.footRadius * 2;
  for (const [i, leg] of stance.legs.entries()) {
    const canvas = createCanvas(pad * 4, (bottom - start) * 2);
    const paint = canvas.getContext('2d');
    paint.scale(2, 2);
    paint.translate(pad, sole - start);
    paint.scale(i ? 1 : -1, 1);
    paintShoe(paint, stance, leg, i, image);
    paint.resetTransform();
    paint.scale(2, 2);
    paint.globalCompositeOperation = 'destination-in';
    paint.fillStyle = blend(paint, start);
    paint.fillRect(0, 0, pad * 2, bottom - start);
    ctx.save();
    ctx.filter = 'blur(0.7px)';
    ctx.drawImage(canvas, leg.heelX - x - pad, start - y, canvas.width / 2, canvas.height / 2);
    ctx.restore();
    canvas.width = 0;
  }
  return source;
}

function makeStanceMap(shape, torso) {
  const { stance } = shape;
  const { thigh, knee, ankle, footRadius } = stance;
  const legs = stance.legs.map((leg, index) => {
    const sign = index ? 1 : -1;
    const { hipX, kneeX, heelX, plantX, turnout, support } = leg;
    const [hip, hipY] = torso(hipX, shape.tail.pelvis[1], true);
    const angle = sign * turnout * Math.PI / 180;
    const dx = plantX - heelX;
    const kneeOffset = dx * 0.6 + Math.sin(angle) * footRadius * 0.16
      + (hip - hipX) * (1 - support) * 0.8;
    const kneeLift = (hipY - shape.tail.pelvis[1]) * (1 - support) * 0.86;
    return (x, y) => {
      if (y < ankle) {
        const t = smoothstep(knee, ankle, y);
        const rotation = (dx - kneeOffset) / (ankle - knee);
        const across = clamp(x - mix(kneeX, heelX, t), -footRadius, footRadius);
        return [x + mix(kneeOffset, dx, t), y + (kneeLift - rotation * across) * (1 - t)];
      }

      return [x + dx, y];
    };
  });

  return (x, y, joint) => {
    if (y <= thigh) return torso(x, y, joint);
    const blend = smoothstep(stance.split - stance.bridge, stance.split + stance.bridge, x);
    const left = legs[0](x, y);
    const right = legs[1](x, y);
    const px = mix(left[0], right[0], blend);
    const py = mix(left[1], right[1], blend);
    if (y >= knee) return [px, py];
    const [tx, ty] = torso(x, y);
    const amount = smoothstep(thigh, knee, y);
    return [mix(tx, px, amount), mix(ty, py, amount)];
  };
}

export const bodyPlugin = {
  id: 'articulated-body',
  domain: 'rig',
  apiVersion: 1,
  layerIds: ['01', '03'],
  create({ rig, images, createCanvas }) {
    const tail = createTailMesh(rig, images?.['01'], createCanvas);
    let motion = articulateMotion();
    let simulated;
    let point;
    const source = bakeShoes(rig, images?.['03'], createCanvas);
    const body = mapMesh(makeBodyMesh(rig, source), (px, py) => point(px, py));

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
        point = makeStanceMap(rig.body, makeBodyMap(rig.body, motion, frame.time));
        const [pivotX, pivotY] = rig.body.neck;
        const [attachedX, attachedY] = point(pivotX, pivotY);
        const dx = attachedX - pivotX;
        const dy = attachedY - pivotY;
        const rotation = motion.lean.value * 0.037;
        // The long locks rest on the shoulders, not on the projecting front
        // of the collar. Let their ends settle closer to the spine.
        const [spineX] = point(pivotX, pivotY, true);
        const depthShift = attachedX - spineX;
        const sine = Math.sin(rotation);
        const cosine = Math.cos(rotation);
        return {
          body: {
            dx, dy, rotation, pivotX, pivotY,
            headPoint(x, y) {
              const px = x - pivotX;
              const py = y - pivotY;
              const drape = depthShift * smoothstep(pivotY, rig.body.waist, y);
              return [attachedX + px * cosine - py * sine - drape, attachedY + px * sine + py * cosine];
            },
          },
        };
      },
      buildFrame() {
        return [
          { layer: '01', order: 10, topologyId: 'tail', source: tail.source, uvRegion: tail.uvRegion, mesh: tail.build(motion, (x, y) => point(x, y, true)) },
          { layer: '03', order: 30, topologyId: 'body', source, mesh: body.update() },
        ];
      },
      dispose() {
        if (source) source.width = 0;
        if (tail.source) tail.source.width = 0;
      },
    };
  },
};
