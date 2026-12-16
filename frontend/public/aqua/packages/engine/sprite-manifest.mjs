export const CORE_CLIPS = Object.freeze(['idle', 'thinking', 'listening', 'speaking', 'working', 'success']);

export const DESKTOP_CLIPS = Object.freeze([
  ...CORE_CLIPS,
  'pet_head', 'poke_body', 'tap_tail', 'drag_dangle',
  'nap', 'walk', 'sit', 'eat', 'read', 'sulk',
  'sit_in', 'sit_out', 'nap_in', 'nap_out', 'read_in', 'read_out', 'eat_in', 'eat_out',
]);

export const EMOTIONS = Object.freeze(['neutral', 'joy', 'fun', 'angry', 'sorrow', 'surprised']);

export const VISEMES = Object.freeze(['closed', 'A', 'I', 'U', 'E', 'O', 'smile', 'frown', 'surprised', 'cat']);

const FORMS = new Set(['q', 'mature']);
const PROFILES = new Set(['full', 'lite']);
const FACINGS = new Set(['front', 'three_quarter', 'side', 'back']);
const FACE_OVERLAYS = new Set(['full', 'mouth-only', 'none']);
const MIMES = new Set(['image/webp', 'image/png']);
const FILE_RE = /^[a-z0-9][a-z0-9._-]*\.(webp|png)$/;
const HIT_ZONES = ['head', 'body', 'tail'];

function isPlainObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function assertObject(value, label) {
  if (!isPlainObject(value)) throw new TypeError(`${label} must be an object.`);
}

function assertString(value, label) {
  if (typeof value !== 'string') throw new TypeError(`${label} must be a string.`);
}

function assertBoolean(value, label) {
  if (typeof value !== 'boolean') throw new TypeError(`${label} must be a boolean.`);
}

function assertFiniteNumber(value, label) {
  if (typeof value !== 'number') throw new TypeError(`${label} must be a number.`);
  if (!Number.isFinite(value)) throw new RangeError(`${label} must be finite.`);
}

function assertIntRange(value, min, max, label) {
  assertFiniteNumber(value, label);
  if (!Number.isInteger(value) || value < min || value > max) {
    throw new RangeError(`${label} must be an integer in [${min}, ${max}].`);
  }
}

function assertTuple(value, length, label) {
  if (!Array.isArray(value) || value.length !== length) {
    throw new TypeError(`${label} must be an array of length ${length}.`);
  }
  for (let i = 0; i < length; i += 1) {
    assertFiniteNumber(value[i], `${label}[${i}]`);
  }
  return value;
}

function assertEnum(value, allowed, label) {
  assertString(value, label);
  if (!allowed.has(value)) throw new RangeError(`Invalid ${label}: ${value}`);
}

function assertRectInAtlas(rect, atlas, atlasId, label) {
  const [x, y, w, h] = assertTuple(rect, 4, label);
  if (!Number.isInteger(x) || !Number.isInteger(y) || !Number.isInteger(w) || !Number.isInteger(h)) {
    throw new RangeError(`${label} must contain integer coordinates.`);
  }
  if (x < 0 || y < 0 || w <= 0 || h <= 0 || x + w > atlas.width || y + h > atlas.height) {
    throw new RangeError(`${label} [${x}, ${y}, ${w}, ${h}] exceeds atlas "${atlasId}" (${atlas.width}x${atlas.height}).`);
  }
}

function assertRectMap(record, atlas, atlasId, label) {
  assertObject(record, label);
  for (const [key, rect] of Object.entries(record)) {
    assertRectInAtlas(rect, atlas, atlasId, `${label}.${key}`);
  }
}

function validateAtlases(atlases) {
  assertObject(atlases, 'atlases');
  const entries = Object.entries(atlases);
  if (entries.length < 1 || entries.length > 64) {
    throw new RangeError('atlases must contain between 1 and 64 entries.');
  }
  for (const [id, atlas] of entries) {
    assertObject(atlas, `atlases.${id}`);
    assertString(atlas.file, `atlases.${id}.file`);
    if (atlas.file.includes('..') || atlas.file.includes('/') || atlas.file.includes('\\') || !FILE_RE.test(atlas.file)) {
      throw new RangeError(`atlases.${id}.file has invalid filename: ${atlas.file}`);
    }
    assertIntRange(atlas.width, 1, 2048, `atlases.${id}.width`);
    assertIntRange(atlas.height, 1, 2048, `atlases.${id}.height`);
    assertEnum(atlas.mime, MIMES, `atlases.${id}.mime`);
    const expectedMime = atlas.file.endsWith('.webp') ? 'image/webp' : 'image/png';
    if (atlas.mime !== expectedMime) {
      throw new RangeError(`atlases.${id}.mime (${atlas.mime}) does not match ${atlas.file}.`);
    }
  }
}

