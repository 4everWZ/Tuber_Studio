import { paintBrow, paintEye, paintMouth } from './face-paint.mjs';
import { depthAt, followHair, makeProjection, smoothstep, surfaceMesh } from './surface.mjs';
import { defaultCanvas, healFeatures, paintNeck, paintSource, paintUnderlay, texture, trimTexture } from './textures.mjs';

const STATIC = Object.freeze({ yaw: 0, blink: 0, gazeX: 0, gazeY: 0, speech: 0 });
const identity = (x, y) => [x, y];

function layer(target, order, step, project, dynamic = false) {
  const mesh = surfaceMesh(target.rect, step);
  return {
    mesh,
    source: target.canvas,
    order,
    textureRevision: dynamic ? 0 : undefined,
    project,
  };
}

function expressionPose(pose) {
  // Quantize small signal changes below a subpixel of movement to avoid
  // uploading identical expression textures from the host each frame.
  const quantize = value => Math.round(value * 120) / 120;
  return {
    blink: quantize(pose.blink ?? 0),
    gazeX: quantize(pose.gazeX ?? 0),
    gazeY: quantize(pose.gazeY ?? 0),
    speech: quantize(pose.speech ?? 0),
  };
}

function bindHead(config, images, createCanvas) {
  const rear = texture(createCanvas, config.back.rect);
  paintUnderlay(rear, config.back.underpaint);
  paintSource(rear, images['02']);
  const neck = texture(createCanvas, config.neck.rect);
  paintNeck(neck, config.neck);
  const ears = config.ears.map(ear => {
    const target = texture(createCanvas, ear.rect);
    paintUnderlay(target, ear.underpaint);
    paintSource(target, images['04'], ear.mask);
    return layer(target, 37, 18, (project, x, y) => project(x, y, depthAt(ear.depth, x, y)));
  });
  const face = texture(createCanvas, config.face.rect, { willReadFrequently: true });
  paintSource(face, images['04'], config.face.mask);
  healFeatures(face, [...config.eyes, ...config.brows, config.mouth], createCanvas);
  trimTexture(face, config.face.mask);
  const faceProject = (project, x, y) => project(x, y, depthAt(config.face.depth, x, y));

  const eyes = config.eyes.map(eye => {
    const target = texture(createCanvas, eye.rect);
    return {
      command: layer(target, 44, 9, faceProject, true),
      paint: pose => paintEye(target, eye, images['05'], pose),
    };
  });
  const brows = config.brows.map(brow => {
    const target = texture(createCanvas, brow.rect);
    return {
      command: layer(target, 44, 9, faceProject, true),
      paint: pose => paintBrow(target, brow, pose),
    };
  });
  const mouth = texture(createCanvas, config.mouth.rect);
  const mouthCommand = layer(mouth, 44, 9, faceProject, true);

  const fore = texture(createCanvas, config.fore.rect);
  paintSource(fore, images['06']);
  const commands = [
    layer(rear, 20, 22, (project, x, y) => project(
      x, y, depthAt(config.back.depth, x, y), followHair(config.back, y),
    )),
    layer(neck, config.neck.order ?? 25, 13, (project, x, y) => project(
      x, y, config.neck.depth, 1 - smoothstep(config.neck.rect[1], config.neck.floor, y),
    )),
    ...ears,
    layer(face, 40, 13, faceProject),
    ...eyes.map(eye => eye.command),
    ...brows.map(brow => brow.command),
    mouthCommand,
    layer(fore, 60, 19, (project, x, y, time) => {
      const tuft = 1 - smoothstep(config.fore.tuft.tipY, config.fore.tuft.rootY, y);
      const bend = Math.sin(time * 3.4) * tuft * tuft * config.fore.tuft.sway;
      const depth = depthAt(config.fore.depth, x, y) + config.fore.tuft.depth * tuft;
      return project(x + bend, y, depth, followHair(config.fore, y));
    }),
  ];

  let previous = {};
  return {
    buildFrame({ time = 0, pose = STATIC, body }) {
      const next = expressionPose(pose);
      if (next.blink !== previous.blink || next.gazeX !== previous.gazeX || next.gazeY !== previous.gazeY) {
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
      if (next.speech !== previous.speech) {
        paintMouth(mouth, config.mouth, next.speech);
        mouthCommand.textureRevision++;
      }
      previous = next;

      const project = makeProjection(config.camera, pose.yaw ?? 0, body?.headPoint ?? identity);
      for (const command of commands) {
        command.mesh.update((x, y) => command.project(project, x, y, time));
      }
      return commands;
    },
  };
}

export const headPlugin = {
  id: 'layered-head',
  domain: 'rig',
  apiVersion: 1,
  layerIds: ['02', '04', '05', '06'],
  create({ rig, images, createCanvas = defaultCanvas }) {
    if (!rig.head) throw new Error('Avatar form has no head rig');
    return bindHead(rig.head, images, createCanvas);
  },
};
