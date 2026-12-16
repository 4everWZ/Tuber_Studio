import { paintBrow, paintEye, paintMouth } from './face-paint.mjs';
import { makeProjection, surfaceMesh } from './surface.mjs';
import { continueLocks, defaultCanvas, healFeatures, paintNeck, paintSource, paintUnderlay, texture, trimTexture } from './textures.mjs';

const STATIC = Object.freeze({ yaw: 0, blink: 0, gazeX: 0, gazeY: 0, speech: 0 });
const identity = (x, y) => [x, y];

function layer(target, order, step, surface, dynamic = false) {
  const mesh = surfaceMesh(target.rect, step, surface);
  return {
    mesh,
    source: target.canvas,
    order,
    textureRevision: dynamic ? 0 : undefined,
  };
}

function expressionPose(pose) {
  // Quantize small signal changes below a subpixel of movement to avoid
  // uploading identical expression textures from the host each frame.
  const quantize = value => Math.round(value * 120) / 120;
  return {
    blink: quantize(pose.blink ?? 0),
    yaw: Math.round((pose.yaw ?? 0) * 30) / 30,
    gazeX: quantize(pose.gazeX ?? 0),
    // Let the skull take part of a large nod so the pupil stays in the lid
    // opening, including when looking diagonally down.
    gazeY: quantize((pose.gazeY ?? 0) * (1 - 0.28 * Math.abs(pose.pitch ?? 0))),
    speech: quantize(pose.speech ?? 0),
    smile: quantize(pose.smile ?? 0),
  };
}

function bindHead(config, images, createCanvas, imageOrigins) {
  const rear = texture(createCanvas, config.back.rect, { willReadFrequently: !!config.back.concealed });
  paintSource(rear, images['02']);
  continueLocks(rear, config.back.concealed);
  rear.context.globalCompositeOperation = 'destination-over';
  paintUnderlay(rear, config.back.underpaint);
  for (const lining of config.back.lining ?? []) paintUnderlay(rear, lining);
  rear.context.globalCompositeOperation = 'source-over';
  const neck = texture(createCanvas, config.neck.rect);
  paintNeck(neck, config.neck);
  const ears = config.ears.map(ear => {
    const target = texture(createCanvas, ear.rect);
    paintUnderlay(target, ear.underpaint);
    paintSource(target, images['04'], ear.mask);
    return layer(target, 37, 18, { ...ear, part: 'ear' });
  });
  const face = texture(createCanvas, config.face.rect, { willReadFrequently: true });
  paintSource(face, images['04'], config.face.mask);
  healFeatures(face, [...config.eyes, ...config.brows, config.mouth], createCanvas);
  trimTexture(face, config.face.mask);

  const iris = images['05'];
  const irisOrigin = imageOrigins['05'];
  const eyes = config.eyes.map(eye => {
    const target = texture(createCanvas, eye.rect);
    return {
      command: layer(target, 44, 9, { part: 'eye', anchor: [eye.anchor, eye.iris[1] + eye.iris[3] / 2] }, true),
      paint: pose => paintEye(target, eye, iris, pose, irisOrigin),
    };
  });
  const brows = config.brows.map(brow => {
    const target = texture(createCanvas, brow.rect);
    return {
      command: layer(target, 44, 9, { part: 'brow', anchor: [brow.rect[0] + brow.rect[2] / 2, brow.rect[1] + brow.rect[3] / 2] }, true),
      paint: pose => paintBrow(target, brow, pose),
    };
  });
  const mouth = texture(createCanvas, config.mouth.rect);
  const mouthCommand = layer(mouth, 44, 9, { part: 'mouth', anchor: config.mouth.anchor }, true);

  const fore = texture(createCanvas, config.fore.rect);
  paintSource(fore, images['06'], config.fore.mask);
  const commands = [
    layer(rear, 20, 22, { ...config.back, part: 'rear' }),
    layer(neck, config.neck.order ?? 25, 13, { ...config.neck, part: 'neck' }),
    ...ears,
    layer(face, 40, 10, { ...config.face, part: 'skin' }),
    ...eyes.map(eye => eye.command),
    ...brows.map(brow => brow.command),
    mouthCommand,
    layer(fore, 60, 13, { ...config.fore, part: 'hair' }),
  ];
  commands.forEach((command, index) => { command.topologyId = index; });

  let previous = {};
  return {
    buildFrame({ time = 0, pose = STATIC, body }) {
      const next = expressionPose(pose);
      if (next.blink !== previous.blink || next.gazeX !== previous.gazeX || next.gazeY !== previous.gazeY || next.yaw !== previous.yaw) {
        for (const eye of eyes) {
          eye.paint(next);
          eye.command.textureRevision++;
        }
      }
      if (next.blink !== previous.blink || next.gazeY !== previous.gazeY || next.speech !== previous.speech) {
        for (const brow of brows) {
          brow.paint(next);
          brow.command.textureRevision++;
        }
      }
      if (next.speech !== previous.speech || next.smile !== previous.smile) {
        paintMouth(mouth, config.mouth, next.speech, next.smile);
        mouthCommand.textureRevision++;
      }
      previous = next;

      const project = makeProjection(config.camera, pose.yaw ?? 0, body?.headPoint ?? identity, pose, body?.collarPoint);
      for (const command of commands) {
        command.mesh.update(project, time);
      }
      return commands;
    },
    dispose() {
      for (const { source } of commands) source.width = 0;
    },
  };
}

export const headPlugin = {
  id: 'layered-head',
  domain: 'rig',
  apiVersion: 1,
  layerIds: ['02', '04', '05', '06'],
  create({ rig, images, createCanvas = defaultCanvas, imageOrigins = {} }) {
    if (!rig.head) throw new Error('Avatar form has no head rig');
    return bindHead(rig.head, images, createCanvas, imageOrigins);
  },
};
