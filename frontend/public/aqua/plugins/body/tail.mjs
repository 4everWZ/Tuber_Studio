import { clamp, mix, smoothstep } from '../../packages/engine/mesh.mjs';

const RAD = Math.PI / 180;
const COLUMNS = 24;

// Smoothly interpolate nonuniform landmarks in the atlas. The spine and the
// notch share u=0 even where the painted silhouette bends away from that line.
function interpolate(knots, values, coordinate) {
  let i = 0;
  while (i < knots.length - 2 && coordinate > knots[i + 1]) i++;
  const a = Math.max(i - 1, 0);
  const b = Math.min(i + 2, knots.length - 1);
  const width = knots[i + 1] - knots[i];
  const t = (coordinate - knots[i]) / width;
  const start = (values[i + 1] - values[a]) * width / (knots[i + 1] - knots[a]);
  const end = (values[b] - values[i]) * width / (knots[b] - knots[i]);
  return mix(values[i], values[i + 1], t * t * (3 - 2 * t))
    + t * (1 - t) * ((1 - t) * start - t * end);
}

// A projected ventral patch belongs to the same UV surface as the rest
// of the tail. Bind once, never paint a screen-space overlay during motion.
function bindVentral(ctx, [left, top], { sample, profile }) {
  const levels = profile.map(([y]) => y);
  const edges = [1, 2, 3].map(i => profile.map(row => row[i]));
  const x0 = Math.min(...edges[0]);
  const width = Math.max(...edges[2]) - x0 + 1;
  const height = levels.at(-1) - levels[0] + 1;
  const light = ctx.getImageData(sample[0] - left, sample[1] - top, 1, 1).data;
  const patch = ctx.getImageData(x0 - left, levels[0] - top, width, height);
  for (let j = 0; j < height; j++) {
    const y = levels[0] + j;
    const [lo, mid, hi] = edges.map(edge => interpolate(levels, edge, y));
    const fade = smoothstep(levels[0], levels[3], y);
    for (let x = Math.max(x0, Math.ceil(lo)); x < Math.min(hi, x0 + width); x++) {
      const offset = 4 * (j * width + x - x0);
      const edge = Math.min(x - lo, hi - x);
      const t = Math.abs(x - mid) / Math.max(1, x < mid ? mid - lo : hi - mid);
      const weight = fade * smoothstep(0, Math.min(12, (hi - lo) * 0.3), edge);
      for (let channel = 0; channel < 3; channel++) {
        const shade = light[channel] - t * t * [52, 44, 17][channel];
        patch.data[offset + channel] = mix(patch.data[offset + channel], shade, weight);
      }
    }
  }
  ctx.putImageData(patch, x0 - left, levels[0] - top);
}

// A fore-lobe occlusion line painted into an oblique view can cross the
// repositioned peduncle. Reconstruct just that strip of the bound material
// from the colours on either side. Keep alpha and the original asset intact.
function bindMaterial(rig, image, createCanvas) {
  const seam = rig.body.tail.occlusion;
  const region = rig.textureRegions?.['01'];
  if (!region || !image || !createCanvas) return;
  const [left, top, right, bottom] = region;
  const canvas = createCanvas(right - left, bottom - top);
  const ctx = canvas.getContext('2d');
  if (!seam) {
    // Bake the same authored region that the renderer used to crop at upload.
    ctx.imageSmoothingQuality = 'high';
    ctx.drawImage(image, left, top, canvas.width, canvas.height, 0, 0, canvas.width, canvas.height);
    if (rig.body.tail.ventral) bindVentral(ctx, region, rig.body.tail.ventral);
    return canvas;
  }
  ctx.drawImage(image, -left, -top);
  const { x, y, spacing, above, below } = seam;
  const width = (y.length - 1) * spacing + 1;
  const start = Math.min(...y) - above;
  const height = Math.max(...y) + below - start + 1;
  const strip = ctx.getImageData(x - left, start - top, width, height);
  const knots = y.map((_, index) => index * spacing);
  const data = strip.data;
  for (let column = 0; column < width; column++) {
    const line = Math.round(interpolate(knots, y, column)) - start;
    const amount = smoothstep(0, 32, column) * smoothstep(0, 26, width - column);
    const from = ((line - above) * width + column) * 4;
    const to = ((line + below) * width + column) * 4;
    for (let row = 1; row < above + below; row++) {
      const offset = from + row * width * 4;
      for (let channel = 0; channel < 3; channel++) {
        const color = mix(data[from + channel], data[to + channel], row / (above + below));
        data[offset + channel] = mix(data[offset + channel], color, amount);
      }
    }
  }
  ctx.putImageData(strip, x - left, start - top);
  const belly = rig.body.tail.belly;
  if (belly) {
    // Aft-facing lighting is baked into the oblique view. Carry the lighter
    // ventral material around to face the camera along the new midline.
    const [notchX, notchY] = belly.notch;
    const levels = belly.profile.map(([y]) => y);
    const axis = belly.profile.map(([, x]) => x);
    const widths = belly.profile.map(([, , width]) => width);
    const [red, green, blue] = ctx.getImageData(belly.sample[0] - left, belly.sample[1] - top, 1, 1).data;
    const pigment = ctx.getImageData(0, 0, canvas.width, canvas.height);
    const colors = pigment.data;
    for (let row = levels[0]; row <= levels.at(-1); row++) {
      const center = interpolate(levels, axis, row) - left;
      const radius = interpolate(levels, widths, row);
      const opacity = smoothstep(levels[0], levels[1], row) * smoothstep(0, 39, levels.at(-1) - row);
      for (let col = Math.floor(center - radius); col < canvas.width; col++) {
        const offset = 4 * ((row - top) * canvas.width + col);
        const side = 1 - Math.abs(col - center) / radius;
        const inner = smoothstep(0, 1, side);
        const notch = smoothstep(0, 6, notchY - row) * smoothstep(0, 8, 12 - Math.abs(col + left - notchX));
        const shade = smoothstep(0, 85, col + left - notchX) * smoothstep(0, 110, row - notchY + 185);
        const pigmentWeight = Math.max(notch, smoothstep(110, 185, colors[offset + 2]));
        const light = opacity * pigmentWeight * Math.max(0.9 * inner, 0.19 * shade);
        colors[offset] = mix(colors[offset], red, light);
        colors[offset + 1] = mix(colors[offset + 1], green, light);
        colors[offset + 2] = mix(colors[offset + 2], blue, light);
      }
    }
    ctx.putImageData(pigment, 0, 0);
  }
  return canvas;
}

