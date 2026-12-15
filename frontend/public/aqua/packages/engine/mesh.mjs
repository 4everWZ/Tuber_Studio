export const clamp = (value, min = 0, max = 1) => Math.max(min, Math.min(max, value));
export const mix = (from, to, amount) => from + (to - from) * amount;

export function smoothstep(low, high, value) {
  const t = clamp((value - low) / (high - low));
  return t * t * (3 - 2 * t);
}

export function makeGridMesh({
  x, y, width, height, columns = 1, rows = 1, imageWidth, imageHeight,
}, transform) {
  const stride = columns + 1;
  const vertexCount = stride * (rows + 1);
  if (vertexCount > 65536 || columns < 1 || rows < 1) {
    throw new RangeError('Mesh grid exceeds its 16-bit vertex capacity.');
  }
  const positions = new Float32Array(vertexCount * 2);
  const uvs = new Float32Array(positions.length);
  const indices = new Uint16Array(columns * rows * 6);
  for (let row = 0; row <= rows; row += 1) {
    for (let column = 0; column <= columns; column += 1) {
      const vertex = row * stride + column;
      const u = column / columns;
      const v = row / rows;
      const px = x + u * width;
      const py = y + v * height;
      const point = transform?.(px, py, u, v) ?? [px, py];
      positions.set(point, vertex * 2);
      uvs[vertex * 2] = px / imageWidth;
      uvs[vertex * 2 + 1] = py / imageHeight;
      if (row < rows && column < columns) {
        const offset = (row * columns + column) * 6;
        indices.set([vertex, vertex + 1, vertex + stride, vertex + 1, vertex + stride + 1, vertex + stride], offset);
      }
    }
  }
  return { positions, uvs, indices };
}

export function mapMesh(mesh, transform) {
  const { positions, uvs, indices } = mesh;
  const rest = positions.slice();
  return {
    mesh,
    update() {
      for (let index = 0; index < rest.length; index += 2) {
        const [x, y] = transform(rest[index], rest[index + 1], index / 2);
        positions[index] = x;
        positions[index + 1] = y;
      }
      return { positions, uvs, indices };
    },
  };
}
