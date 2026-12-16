const radians = Math.PI / 180;
const identity = (x, y) => [x, y];

export function smoothstep(from, to, value) {
  const t = Math.min(1, Math.max(0, (value - from) / (to - from)));
  return t * t * (3 - 2 * t);
}

// Orthographic sections in rig units. The sagittal pivot travels with the
// spine. Yaw belongs to the head alone; the body supplies the neck attachment.
export function makeProjection(camera, yaw, headPoint = identity, { pitch = 0, ear = 0 } = {}, collarPoint = headPoint) {
  const { pivot: [ox, oy], radius: r, cheek, chin, earRoot } = camera;
  const angle = yaw * camera.yawDegrees * radians;
  const c = Math.cos(angle), s = Math.sin(angle);
  const nod = pitch * camera.pitchDegrees * radians;
  const cp = Math.cos(nod), sp = Math.sin(nod);
  const finCos = Math.cos(ear * .29), finSin = Math.sin(ear * .29);

  // A rounded cheek section with a recessed jaw. Preserve the transverse
  // width of the cheek exposed in three-quarter view around the near eye.
  function skull(x, y) {
    const u = Math.min(1.1, Math.abs(x / r));
    const v = Math.min(1.15, Math.abs(y / r) / chin);
    return r * (cheek - 0.238 * u * u - (y < 0 ? 0.18 : 0.245) * v * v);
  }

  function project(x, y, depth, follow = 1, neck = false, surface) {
    const px = x - ox, py = y - oy;
    const part = surface?.part;
    let dx, dy;
    if (part === 'skin') {
      const z = skull(px, py);
      dx = px * (c - 1) * 0.67 + (z * cp - py * sp * 0.34) * s;
      dy = py * (cp - 1) + z * sp - (1 - c) * r * 0.14 * smoothstep(0.5, chin, py / r);
    } else if (part === 'hair') {
      // Separate the fringe from the hanging locks. At the crown the hair
      // follows the skull. Below the cheek, gravity progressively takes over.
      const u = px / r;
      const cap = 1 - smoothstep(-1.43, -0.40, py / r);
      const strand = smoothstep(0.36, 1.44, py / r);
      const roll = 0.53 - cap * 0.33 - strand * 0.1;
      const z = r * (0.98 - 0.435 * (Math.hypot(u, 0.1) - 0.1));
      const root = z * (1 - cap * 0.88) + cap * 0.31 * r;
      dx = px * (c - 1) * roll + (root - strand * r * 0.30) * s * cp;
      dy = py * (cp - 1) + root * sp - (1 - c) * r * 0.10 * (1 - cap);
    } else if (part === 'rear') {
      // The silhouette of the back of the skull remains round in profile.
      dx = s * depth * 0.36 + px * (c - 1) * 0.09;
      dy = sp * depth * 0.31;
    } else if (part === 'ear') {
      const side = Math.sign(surface.depth.center[0] - ox);
      const radial = px - side * earRoot;
      const spread = Math.max(0.20, c - side * s * 0.70);
      dx = side * earRoot * (c - 1) + radial * (spread - 1) - r * 0.25 * s;
      dy = -0.12 * r * sp;
      // Rotate around the projected attachment, leaving the skull in place.
      dx += radial * spread * (finCos - 1) + side * py * finSin;
      dy += py * (finCos - 1) - side * radial * spread * finSin;
    } else if (neck || part === 'neck') {
      const [ax, ay] = headPoint(x + depth * s, y + depth * sp * 0.4);
      const [bx, by] = collarPoint(x, y);
      return [bx + (ax - bx) * follow, by + (ay - by) * follow];
    } else {
      dx = px * (c - 1) + depth * s;
      dy = py * (cp - 1) + depth * sp;
    }
    return headPoint(x + dx * follow, y + dy * follow);
  }

  // Eyes and lips ride rigid local tangent planes. Keep iris, lids and lashes
  // together, with symmetric foreshortening around the projected socket.
  project.feature = ({ part, anchor: [x, y] }) => {
    const px = x - ox, py = y - oy;
    const z = skull(px, py) - (part === 'mouth' ? 0 : (1 - c) * 0.235 * r);
    const facing = Math.sign(px) * s;
    const horizontal = part === 'mouth' ? c * 0.59 + 0.41
      : Math.min(1.015, 0.52 + c * 0.48 - 0.217 * facing);
    const vertical = cp * (1 - Math.max(0, facing) * 0.115);
    const tx = ox + px * (0.21 + 0.79 * c) + (z * cp - py * sp * 0.34) * s;
    const ty = oy + py * cp + z * sp;
    return (u, v) => headPoint(tx + (u - x) * horizontal, ty + (v - y) * vertical);
  };
  return project;
}