function bindSurface(rig, source) {
  const [left, top] = source ? rig.textureRegions['01'] : [0, 0];
  const { width, height } = source ?? rig;
  const { sections, halfSpan, peduncle } = rig.body.tail;
  const distances = sections.map(([s]) => s);
  const pitches = sections.map(([, pitch]) => pitch * RAD);
  const yaws = sections.map(([, , yaw]) => yaw * RAD);
  const rows = [];
  for (let i = 0; i < distances.length; i++) {
    const begin = distances[i];
    const end = distances[i + 1] ?? begin;
    const steps = Math.max(1, Math.ceil((end - begin) / 22));
    for (let j = 0; j < steps; j++) {
      const s = mix(begin, end, j / steps);
      const yaw = interpolate(distances, yaws, s);
      rows.push({
        s, yaw, pitch: interpolate(distances, pitches, s),
        // Bind the actual transverse span, accounting for foreshortening.
        radius: halfSpan / Math.cos(yaw),
        middle: smoothstep(0, peduncle * 0.74, s),
        fluke: smoothstep(peduncle * 0.65, peduncle + 75, s),
        x: 0, y: 0, z: 0, angle: 0, heading: 0,
      });
    }
  }

  const stride = COLUMNS + 1;
  const positions = new Float32Array(rows.length * stride * 2);
  const uvs = new Float32Array(positions.length);
  const indices = new Uint16Array((rows.length - 1) * COLUMNS * 6);
  const lateral = [-1, -1 / 3, 0, 1 / 3, 1];
  const detailed = [-1, -2 / 3, -1 / 3, 0, 1 / 3, 2 / 3, 1];
  for (let column = 0; column <= COLUMNS; column++) {
    const u = column * 2 / COLUMNS - 1;
    const uv = sections.map(([, , , marks]) => {
      if (marks.length === 2) return [marks[0] + halfSpan * u, marks[1]];
      const knots = marks.length === 14 ? detailed : lateral;
      return [0, 1].map((axis) => interpolate(knots, marks.filter((_, k) => k % 2 === axis), u));
    });
    const xs = uv.map(([x]) => x);
    const ys = uv.map(([, y]) => y);
    for (let row = 0; row < rows.length; row++) {
      const vertex = row * stride + column;
      const s = rows[row].s;
      uvs[2 * vertex] = (interpolate(distances, xs, s) - left) / width;
      uvs[2 * vertex + 1] = (interpolate(distances, ys, s) - top) / height;
      if (column < COLUMNS && row + 1 < rows.length) {
        const offset = 6 * (row * COLUMNS + column);
        indices.set([vertex, vertex + 1, vertex + stride, vertex + 1, vertex + stride + 1, vertex + stride], offset);
      }
    }
  }
  return { rows, mesh: { positions, uvs, indices } };
}

