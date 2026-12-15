const radians = Math.PI / 180;
const identity = (x, y) => [x, y];

export function smoothstep(from, to, value) {
  const t = Math.min(1, Math.max(0, (value - from) / (to - from)));
  return t * t * (3 - 2 * t);
}

// The artwork is the camera's front projection. Lift its UVs onto a curved
// surface by first undoing the front perspective at each authored depth.
export function makeProjection({ pivot, focalLength, yawDegrees }, yaw, headPoint = identity) {
  const angle = yaw * yawDegrees * radians;
  const cosine = Math.cos(angle);
  const sine = Math.sin(angle);
  const [originX, originY] = pivot;

  return (x, y, depth, follow = 1) => {
    const lift = 1 - depth / focalLength;
    const localX = (x - originX) * lift;
    const localY = (y - originY) * lift;
    const rotatedX = localX * cosine + depth * sine;
    const rotatedZ = depth * cosine - localX * sine;
    const lens = focalLength / (focalLength - rotatedZ);
    return headPoint(
      x + (originX + rotatedX * lens - x) * follow,
      y + (originY + localY * lens - y) * follow,
    );
  };
}

export function depthAt({ center, radius, foundation, rise }, x, y) {
  const longitude = (x - center[0]) / radius[0];
  const latitude = (y - center[1]) / radius[1];
  const dome = Math.exp(-1.44 * (longitude * longitude + latitude * latitude));
  return foundation + rise * dome;
}

export function surfaceMesh(rect, step = 26) {
  const [x, y, width, height] = rect;
  const columns = Math.max(3, Math.ceil(width / step));
  const rows = Math.max(3, Math.ceil(height / step));
  const stride = columns + 1;
  const count = stride * (rows + 1);
  const positions = new Float32Array(count * 2);
  const uvs = new Float32Array(count * 2);
  const indices = new Uint16Array(columns * rows * 6);

  for (let row = 0; row <= rows; row++) {
    for (let column = 0; column <= columns; column++) {
      const vertex = (row * stride + column) * 2;
      uvs[vertex] = column / columns;
      uvs[vertex + 1] = row / rows;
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
    update(project) {
      for (let index = 0; index < uvs.length; index += 2) {
        const [screenX, screenY] = project(x + uvs[index] * width, y + uvs[index + 1] * height);
        positions[index] = screenX;
        positions[index + 1] = screenY;
      }
    },
  };
}

export function followHair({ strandRoot, strandTip, tipFollow }, y) {
  return 1 - (1 - tipFollow) * smoothstep(strandRoot, strandTip, y);
}
