import { clamp, mix, smoothstep } from './mesh.mjs';
import { imageLoader, loadSceneImages } from './assets.mjs';
import { PluginRegistry, PluginSession } from './plugins.mjs';
import { AvatarRenderer, letterbox } from './renderer.mjs';

export { PluginRegistry } from './plugins.mjs';

const ACTIVITIES = new Set(['idle', 'thinking', 'speaking', 'working', 'listening', 'success']);
const SIGNED_FIELDS = new Set(['yaw', 'pitch', 'turn', 'gazeX', 'gazeY', 'lean', 'lift', 'tail']);
const UNIT_FIELDS = new Set(['blink', 'speech']);
const FORM_REUSE_MS = 1800;

// Seconds from a new fixation. A glance that ends before a gate opens never
// reaches the corresponding joint, even after the eyes have returned.
const HEAD_DELAY = 0.11;
const BODY_DELAY = 0.26;

function axis(rate) {
  let position = 0;
  let velocity = 0;
  return {
    get value() { return position; },
    offset(delta) { position += delta; },
    move(goal, dt, hold = 0) {
      // During a change of direction, brake the old motion without abruptly
      // zeroing its velocity. Split exactly at the gate inside this frame.
      if (hold > 0) {
        const coast = Math.min(hold, dt);
        const decay = Math.exp(-rate * coast);
        position += velocity * (1 - decay) / rate;
        velocity *= decay;
        dt -= coast;
      }
      if (dt <= 0) return;
      // Closed-form critically damped motion towards a fixed goal. Subdividing
      // a held sample into many render frames gives the same terminal pose.
      const d = position - goal;
      const slope = velocity + rate * d;
      const decay = Math.exp(-rate * dt);
      position = goal + (d + dt * slope) * decay;
      velocity = (velocity - rate * dt * slope) * decay;
    },
  };
}

function lookMotion() {
  const eyesX = axis(52), eyesY = axis(52);
  const headX = axis(15), headY = axis(15);
  const torso = axis(9);
  let x = 0, y = 0, radius = 0;
  let focused = false;
  let age = Infinity;
  const idle = () => focused ? 0 : smoothstep(0.64, 1.4, age);
  const idleHead = time => idle() * Math.sin(time * 0.74) * 0.09;
  const idleEyes = (time, thinking) => idle() * Math.sin(time * 1.12) * (thinking ? 0.28 : 0.07);

  return {
    advance(dx, dy, tracking, dt, start, thinking) {
      const distance = Math.hypot(dx - x, dy - y);
      if (tracking && !focused) {
        // Take over from the actual idle pose, so acquiring a target does not
        // snap the head to the center or interrupt a small idle glance.
        const yaw = idleHead(start);
        headX.offset(yaw);
        eyesX.offset(idleEyes(start, thinking) + yaw * 0.68);
        eyesY.offset(thinking ? -idle() * 0.18 : 0);
      }
      if (tracking !== focused || distance >= 0.018) {
        const next = Math.hypot(dx, dy);
        // A jump or the first excursion outside the eye-only range starts a
        // new fixation. Continuous orbit samples must not restart the timers.
        // A fast circular sweep can move half a unit between two low-rate
        // samples while keeping its radius and general direction intact.
        const redirect = distance > 0.48 &&
          (Math.abs(next - radius) > 0.42 || x * dx + y * dy < 0.78 * radius * next);
        if (tracking !== focused || redirect || (radius <= 0.2 && next > 0.2)) age = 0;
        focused = tracking;
        x = dx;
        y = dy;
        radius = next;
      }
      eyesX.move(x, dt);
      eyesY.move(y, dt);
      const headWeight = smoothstep(0.2, 0.72, radius);
      headX.move(x * headWeight, dt, HEAD_DELAY - age);
      headY.move(y * headWeight, dt, HEAD_DELAY - age);
      torso.move(x * smoothstep(0.42, 0.88, Math.abs(x)), dt, BODY_DELAY - age);
      age += dt;
    },
    pose(time, thinking) {
      // Eye texture offsets are relative to the moving face. Limit the
      // combined displacement radially during fast changes of direction.
      const horizontal = eyesX.value - headX.value * 0.68;
      const vertical = eyesY.value - headY.value * 0.64;
      const extent = Math.hypot(horizontal, vertical);
      const gain = extent <= 0.58 ? 1 : (0.58 + 0.32 * Math.tanh((extent - 0.58) / 0.32)) / extent;
      return {
        yaw: clamp(headX.value + idleHead(time), -1, 1),
        pitch: clamp(headY.value, -1, 1),
        turn: clamp(torso.value, -1, 1),
        gazeX: clamp(horizontal * gain + idleEyes(time, thinking), -1, 1),
        gazeY: clamp(vertical * gain - (thinking ? idle() * 0.18 : 0), -1, 1),
        blink: naturalBlink(time) * (focused ? smoothstep(0.28, 0.44, age) : 1),
      };
    },
  };
}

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