// Coordinates in rig units: x right, y down, z away from camera. Integrate the
// tangent rather than blending displaced joints. Every interval keeps its arc
// length and the peduncle and both flukes share the same material frame.
function poseSpine(rows, root, shape, motion, body, floor, bounds) {
  const drive = (joint) => clamp(joint.value * shape.amplitude, -1.2, 1.2);
  const base = drive(motion.root);
  const bend = drive(motion.middle);
  const curl = drive(motion.fluke);
  const compliance = Math.min(1, 0.4 * shape.peduncle / shape.halfSpan);
  const roll = shape.bank * RAD + drive(motion.twist) * compliance * 0.095;
  const flex = compliance * (clamp(curl - bend, -0.9, 0.9) * 0.13 + curl * 0.065);

  const pelvis = rows[root];
  [pelvis.x, pelvis.y] = body(...shape.pelvis);
  pelvis.z = 0;
  let drop = 0;
  let reach = 0;
  for (let i = 0; i < rows.length; i++) {
    const row = rows[i];
    const { middle, fluke } = row;
    row.angle = row.pitch + mix(mix(base * 0.083, bend * 0.12, middle), curl * 0.16, fluke);
    row.heading = row.yaw + mix(mix(-base * 0.048, -bend * 0.041, middle), curl * 0.048, fluke)
      + (shape.sweep ?? 0) * mix(base, bend, middle * 0.55)
      - (shape.followPelvis ?? 0) * clamp(motion.pelvis.value, -1, 1);
    if (i > root) {
      const previous = rows[i - 1];
      const pitch = (previous.angle + row.angle) / 2;
      const ds = row.s - previous.s;
      drop += ds * Math.cos(pitch);
      reach += ds * Math.sin(pitch);
    }
  }

  // Share a ground reaction along the arc instead of clipping individual
  // vertices or scaling the tail when the pelvis descends. The contact envelope
  // includes the low side of the rolled, cupped fluke.
  const edge = rows.at(-1).radius * (Math.abs(roll) + Math.max(0, flex / 2));
  const clearance = floor - pelvis.y - edge;
  const correction = drop <= clearance ? 0 :
    Math.acos(clamp(clearance / Math.hypot(drop, reach), -1, 1)) - Math.atan2(reach, drop);
  // If the pose would leave the host canvas, turn the whole chain about
  // the pelvis toward the rear instead of squashing the outer lobe.
  let lateral = 0;
  let depth = 0;
  for (let i = root + 1; i < rows.length; i++) {
    const a = rows[i - 1];
    const b = rows[i];
    const ds = (b.s - a.s) * Math.sin((a.angle + b.angle) / 2 + correction);
    const yaw = (a.heading + b.heading) / 2;
    lateral += ds * Math.sin(yaw);
    depth += ds * Math.cos(yaw);
  }
  // Keep room for the broader transverse projection where the flukes join.
  const margin = rows.at(-1).radius + 30;
  const room = clamp(lateral, bounds[0] + margin - pelvis.x, bounds[2] - margin - pelvis.x);
  const steer = lateral === room ? 0 :
    Math.atan2(lateral, depth) - Math.asin(room / Math.hypot(lateral, depth));
  for (const row of rows) {
    row.angle += correction;
    row.heading -= steer;
  }
  for (let i = 1; i < rows.length; i++) {
    const k = i <= root ? root - i : i;
    const row = rows[k];
    const previous = rows[k + (i <= root ? 1 : -1)];
    const pitch = (previous.angle + row.angle) / 2;
    const yaw = (previous.heading + row.heading) / 2;
    const ds = row.s - previous.s;
    row.x = previous.x + ds * Math.sin(pitch) * Math.sin(yaw);
    row.y = previous.y + ds * Math.cos(pitch);
    row.z = previous.z + ds * Math.sin(pitch) * Math.cos(yaw);
  }
  return { roll, flex };
}

export function createTailMesh(rig, image, createCanvas) {
  const shape = rig.body.tail;
  const source = bindMaterial(rig, image, createCanvas);
  const { mesh, rows } = bindSurface(rig, shape.occlusion && source);
  let uvRegion;
  if (source && !shape.occlusion) {
    // Material calibration is in atlas space, so the same UVs apply after cropping.
    const [left, top, right, bottom] = rig.textureRegions['01'];
    uvRegion = [left / rig.width, top / rig.height, (right - left) / rig.width, (bottom - top) / rig.height];
  }
  const root = rows.findIndex(({ s }) => s === 0);
  const floor = rig.body.sole - shape.groundInset;
  return {
    rows, source, uvRegion,
    build(motion, body) {
      const { roll, flex } = poseSpine(rows, root, shape, motion, body, floor, rig.bounds);
      let offset = 0;
      for (const row of rows) {
        // B = (cos yaw, 0, -sin yaw), N = T cross B. Rotate B about T and
        // bend the leaf across a circular arc, preserving its transverse length.
        const cosine = Math.cos(row.heading);
        const normalX = -Math.sin(row.heading) * Math.cos(row.angle);
        const normalY = Math.sin(row.angle);
        const tilt = row.fluke * roll;
        const curvature = row.fluke * flex;
        for (let column = 0; column <= COLUMNS; column++) {
          const u = column * 2 / COLUMNS - 1;
          const halfAngle = u * curvature / 2;
          const chord = row.radius * u * (halfAngle === 0 ? 1 : Math.sin(halfAngle) / halfAngle);
          const across = chord * Math.cos(tilt + halfAngle);
          const normal = chord * Math.sin(tilt + halfAngle);
          mesh.positions[offset++] = row.x + across * cosine + normal * normalX;
          mesh.positions[offset++] = row.y + normal * normalY;
        }
      }
      return mesh;
    },
  };
}
