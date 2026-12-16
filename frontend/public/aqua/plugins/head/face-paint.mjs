/* global Path2D */
const mix = (a, b, t) => a + (b - a) * t;
const between = (first, second, amount) =>
  first.map((p, index) => p.map((v, axis) => mix(v, second[index][axis], amount)));
const tip = curve => curve[3];

function cubic(path, curve) {
  path.bezierCurveTo(...curve[1], ...curve[2], ...curve[3]);
}

function pointAt([a, b, c, d], t) {
  const s = 1 - t;
  return [
    s ** 3 * a[0] + 3 * s * s * t * b[0] + 3 * s * t * t * c[0] + t ** 3 * d[0],
    s ** 3 * a[1] + 3 * s * s * t * b[1] + 3 * s * t * t * c[1] + t ** 3 * d[1],
  ];
}

function opening(upper, lower) {
  const shape = new Path2D();
  shape.moveTo(...upper[0]);
  cubic(shape, upper);
  cubic(shape, [...lower].reverse());
  shape.closePath();
  return shape;
}

function verticalGradient(ctx, y, height, stops) {
  const brush = ctx.createLinearGradient(0, y, 0, y + height);
  for (const [offset, color] of stops) brush.addColorStop(offset, color);
  return brush;
}

function drawCrease(ctx, eye, upper, blink) {
  const [, y] = eye.rect;
  const crease = upper.map(([x, atY], index) => [
    mix(x, eye.anchor, 0.12),
    atY - eye.crease * (index === 0 || index === 3 ? 0.35 : 1),
  ]);
  ctx.globalAlpha = 0.75 - blink * 0.30;
  const highlight = ctx.createLinearGradient(crease[0][0], y, tip(crease)[0], y);
  highlight.addColorStop(0, '#cb736200');
  highlight.addColorStop(0.55, '#bf6256ac');
  highlight.addColorStop(1, '#ba665a00');
  ctx.beginPath();
  ctx.moveTo(...crease[0]);
  cubic(ctx, crease);
  ctx.strokeStyle = highlight;
  ctx.lineWidth = eye.stroke * 1.3;
  ctx.stroke();
  ctx.globalAlpha = 1;
}

function drawLashes(ctx, eye, upper, lower, blink) {
  const [, y, , height] = eye.rect;
  const width = mix(eye.lashWidth, eye.lashWidth * 0.52, blink);
  const [outer, inner] = eye.outer === 'left' ? [0, 3] : [3, 0];
  const direction = eye.outer === 'left' ? -1 : 1;
  const ink = upper.map(([x, atY], index) => {
    if (index === outer) return [x + direction * eye.wing * (1 - blink * 0.3), atY - width * 0.4];
    if (index === inner) return [x - direction * width * 0.08, atY - width * 0.25];
    return [x, atY - width];
  });
  const lashes = new Path2D();
  lashes.moveTo(...upper[0]);
  cubic(lashes, upper);
  lashes.lineTo(...tip(ink));
  cubic(lashes, [...ink].reverse());
  lashes.closePath();
  ctx.fillStyle = verticalGradient(ctx, y + height * 0.18, height * 0.70, [
    [0, '#252244'], [0.35, '#191020'], [0.65, '#301522'], [1, '#6b302c'],
  ]);
  ctx.fill(lashes);
  ctx.strokeStyle = '#39212c';
  ctx.lineWidth = eye.stroke * 0.68;
  ctx.beginPath();
  ctx.moveTo(...upper[0]);
  cubic(ctx, upper);
  ctx.stroke();

  for (const [distance, size] of eye.flicks) {
    const t = outer === 0 ? distance : 1 - distance;
    const [x, root] = pointAt(ink, t);
    const span = eye.wing * size * (1 - blink * 0.45);
    const curl = blink * span * 0.5;
    const lash = new Path2D();
    lash.moveTo(x - direction * width * 0.27, root + width * 0.42);
    lash.quadraticCurveTo(x + direction * span * 0.43, root - span * 0.28, x + direction * span, root - span * 0.54 + curl);
    lash.quadraticCurveTo(x + direction * span * 0.52, root + span * 0.10, x + direction * width * 0.42, root + width * 0.48);
    ctx.fill(lash);
  }

  if (blink >= 0.91) return;
  const rim = ctx.createLinearGradient(lower[0][0], y, tip(lower)[0], y);
  rim.addColorStop(0, '#b4735f15');
  rim.addColorStop(0.56, '#a0584b92');
  rim.addColorStop(1, '#bd756326');
  ctx.globalAlpha = 1 - blink;
  ctx.strokeStyle = rim;
  ctx.lineWidth = eye.stroke;
  ctx.beginPath();
  ctx.moveTo(...lower[0]);
  cubic(ctx, lower);
  ctx.stroke();
  ctx.globalAlpha = 1;
}