function validateFace(face, atlases) {
  if (face === undefined || face === null) return;
  assertObject(face, 'face');
  for (const [viewId, view] of Object.entries(face)) {
    assertObject(view, `face.${viewId}`);
    assertString(view.atlas, `face.${viewId}.atlas`);
    const atlas = Object.hasOwn(atlases, view.atlas) ? atlases[view.atlas] : null;
    if (!atlas) throw new RangeError(`face.${viewId}.atlas references unknown atlas: ${view.atlas}`);
    const [bw, bh] = assertTuple(view.baseSize, 2, `face.${viewId}.baseSize`);
    if (bw <= 0 || bh <= 0) throw new RangeError(`face.${viewId}.baseSize must be positive.`);
    assertTuple(view.anchor, 2, `face.${viewId}.anchor`);
    const [rx, ry] = assertTuple(view.irisRange, 2, `face.${viewId}.irisRange`);
    if (rx < 0 || ry < 0) throw new RangeError(`face.${viewId}.irisRange must be non-negative.`);
    assertRectMap(view.brows, atlas, view.atlas, `face.${viewId}.brows`);
    assertRectMap(view.eyes, atlas, view.atlas, `face.${viewId}.eyes`);
    assertRectInAtlas(view.iris, atlas, view.atlas, `face.${viewId}.iris`);
    assertRectMap(view.mouths, atlas, view.atlas, `face.${viewId}.mouths`);
    if (view.bangs !== undefined && view.bangs !== null) {
      assertRectInAtlas(view.bangs, atlas, view.atlas, `face.${viewId}.bangs`);
    }
  }
}

function validateClips(clips, defaultClip, profile, atlases, face) {
  assertObject(clips, 'clips');
  assertString(defaultClip, 'defaultClip');
  if (defaultClip !== 'idle') throw new RangeError('defaultClip must be "idle".');
  if (!Object.hasOwn(clips, defaultClip)) {
    throw new RangeError(`defaultClip "${defaultClip}" is missing from clips.`);
  }
  for (const [clipId, clip] of Object.entries(clips)) {
    if (profile === 'lite' && !CORE_CLIPS.includes(clipId)) {
      throw new RangeError(`lite profile forbids non-core clip "${clipId}".`);
    }
    assertObject(clip, `clips.${clipId}`);
    assertFiniteNumber(clip.fps, `clips.${clipId}.fps`);
    if (clip.fps <= 0 || clip.fps > 60) {
      throw new RangeError(`clips.${clipId}.fps must be in (0, 60].`);
    }
    assertBoolean(clip.loop, `clips.${clipId}.loop`);
    assertEnum(clip.facing, FACINGS, `clips.${clipId}.facing`);
    assertBoolean(clip.mirrorable, `clips.${clipId}.mirrorable`);
    assertEnum(clip.faceOverlay, FACE_OVERLAYS, `clips.${clipId}.faceOverlay`);
    if (clip.faceOverlay !== 'none') {
      assertString(clip.faceView, `clips.${clipId}.faceView`);
      if (!face || !Object.hasOwn(face, clip.faceView)) {
        throw new RangeError(`clips.${clipId}.faceView "${clip.faceView}" is missing from face.`);
      }
    } else if (clip.faceView !== undefined && clip.faceView !== null) {
      assertString(clip.faceView, `clips.${clipId}.faceView`);
      if (!face || !Object.hasOwn(face, clip.faceView)) {
        throw new RangeError(`clips.${clipId}.faceView "${clip.faceView}" is missing from face.`);
      }
    }
    const [px, py] = assertTuple(clip.pivot, 2, `clips.${clipId}.pivot`);
    if (px < 0 || px > 1 || py < 0 || py > 1) {
      throw new RangeError(`clips.${clipId}.pivot must be normalized in [0, 1].`);
    }
    if (!Array.isArray(clip.frames) || clip.frames.length === 0) {
      throw new RangeError(`clips.${clipId}.frames must be a non-empty array.`);
    }
    for (let i = 0; i < clip.frames.length; i += 1) {
      const frame = clip.frames[i];
      const prefix = `clips.${clipId}.frames[${i}]`;
      assertObject(frame, prefix);
      assertString(frame.atlas, `${prefix}.atlas`);
      const atlas = Object.hasOwn(atlases, frame.atlas) ? atlases[frame.atlas] : null;
      if (!atlas) throw new RangeError(`${prefix}.atlas references unknown atlas: ${frame.atlas}`);
      assertRectInAtlas(frame.rect, atlas, frame.atlas, `${prefix}.rect`);
      assertTuple(frame.offset, 2, `${prefix}.offset`);
      if (clip.faceOverlay !== 'none' && (frame.head === undefined || frame.head === null)) {
        throw new TypeError(`${prefix}.head is required when faceOverlay is "${clip.faceOverlay}".`);
      }
      if (frame.head !== undefined && frame.head !== null) {
        assertObject(frame.head, `${prefix}.head`);
        assertFiniteNumber(frame.head.x, `${prefix}.head.x`);
        assertFiniteNumber(frame.head.y, `${prefix}.head.y`);
        if (frame.head.x < 0 || frame.head.x > 1 || frame.head.y < 0 || frame.head.y > 1) {
          throw new RangeError(`${prefix}.head x/y must be normalized in [0, 1].`);
        }
        assertFiniteNumber(frame.head.scale, `${prefix}.head.scale`);
        if (frame.head.scale <= 0) throw new RangeError(`${prefix}.head.scale must be positive.`);
        assertFiniteNumber(frame.head.rot, `${prefix}.head.rot`);
      }
    }
  }
}

