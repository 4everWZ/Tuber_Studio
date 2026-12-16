import { mountAvatar } from '../../packages/engine/index.mjs';
import { behaviorPlugin } from '../../plugins/behavior/index.mjs';
import { bodyPlugin } from '../../plugins/body/index.mjs';
import { headPlugin } from '../../plugins/head/index.mjs';
import { spritePetPlugin } from '../../plugins/sprite-pet/index.mjs';
import { matureBodyRig, qBodyRig } from './body.mjs';
import { matureTorso, qTorso } from './torso.mjs';
import { matureHeadRig } from './head-mature.mjs';
import { qHeadRig } from './head-q.mjs';

const layers = Object.freeze({
  '01': '01.png', '02': '02.png', '03': '03.png', '04': '04.png', '05': '05.png', '06': '06.png',
});

function enclosingRect(rectangles, padding = 0) {
  const left = Math.min(...rectangles.map(([x]) => x)) - padding;
  const top = Math.min(...rectangles.map(([, y]) => y)) - padding;
  const right = Math.max(...rectangles.map(([x, , width]) => x + width)) + padding;
  const bottom = Math.max(...rectangles.map(([, y, , height]) => y + height)) + padding;
  return [left, top, right - left, bottom - top];
}

const transient = { retain: false };

function sourcePlan(rig) {
  const head = rig.head;
  return {
    // Pass originals to the binders once so each final material is painted directly.
    '01': transient,
    '02': transient,
    '03': transient,
    '04': transient,
    // The gaze render is fractional. Keep the neighboring texels for the same filtering.
    '05': { rect: enclosingRect(head.eyes.map(eye => eye.iris), 2), retain: true },
    '06': transient,
  };
}

export const dafeiyuCharacter = {
  id: 'dafeiyu',
  displayName: 'Aqua',
  defaultForm: 'q',
  forms: {
    q: {
      width: 1752, height: 2336, bounds: [9, 35, 1629, 2235], layers,
      textureRegions: { '01': [748, 1230, 1652, 2142], '03': [305, 925, 1328, 2187] },
      spritePack: { manifest: 'sprite/manifest.json' },
      body: qBodyRig,
      torso: qTorso,
      head: qHeadRig,
    },
    mature: {
      width: 1664, height: 2496, bounds: [-60, -70, 1460, 2493], layers,
      textureRegions: { '01': [612, 1193, 1580, 2380], '03': [203, 425, 1205, 2443] },
      body: matureBodyRig,
      torso: matureTorso,
      head: matureHeadRig,
    },
  },
};

export function mountDafeiyu(canvas, options = {}) {
  return mountAvatar(canvas, {
    ...options,
    character: dafeiyuCharacter,
    plugins: options.plugins ?? [bodyPlugin, headPlugin],
    selectPlugins: options.selectPlugins ?? (({ spriteManifest }) => (
      spriteManifest ? [behaviorPlugin, spritePetPlugin] : [bodyPlugin, headPlugin]
    )),
    sourcePlan,
  });
}