export function paintEye(target, eye, source, { blink, gazeX, gazeY, yaw = 0 }, [originX, originY] = [0, 0]) {
  const { context: ctx, rect: [x, y, width, height] } = target;
  ctx.clearRect(x, y, width, height);
  const eased = blink ** 0.85;
  const upper = between(eye.upper, eye.closed, eased);
  const lower = between(eye.lower, eye.closed, eased);
  const aperture = opening(upper, lower);
  drawCrease(ctx, eye, upper, eased);

  if (blink < 0.995) {
    ctx.save();
    ctx.clip(aperture);
    ctx.fillStyle = verticalGradient(ctx, y + height * 0.23, height * 0.7, [
      [0, '#aaa1c6'], [0.28, '#dcd3e7'], [0.54, '#fffefd'], [1, '#fff9f6'],
    ]);
    ctx.fillRect(x, y, width, height);
    const [sx, sy, sw, sh] = eye.iris;
    // The iris rotates in its socket. Its visible disc stays rounder than
    // the receding lid opening and is clipped by the actual animated rim.
    const away = Math.max(0, eye.outer === 'right' ? yaw : -yaw);
    const irisWidth = sw * (1 + 0.28 * away * away);
    const ix = sx + eye.travel[0] * gazeX + (sw - irisWidth) / 2;
    const iy = sy + eye.travel[1] * gazeY + eye.blinkGlobe * eased;
    ctx.drawImage(source, sx - originX, sy - originY, sw, sh, ix, iy, irisWidth, sh);
    const shine = verticalGradient(ctx, y + height * 0.27 + height * 0.28 * eased, height * 0.45, [
      [0, '#33276550'], [0.4, '#33276512'], [1, '#33276500'],
    ]);
    ctx.fillStyle = shine;
    ctx.fillRect(x, y, width, height);
    ctx.restore();
  }
  drawLashes(ctx, eye, upper, lower, eased);
}

export function paintBrow(target, brow, { blink, gazeY, speech }) {
  const { context: ctx, rect: [x, y, width, height] } = target;
  ctx.clearRect(x, y, width, height);
  ctx.save();
  ctx.translate(0, brow.lift * (gazeY * 0.27 - speech * 0.32 + blink * 0.15));
  ctx.fillStyle = verticalGradient(ctx, y + height * 0.1, height * 0.8, [
    [0, '#243a80'], [0.55, '#3858a3'], [1, '#556b9b'],
  ]);
  ctx.fill(new Path2D(brow.path));
  ctx.restore();
}

export function paintMouth(target, mouth, speech, smile = 0) {
  const { context: ctx, rect: [x, y, width, height] } = target;
  ctx.clearRect(x, y, width, height);
  const [middle, lip] = mouth.anchor;
  const half = mouth.halfWidth * (1 - speech * 0.17 + smile * 0.13);
  const open = mouth.openHeight * speech ** 0.85;
  const downturn = mouth.smile * (1 + smile * 0.72);
  const form = new Path2D();
  form.moveTo(middle - half, lip);
  form.bezierCurveTo(middle - half * 0.55, lip + downturn - open * 0.44, middle + half * 0.54, lip + downturn - open * 0.44, middle + half, lip - 1);
  form.bezierCurveTo(middle + half * 0.68, lip + downturn + open, middle - half * 0.58, lip + downturn + open, middle - half, lip);
  form.closePath();
  ctx.fillStyle = verticalGradient(ctx, lip - open * 0.44, downturn + open * 1.34, [
    [0, '#491e29'], [0.64, '#65323c'], [1, '#a87870'],
  ]);
  ctx.fill(form);
  ctx.strokeStyle = '#88463e';
  ctx.lineWidth = mouth.stroke;
  ctx.lineJoin = 'round';
  ctx.stroke(form);

  if (speech <= 0.20) return;
  ctx.save();
  ctx.clip(form);
  ctx.fillStyle = '#e98d95';
  ctx.beginPath();
  ctx.ellipse(middle + half * 0.15, lip + downturn + open * 0.69, half * 0.59, open * 0.43, -0.10, 0, Math.PI * 2);
  ctx.fill();
  ctx.fillStyle = '#fff0e5';
  ctx.fillRect(middle - half * 0.82, lip - open, half * 1.64, open * 0.93);
  ctx.restore();
}
