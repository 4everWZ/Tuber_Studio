/* global OffscreenCanvas, document, Path2D */
export function defaultCanvas(width, height) {
  if (typeof OffscreenCanvas !== 'undefined') return new OffscreenCanvas(width, height);
  return Object.assign(document.createElement('canvas'), { width, height });
}

export function texture(createCanvas, rect, options) {
  const [x, y, width, height] = rect;
  const canvas = createCanvas(width, height);
  const context = canvas.getContext('2d', options);
  if (!context) throw new Error('Avatar head textures need a Canvas2D context');
  context.translate(-x, -y);
  return { canvas, context, rect };
}

export function paintSource(target, source, mask) {
  const { context, rect: [x, y, width, height] } = target;
  context.save();
  if (mask) context.clip(new Path2D(mask));
  context.drawImage(source, x, y, width, height, x, y, width, height);
  context.restore();
}

function skinPixel(pixels, offset) {
  const red = pixels[offset];
  const green = pixels[offset + 1];
  const blue = pixels[offset + 2];
  // Skip the original ink, sclera, eyeliner and transparent iris cutouts.
  return pixels[offset + 3] > 246 && red >= 220 && green >= 165
    && red - blue >= 9 && red - green >= 7;
}

function collectSkin(mask, source, width, height) {
  const samples = [];
  for (let row = 1; row < height - 1; row += 2) {
    for (let column = 1; column < width - 1; column += 2) {
      const pixel = row * width + column;
      if (mask[pixel * 4 + 3] || !skinPixel(source, pixel * 4)) continue;
      const nearby = [-2, 2, -2 * width, 2 * width].some(
        offset => mask[(pixel + offset) * 4 + 3] > 200,
      );
      if (nearby) samples.push([column, row, source[pixel * 4], source[pixel * 4 + 1], source[pixel * 4 + 2]]);
    }
  }
  return samples;
}

function interpolateSkin(samples, x, y) {
  let red = 0;
  let green = 0;
  let blue = 0;
  let total = 0;
  let edge = Infinity;
  for (const [column, row, r, g, b] of samples) {
    const distance = (column - x) ** 2 + (row - y) ** 2;
    const softened = 74 + distance;
    const weight = 1 / (softened * softened);
    edge = Math.min(edge, distance);
    red += weight * r;
    green += weight * g;
    blue += weight * b;
    total += weight;
  }
  return { red: red / total, green: green / total, blue: blue / total, edge };
}

// Reconstruct the skin below features that were flattened into the cutout.
// The masks cover their ink and cutout sclera. A 2D estimate from the adjacent
// skin gives continuous cheek shading when the new eyelid is fully closed.
export function healFeatures(target, features, createCanvas) {
  const [baseX, baseY] = target.rect;
  for (const { rect, mask } of features) {
    const [x, y, width, height] = rect;
    const patch = texture(createCanvas, rect, { willReadFrequently: true });
    patch.context.fill(new Path2D(mask));
    const maskData = patch.context.getImageData(0, 0, width, height).data;
    patch.canvas.width = 0;
    const cured = target.context.getImageData(x - baseX, y - baseY, width, height);
    const pixels = cured.data;
    const samples = collectSkin(maskData, pixels, width, height);
    if (!samples.length) continue;
    for (let row = 0; row < height; row++) {
      for (let column = 0; column < width; column++) {
        const offset = (row * width + column) * 4;
        const area = maskData[offset + 3] / 255;
        if (!area) continue;
        const { red, green, blue, edge } = interpolateSkin(samples, column, row);
        const skin = skinPixel(pixels, offset);
        const blend = skin ? area * Math.min(1, Math.sqrt(edge) / 8) : area;
        const opacity = pixels[offset + 3] / 255 * (1 - blend);
        const alpha = opacity + blend;
        pixels[offset] = (red * blend + pixels[offset] * opacity) / alpha;
        pixels[offset + 1] = (green * blend + pixels[offset + 1] * opacity) / alpha;
        pixels[offset + 2] = (blue * blend + pixels[offset + 2] * opacity) / alpha;
        pixels[offset + 3] = alpha * 255;
      }
    }
    target.context.putImageData(cured, x - baseX, y - baseY);
  }
}


export function trimTexture(target, mask) {
  const { context } = target;
  context.save();
  context.globalCompositeOperation = 'destination-in';
  context.fill(new Path2D(mask));
  context.restore();
}

export function paintUnderlay(target, config) {
  const { context } = target;
  if (!config) return;
  const { path, axis: [left, right, y], shades } = config;
  const shadow = context.createLinearGradient(left, y, right, y);
  for (const [offset, color] of shades) shadow.addColorStop(offset, color);
  context.fillStyle = shadow;
  context.fill(new Path2D(path));
}

export function paintNeck(target, config) {
  const { context } = target;
  const [x, y, width, height] = target.rect;
  const skin = context.createLinearGradient(x, y, x + width, y + height);
  for (const [offset, color] of config.shades) skin.addColorStop(offset, color);
  const shape = new Path2D(config.path);
  context.fillStyle = skin;
  context.fill(shape);
  if (config.fade) {
    context.save();
    context.globalCompositeOperation = 'destination-in';
    const opacity = context.createLinearGradient(x, config.fade[0], x, config.fade[1]);
    opacity.addColorStop(0, '#000');
    opacity.addColorStop(1, '#0000');
    context.fillStyle = opacity;
    context.fillRect(x, y, width, height);
    context.restore();
  }
  if (!config.outline) return;
  context.strokeStyle = config.outline;
  context.lineWidth = config.lineWidth;
  context.stroke(shape);
}