export function depthAt({ center, radius, foundation, rise }, x, y) {
  const longitude = (x - center[0]) / radius[0];
  const latitude = (y - center[1]) / radius[1];
  const dome = Math.exp(-1.44 * (longitude * longitude + latitude * latitude));
  return foundation + rise * dome;
}

export function surfaceMesh(rect, step = 26, surface = {}) {
  const [x, y, width, height] = rect;
  const columns = Math.max(3, Math.ceil(width / step));
  const rows = Math.max(3, Math.ceil(height / step));
  const stride = columns + 1;
  const count = stride * (rows + 1);
  const positions = new Float32Array(count * 2);
  const uvs = new Float32Array(count * 2);
  const indices = new Uint16Array(columns * rows * 6);
  // Bind depth to the original drawing. Only yaw, body and tuft motion vary
  // per frame. Use the same rounded UVs as the texture sampler.
  const { depth = 0, tuft } = surface;
  const depths = new Float64Array(count);
  const follow = new Float64Array(rows + 1);
  const tuftWeights = new Float64Array(rows + 1);

  for (let row = 0; row <= rows; row++) {
    const py = y + Math.fround(row / rows) * height;
    follow[row] = surface.strandRoot != null ? followHair(surface, py)
      : surface.floor != null ? 1 - smoothstep(y, surface.floor, py) : 1;
    if (tuft) tuftWeights[row] = 1 - smoothstep(tuft.tipY, tuft.rootY, py);
    for (let column = 0; column <= columns; column++) {
      const vertex = (row * stride + column) * 2;
      uvs[vertex] = column / columns;
      uvs[vertex + 1] = row / rows;
      const px = x + uvs[vertex] * width;
      const base = typeof depth === 'number' ? depth : depthAt(depth, px, py);
      depths[vertex / 2] = tuft ? base + tuft.depth * tuftWeights[row] : base;
    }
  }

  let offset = 0;
  for (let row = 0; row < rows; row++) {
    for (let column = 0; column < columns; column++) {
      const top = row * stride + column;
      const bottom = top + stride;
      indices.set([top, top + 1, bottom, top + 1, bottom + 1, bottom], offset);
      offset += 6;
    }
  }

  return {
    positions,
    uvs,
    indices,
    update(project, time = 0) {
      const projectPoint = surface.anchor ? project.feature(surface) : project;
      const wave = tuft ? Math.sin(time * 3.4) : 0;
      let index = 0;
      for (let row = 0; row <= rows; row++) {
        const py = y + uvs[index + 1] * height;
        const weight = tuftWeights[row];
        const bend = tuft ? wave * weight * weight * tuft.sway : 0;
        for (let column = 0; column <= columns; column++, index += 2) {
          const px = x + uvs[index] * width + bend;
          const [screenX, screenY] = projectPoint(px, py, depths[index / 2], follow[row], surface.floor != null, surface);
          positions[index] = screenX;
          positions[index + 1] = screenY;
        }
      }
    },
  };
}

export function followHair({ strandRoot, strandTip, tipFollow }, y) {
  return 1 - (1 - tipFollow) * smoothstep(strandRoot, strandTip, y);
}