/**
 * Mount a character package on a transparent WebGL canvas. Plugins are supplied
 * by the composition entry point; the engine never selects a character.
 */
export async function mountAvatar(canvas, options = {}) {
  const {
    character, plugins = [], form: initialForm = character?.defaultForm,
    assetBase, resolveAsset, sourcePlan, pointer = true, autoplay = true,
    onHealth, onInteraction, onFrame, onError,
  } = options;
  if (!character?.forms?.[initialForm]) throw new RangeError(`Unknown avatar form: ${initialForm}`);
  const registry = plugins instanceof PluginRegistry ? plugins : new PluginRegistry(plugins);
  const document = canvas.ownerDocument;
  const window = document.defaultView;
  const loadImage = imageLoader(assetBase, resolveAsset, window.Image, document.baseURI);
  const reuseBoundForms = options.reuseBoundForms === true && !resolveAsset && Boolean(sourcePlan);
  const createCanvas = (width, height) => {
    const surface = document.createElement('canvas');
    surface.width = width;
    surface.height = height;
    // Opt in before a binder requests its context. Keep one-shot painting
    // and readback off the shared GPU process, not the final WebGL scene.
    if (options.cpuMaterials) surface.getContext('2d', { willReadFrequently: true });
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
  let loading;
  let standby;
  let standbyTimer = 0;
  let activity = 'idle';
  let touch;
  let down;
  let pendingHit;
  const manual = {};
  const aim = lookMotion();
  let target;

  // A host may report points beyond its transparent window. Keep the ray
  // direction through the letterbox, including on a distant diagonal.
  function setLookTarget(point) {
    target = !disposed && Number.isFinite(point?.x) && Number.isFinite(point?.y)
      ? { x: point.x, y: point.y } : undefined;
  }

  function track(dt, width, height) {
    let x = 0;
    let y = 0;
    if (target && width && height) {
      const { bounds, head } = scene.rig;
      const fit = letterbox(bounds, width, height);
      const [cx, cy] = head?.camera?.pivot ?? [
        (bounds[0] + bounds[2]) / 2, mix(bounds[1], bounds[3], 0.34),
      ];
      const dx = target.x * width - fit.x - cx * fit.scale;
      const dy = target.y * height - fit.y - cy * fit.scale;
      const depth = (bounds[3] - bounds[1]) * fit.scale * 0.16;
      const length = Math.hypot(dx, dy, depth);
      if (Number.isFinite(length)) {
        x = dx / length;
        y = dy / length;
      }
    }
    aim.advance(x, y, Boolean(target), dt, elapsed - dt, activity === 'thinking');
  }

  function poseAt(time) {
    const thinking = activity === 'thinking';
    const listening = activity === 'listening';
    const touchAge = touch ? time - touch.at : -1;
    const pet = touch?.type === 'pet' ? smoothstep(0, 0.13, touchAge) * (1 - smoothstep(0.20, 0.56, touchAge)) : 0;
    const surprise = touch?.type === 'poke' ? smoothstep(0, 0.08, touchAge) * (1 - smoothstep(0.18, 0.4, touchAge)) : 0;
    const look = aim.pose(time, thinking);
    return {
      ...look,
      blink: Math.max(look.blink, pet * 0.73),
      speech: activity === 'speaking' ? Math.max(0.06, Math.abs(Math.sin(time * 14)) * 0.65) : surprise * 0.41,
      lean: look.turn * 0.23 + (listening ? 0.11 : 0),
      lift: 0,
      tail: 0,
      ...manual,
      activity,
    };
  }

  function frameContext(dt) {
    return {
      time: elapsed, dt, pose: poseAt(elapsed), poseAt, form: scene.form, rig: scene.rig, images: scene.assets.images,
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
    if (dt > 0) track(dt, width, height);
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
    releaseStandby();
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

  function releaseScene(bound) {
    bound?.session.dispose();
    bound?.assets.dispose();
  }

  function takeStandby() {
    const entry = standby;
    standby = null;
    if (standbyTimer) {
      window.clearTimeout(standbyTimer);
      standbyTimer = 0;
    }
    return entry;
  }

  function releaseStandby() {
    releaseScene(takeStandby()?.scene);
  }

  function activateScene(next) {
    const previous = scene;
    scene = next;
    pendingHit = null;
    // Reset GPU state on every switch, even when the bound Canvas2D materials are reused.
    renderer.clearScene();
    if (reuseBoundForms && active && !lost && previous?.assets.hasOnlyCompactSources() &&
        previous.session.health().every(plugin => plugin.state === 'healthy')) {
      const entry = { scene: previous, deadline: window.performance.now() + FORM_REUSE_MS };
      standby = entry;
      standbyTimer = window.setTimeout(() => {
        if (standby === entry) releaseStandby();
      }, FORM_REUSE_MS);
    } else {
      releaseScene(previous);
    }
    if (scene === next) {
      next.session.seek(frameContext(0));
      render(0);
    }
  }

  async function setForm(form) {
    if (disposed) return false;
    const rig = Object.hasOwn(character.forms, form) ? character.forms[form] : null;
    if (!rig) throw new RangeError(`Unknown avatar form: ${form}`);
    loading?.abort();
    loading = null;
    if (scene?.form === form) return true;
    const entry = takeStandby();
    if (entry?.scene.form === form && entry.deadline > window.performance.now()) {
      activateScene(entry.scene);
      return true;
    }
    releaseScene(entry?.scene);
    const request = new window.AbortController();
    loading = request;
    let assets;
    let next;
    try {
      assets = await loadSceneImages({ form, rig, plan: sourcePlan?.(rig), loadImage, createCanvas, signal: request.signal });
      if (disposed || request.signal.aborted) return false;
      next = { form, rig, assets };
      next.session = new PluginSession(registry, {
        form, rig, images: assets.images, imageOrigins: assets.origins, createCanvas,
      }, onHealth);
      if (disposed || request.signal.aborted) return false;
      assets.releaseTransient();
      const assembled = next;
      next = null;
      assets = null;
      activateScene(assembled);
      return true;
    } catch (error) {
      if (request.signal.aborted) return false;
      request.abort();
      throw error;
    } finally {
      next?.session?.dispose();
      assets?.dispose();
      if (loading === request) loading = null;
    }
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
    if (!scene || event.isPrimary === false || options.externalLook) return;
    const rect = canvas.getBoundingClientRect();
    setLookTarget({ x: (event.clientX - rect.left) / rect.width, y: (event.clientY - rect.top) / rect.height });
  }

  function onPointerLeave() {
    if (!options.externalLook) setLookTarget(null);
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
    releaseStandby();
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
    loading?.abort();
    loading = null;
    pause();
    observer.disconnect();
    for (const [name, callback] of listeners) canvas.removeEventListener(name, callback);
    renderer.dispose();
    releaseScene(scene);
    scene = null;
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
    setForm, setPose, setActivity, setLookTarget, react, pause, resume, seek, dispose,
    health: () => scene?.session.health() ?? [],
    get form() { return scene?.form; },
    get time() { return elapsed; },
    get playing() { return active; },
  };
}
