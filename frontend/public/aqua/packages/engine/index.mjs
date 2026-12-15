/* global URL */
import { clamp, mix, smoothstep } from './mesh.mjs';
import { PluginRegistry, PluginSession } from './plugins.mjs';
import { AvatarRenderer, letterbox } from './renderer.mjs';

export { PluginRegistry } from './plugins.mjs';

const ACTIVITIES = new Set(['idle', 'thinking', 'speaking', 'working', 'listening', 'success']);
const SIGNED_FIELDS = new Set(['yaw', 'gazeX', 'gazeY', 'lean', 'lift', 'tail']);
const UNIT_FIELDS = new Set(['blink', 'speech']);

function naturalBlink(time) {
  const span = 4.72;
  const cycle = Math.floor(time / span);
  const start = cycle * span + 1.69 + 0.45 * Math.sin(cycle * 6.168);
  const elapsed = time - start;
  const close = smoothstep(0, 0.085, elapsed);
  const open = 1 - smoothstep(0.1, 0.224, elapsed);
  const followUp = elapsed - 0.33;
  const double = cycle % 4 === 2 ? smoothstep(0, 0.08, followUp) * (1 - smoothstep(0.08, 0.19, followUp)) : 0;
  return Math.max(close * open, double);
}

function imageLoader(root, resolveAsset, ImageElement, baseURI) {
  let base;
  if (!resolveAsset) {
    if (!root) throw new TypeError('Provide the avatar asset directory or a resolveAsset function.');
    base = new URL(root, baseURI);
    if (!base.pathname.endsWith('/')) base.pathname += '/';
  }
  return async (form, filename) => {
    const source = resolveAsset
      ? await resolveAsset(form, filename)
      : new URL(`${encodeURIComponent(form)}/png/${encodeURIComponent(filename)}`, base);
    if (!source) throw new Error(`Missing layer for ${form}: ${filename}`);
    return new Promise((resolve, reject) => {
      const image = new ImageElement();
      const finish = (loaded) => {
        image.onload = null;
        image.onerror = null;
        if (loaded) resolve(image);
        else reject(new Error(`Cannot load avatar layer ${filename} for ${form}.`));
      };
      // A hidden host can load and render images before Chromium's decode()
      // promise settles, so wait on the image resource rather than that promise.
      image.onload = () => finish(true);
      image.onerror = () => finish(false);
      image.src = String(source);
    });
  };
}

/**
 * Mount a character package on a transparent WebGL canvas. Plugins are supplied
 * by the composition entry point; the engine never selects a character.
 */