export function validateSpriteManifest(data) {
  assertObject(data, 'manifest');
  assertIntRange(data.apiVersion, 1, 1, 'apiVersion');
  if (typeof data.format !== 'string') throw new TypeError('format must be a string.');
  if (data.format !== 'aqua-sprite-pack') throw new RangeError(`Unsupported manifest format: ${data.format}`);
  assertEnum(data.form, FORMS, 'form');
  assertEnum(data.profile, PROFILES, 'profile');
  assertIntRange(data.designWidth, 1, Number.MAX_SAFE_INTEGER, 'designWidth');
  assertIntRange(data.designHeight, 1, Number.MAX_SAFE_INTEGER, 'designHeight');
  const [left, top, right, bottom] = assertTuple(data.bounds, 4, 'bounds');
  if (right <= left || bottom <= top) {
    throw new RangeError('bounds must have right > left and bottom > top.');
  }
  assertIntRange(data.padding, 0, Number.MAX_SAFE_INTEGER, 'padding');

  assertObject(data.hitZones, 'hitZones');
  for (const zone of HIT_ZONES) {
    const [x0, y0, x1, y1] = assertTuple(data.hitZones[zone], 4, `hitZones.${zone}`);
    if (x0 < 0 || x1 > 1 || y0 < 0 || y1 > 1 || x0 >= x1 || y0 >= y1) {
      throw new RangeError(`hitZones.${zone} must be normalized [0, 1] with x0 < x1 and y0 < y1.`);
    }
  }

  validateAtlases(data.atlases);
  validateFace(data.face, data.atlases);
  validateClips(data.clips, data.defaultClip, data.profile, data.atlases, data.face);
  return data;
}

const HIGH_SPEECH = ['A', 'O', 'A', 'E', 'A', 'O', 'I', 'A'];
const MID_SPEECH = ['E', 'O', 'I', 'A', 'E', 'O', 'A', 'I'];
const LOW_SPEECH = ['I', 'E', 'I', 'O', 'E', 'I', 'A', 'E'];

export function speechToViseme(speech, time = 0) {
  if (!Number.isFinite(speech) || speech < 0.08) return 'closed';
  const t = Number.isFinite(time) && time > 0 ? time : 0;
  const slot = Math.floor(t * 10);
  const open = Math.min(1, Math.max(0, (speech - 0.08) / 0.92));
  const index = (slot * 5 + Math.round(open * 7)) % 8;
  if (open > 0.65) return HIGH_SPEECH[index];
  if (open > 0.32) return MID_SPEECH[index];
  return LOW_SPEECH[index];
}
