const radians = Math.PI / 180;
const identity = (x, y) => [x, y];

export function smoothstep(from, to, value) {
  const t = Math.min(1, Math.max(0, (value - from) / (to - from)));
  return t * t * (3 - 2 * t);
}

// The artwork is the camera's front projection. Lift its UVs onto a curved
// surface by first undoing the front perspective at each authored depth.
export function makeProjection({ pivot, focalLength, yawDegrees }, yaw, headPoint = identity, { turn = 0, pitch = 0 } = {}) {
  const angle = (yaw * yawDegrees + turn * 23) * radians;
  const cosine = Math.cos(angle);
  const sine = Math.sin(angle);
  const nod = pitch * 12 * radians;
  const nodCos = Math.cos(nod);
  const nodSin = Math.sin(nod);
  const [originX, originY] = pivot;
  const radius = focalLength * 0.109;
  const surfaceWeight = smoothstep(0, 1, Math.hypot(turn, pitch * 0.8));

  return (x, y, depth, follow = 1, neck = false) => {
    const lift = 1 - depth / focalLength;
    const localX = (x - originX) * lift;
    const localY = (y - originY) * lift;
    const raisedY = localY * nodCos + depth * nodSin;
    const raisedZ = depth * nodCos - localY * nodSin;
    const rotatedX = localX * cosine + raisedZ * sine;
    const rotatedZ = raisedZ * cosine - localX * sine;
    const lens = focalLength / (focalLength - rotatedZ);
    let dx = originX + rotatedX * lens - x;
    let dy = originY + raisedY * lens - y;
    // The painted dome is steep near the temples. At grazing angles, carry
    // both the features and the fringe on a broader common skull surface.
    // Use a long lens there so the far eye stays readable in the front atlas.
    if (surfaceWeight) {
      const u = (x - originX) / radius;
      const v = (y - originY) / radius;
      const relief = depth <= 0 ? depth * 0.54 : neck ? depth
        : depth * 0.09 + radius * 0.83 * Math.exp(-0.30 * u * u - 0.17 * v * v - 0.24 * Math.max(v, 0) ** 2);
      const across = (x - originX) * (cosine - 1) + relief * sine;
      const down = (y - originY) * (nodCos - 1) + relief * nodSin;
      dx += (across - dx) * surfaceWeight;
      dy += (down - dy) * surfaceWeight;
    }
    return headPoint(x + dx * follow, y + dy * follow);
  };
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
      const wave = tuft ? Math.sin(time * 3.4) : 0;
      let index = 0;
      for (let row = 0; row <= rows; row++) {
        const py = y + uvs[index + 1] * height;
        const weight = tuftWeights[row];
        const bend = tuft ? wave * weight * weight * tuft.sway : 0;
        for (let column = 0; column <= columns; column++, index += 2) {
          const px = x + uvs[index] * width + bend;
          const [screenX, screenY] = project(px, py, depths[index / 2], follow[row], surface.floor != null);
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