export async function mountAvatar(canvas, options = {}) {
  const {
    character, plugins = [], form: initialForm = character?.defaultForm,
    assetBase, resolveAsset, pointer = true, autoplay = true,
    onHealth, onInteraction, onFrame, onError,
  } = options;
  if (!character?.forms?.[initialForm]) throw new RangeError(`Unknown avatar form: ${initialForm}`);
  const registry = plugins instanceof PluginRegistry ? plugins : new PluginRegistry(plugins);
  const document = canvas.ownerDocument;
  const window = document.defaultView;
  const loadImage = imageLoader(assetBase, resolveAsset, window.Image, document.baseURI);
  const createCanvas = (width, height) => {
    const surface = document.createElement('canvas');
    surface.width = width;
    surface.height = height;
    return surface;
  };

  let renderer = new AvatarRenderer(canvas, createCanvas, options);
  let scene;
  let frameHandle = 0;
  let lastTime;
  let elapsed = 0;
  let active = false;
  let disposed = false;
  let lost = false;
  let operation = 0;
  let activity = 'idle';
  let touch;
  let down;
  let pendingHit;
  const manual = {};
  const aim = { targetX: 0, targetY: 0, x: 0, y: 0 };

  function poseAt(time) {
    const thinking = activity === 'thinking';
    const listening = activity === 'listening';
    const touchAge = touch ? time - touch.at : -1;
    const pet = touch?.type === 'pet' ? smoothstep(0, 0.13, touchAge) * (1 - smoothstep(0.20, 0.56, touchAge)) : 0;
    const surprise = touch?.type === 'poke' ? smoothstep(0, 0.08, touchAge) * (1 - smoothstep(0.18, 0.4, touchAge)) : 0;
    const gazeDrift = Math.sin(time * 1.12) * (thinking ? 0.28 : 0.07);
    return {
      yaw: clamp(aim.x * (listening ? 0.64 : 0.42) + Math.sin(time * 0.74) * 0.09, -1, 1),
      gazeX: clamp(aim.x * (listening ? 0.96 : 0.82) + gazeDrift, -1, 1),
      gazeY: clamp(aim.y * 0.74 - (thinking ? 0.18 : 0), -1, 1),
      blink: Math.max(naturalBlink(time), pet * 0.73),
      speech: activity === 'speaking' ? Math.max(0.06, Math.abs(Math.sin(time * 14)) * 0.65) : surprise * 0.41,
      lean: aim.x * 0.27 + (listening ? 0.11 : 0),
      lift: 0,
      tail: 0,
      ...manual,
      activity,
    };
  }

  function frameContext(dt) {
    return {
      time: elapsed, dt, pose: poseAt(elapsed), poseAt, form: scene.form, rig: scene.rig, images: scene.images,
      touch: touch && elapsed >= touch.at ? { ...touch, age: elapsed - touch.at } : null,
    };
  }

  function outputSize() {
    const rect = canvas.getBoundingClientRect();
    const ratioCap = options.pixelRatio ?? 2;
    const dpr = Math.min(window.devicePixelRatio || 1, ratioCap);
    const cap = options.maxPixelExtent ?? 1536;
    const scale = Math.min(dpr, cap / Math.max(rect.width, rect.height, 1));
    return [Math.max(1, Math.round(rect.width * scale)), Math.max(1, Math.round(rect.height * scale))];
  }

  function render(dt) {
    if (!scene || disposed || lost) return;
    const start = window.performance.now();
    const [width, height] = outputSize();
    const frame = frameContext(dt);
    renderer.begin(scene.rig.bounds, width, height);
    scene.session.render(frame, renderer);
    if (onFrame) {
      onFrame({ time: elapsed, dt, renderMs: window.performance.now() - start, width, height, form: scene.form });
    }
    if (pendingHit) {
      const { x, y, point } = pendingHit;
      pendingHit = null;
      if (renderer.hasInk(x, y)) react(point.y < 0.42 ? 'pet' : 'poke', point);
    }
  }

  function loop(timestamp) {
    frameHandle = 0;
    if (!active || disposed || lost) return;
    const dt = lastTime == null ? 0 : (timestamp - lastTime) / 1000;
    lastTime = timestamp;
    elapsed += dt;
    const follow = 1 - Math.exp(-Math.min(dt, 0.25) * 9);
    aim.x = mix(aim.x, aim.targetX, follow);
    aim.y = mix(aim.y, aim.targetY, follow);
    try {
      render(dt);
    } catch (error) {
      pause();
      onError?.(error);
    }
    if (active) frameHandle = window.requestAnimationFrame(loop);
  }

  function pause() {
    active = false;
    lastTime = undefined;
    window.cancelAnimationFrame(frameHandle);
    frameHandle = 0;
  }

  function resume() {
    if (active || disposed) return;
    active = true;
    if (!lost) frameHandle = window.requestAnimationFrame(loop);
  }

  function seek(seconds) {
    if (!Number.isFinite(seconds) || disposed) return;
    elapsed = Math.max(0, seconds);
    lastTime = undefined;
    if (scene) scene.session.seek(frameContext(0));
    render(0);
  }

  function setPose(updates) {
    if (disposed) return;
    for (const [name, value] of Object.entries(updates ?? {})) {
      if (!SIGNED_FIELDS.has(name) && !UNIT_FIELDS.has(name)) continue;
      if (value == null) delete manual[name];
      else if (Number.isFinite(value)) manual[name] = clamp(value, SIGNED_FIELDS.has(name) ? -1 : 0, 1);
    }
    if (!active) seek(elapsed);
  }

  function setActivity(name) {
    activity = ACTIVITIES.has(name) ? name : 'idle';
    if (!active) seek(elapsed);
  }

  async function setForm(form) {
    if (disposed) return false;
    const rig = Object.hasOwn(character.forms, form) ? character.forms[form] : null;
    if (!rig) throw new RangeError(`Unknown avatar form: ${form}`);
    const request = ++operation;
    if (scene?.form === form) return true;
    const images = Object.fromEntries(await Promise.all(
      Object.entries(rig.layers).map(async ([id, filename]) => [id, await loadImage(form, filename)]),
    ));
    if (disposed || request !== operation) return false;
    for (const image of Object.values(images)) {
      if (image.naturalWidth !== rig.width || image.naturalHeight !== rig.height) {
        throw new Error(`Avatar layer dimensions must be ${rig.width} × ${rig.height} for ${form}.`);
      }
    }
    const next = { form, rig, images };
    next.session = new PluginSession(registry, { form, rig, images, createCanvas }, onHealth);
    scene?.session.dispose();
    pendingHit = null;
    scene = next;
    renderer.clearTextures();
    scene.session.seek(frameContext(0));
    render(0);
    return true;
  }

  function positionFromClient(clientX, clientY) {
    const rect = canvas.getBoundingClientRect();
    const fit = letterbox(scene.rig.bounds, rect.width, rect.height);
    return {
      x: (clientX - rect.left - fit.x) / fit.scale / scene.rig.width,
      y: (clientY - rect.top - fit.y) / fit.scale / scene.rig.height,
    };
  }

  function onPointerMove(event) {
    if (!scene || event.isPrimary === false) return;
    const { x, y } = positionFromClient(event.clientX, event.clientY);
    aim.targetX = clamp((x - 0.47) * 2.6, -1, 1);
    aim.targetY = clamp((y - 0.34) * 2.25, -1, 1);
  }

  function onPointerLeave() {
    aim.targetX = 0;
    aim.targetY = 0;
    down = null;
  }

  function react(type = 'poke', point = {}) {
    if (disposed || !scene) return false;
    const x = Number.isFinite(point.x) ? clamp(point.x) : 0.48;
    const y = Number.isFinite(point.y) ? clamp(point.y) : 0.39;
    touch = { type: type === 'pet' ? 'pet' : 'poke', x, y, at: elapsed };
    onInteraction?.({ type: touch.type, x, y });
    if (!active) {
      elapsed += 0.13;
      render(0.13);
    }
    return true;
  }

  function onPointerDown(event) {
    if (event.isPrimary !== false && event.button === 0) down = [event.clientX, event.clientY, event.pointerId];
  }

  function onPointerUp(event) {
    const origin = down;
    down = null;
    if (!scene || !origin || origin[2] !== event.pointerId ||
        Math.hypot(event.clientX - origin[0], event.clientY - origin[1]) > 8) return;
    const rect = canvas.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    pendingHit = {
      x: (event.clientX - rect.left) / rect.width,
      y: (event.clientY - rect.top) / rect.height,
      point: positionFromClient(event.clientX, event.clientY),
    };
    if (!active) render(0);
  }

  function onContextLost(event) {
    event.preventDefault();
    lost = true;
    lastTime = undefined;
    window.cancelAnimationFrame(frameHandle);
    frameHandle = 0;
  }

  function onContextRestored() {
    try {
      renderer = new AvatarRenderer(canvas, createCanvas, options);
      lost = false;
      render(0);
      if (active) frameHandle = window.requestAnimationFrame(loop);
    } catch (error) {
      onError?.(error);
    }
  }

  const listeners = [
    ['webglcontextlost', onContextLost], ['webglcontextrestored', onContextRestored],
    ...(pointer ? [
      ['pointermove', onPointerMove], ['pointerleave', onPointerLeave], ['pointercancel', onPointerLeave],
      ['pointerdown', onPointerDown], ['pointerup', onPointerUp],
    ] : []),
  ];
  const observer = new window.ResizeObserver(() => {
    if (!active) render(0);
  });

  function dispose() {
    if (disposed) return;
    disposed = true;
    operation += 1;
    pause();
    observer.disconnect();
    for (const [name, callback] of listeners) canvas.removeEventListener(name, callback);
    scene?.session.dispose();
    scene = null;
    renderer.dispose();
  }

  for (const [name, callback] of listeners) canvas.addEventListener(name, callback);
  observer.observe(canvas);
  try {
    await setForm(initialForm);
  } catch (error) {
    dispose();
    throw error;
  }
  if (autoplay) resume();
  return {
    setForm, setPose, setActivity, react, pause, resume, seek, dispose,
    health: () => scene?.session.health() ?? [],
    get form() { return scene?.form; },
    get time() { return elapsed; },
    get playing() { return active; },
  };
}
