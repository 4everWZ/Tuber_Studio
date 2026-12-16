/* global queueMicrotask */
import { clamp, mix, smoothstep } from './mesh.mjs';
import { fetchJsonOptional, imageLoader, loadImageFromSource, loadSceneImages, resourceLoader } from './assets.mjs';
import { PluginRegistry, PluginSession } from './plugins.mjs';
import { AvatarRenderer, letterbox } from './renderer.mjs';
import { EMOTIONS, VISEMES, validateSpriteManifest } from './sprite-manifest.mjs';

export { PluginRegistry } from './plugins.mjs';

const ACTIVITIES = new Set(['idle', 'thinking', 'speaking', 'working', 'listening', 'success']);
const EMOTIONS_SET = new Set(EMOTIONS);
const VISEMES_SET = new Set(VISEMES);

function normalizeBehaviorMode(mode) {
  if (mode === 'lively') return 'lively';
  if (mode === 'quiet' || mode === 'autonomous') return 'quiet';
  return 'reactive';
}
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
    assetBase, resolveAsset, resolveResource, selectPlugins, sourcePlan,
    behaviorMode = 'reactive', maxCachedAtlases = 3, random = Math.random,
    fetch: customFetch, idleFps,
    pointer = true, autoplay = true,
    onHealth, onInteraction, onFrame, onError,
  } = options;
  if (!character?.forms?.[initialForm]) throw new RangeError(`Unknown avatar form: ${initialForm}`);
  const registry = plugins instanceof PluginRegistry ? plugins : new PluginRegistry(plugins);
  const document = canvas.ownerDocument;
  const window = document.defaultView;
  let loadImage;
  const getLoadImage = () => (loadImage ??= imageLoader(assetBase, resolveAsset, window.Image, document.baseURI));
  const loadResource = resourceLoader(assetBase, resolveResource, document.baseURI);
  const fetchImpl = customFetch ?? (typeof window.fetch === 'function' ? window.fetch.bind(window) : globalThis.fetch);
  let resolvedBehaviorMode = normalizeBehaviorMode(behaviorMode);
  const resolvedMaxCachedAtlases = Number.isInteger(maxCachedAtlases) && maxCachedAtlases >= 1 ? maxCachedAtlases : 3;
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
  let expression = { emotion: null, viseme: null };
  let behaviorSeq = 0;
  let behaviorTrigger = null;
  let forceNextRender = false;
  let lastRenderTimestamp;
  let lastRenderElapsed = 0;
  let lastFrameMeta = { static: false, idleFps: null };

  const sceneBounds = (s) => s.spriteManifest?.bounds ?? s.rig.bounds;
  const sceneWidth = (s) => s.spriteManifest?.designWidth ?? s.rig.width;
  const sceneHeight = (s) => s.spriteManifest?.designHeight ?? s.rig.height;

  // A host may report points beyond its transparent window. Keep the ray
  // direction through the letterbox, including on a distant diagonal.
  function setLookTarget(point) {
    target = !disposed && Number.isFinite(point?.x) && Number.isFinite(point?.y)
      ? { x: point.x, y: point.y } : undefined;
    forceNextRender = true;
  }

  function track(dt, width, height) {
    let x = 0;
    let y = 0;
    if (target && width && height) {
      const bounds = sceneBounds(scene);
      const head = scene.spriteManifest ? null : scene.rig.head;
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
    const touchAge = touch && !touch.gesture ? time - touch.at : -1;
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
      behaviorMode: resolvedBehaviorMode,
      expression: { ...expression },
      behaviorTrigger,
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
    const bounds = sceneBounds(scene);
    const hit = pendingHit;
    if (hit?.gesture) {
      const fit = letterbox(bounds, width, height);
      frame.contact = {
        x: (hit.x * width - fit.x) / fit.scale,
        y: (hit.y * height - fit.y) / fit.scale,
      };
    }
    renderer.begin(bounds, width, height);
    scene.session.render(frame, renderer);
    lastFrameMeta = {
      static: Boolean(frame.spriteStatic ?? frame.behavior?.static),
      idleFps: frame.behavior?.idleFps ?? null,
    };
    if (onFrame) {
      onFrame({ time: elapsed, dt, renderMs: window.performance.now() - start, width, height, form: scene.form });
    }
    if (hit && pendingHit === hit) {
      const { x, y, point, gesture } = pendingHit;
      pendingHit = null;
      if (!renderer.hasInk(x, y)) return;
      if (!gesture) {
        react(point.y < 0.42 ? 'pet' : 'poke', point);
        return;
      }
      // Query the current deformed rig only on confirmed ink. The host
      // recognizes the gesture, the rig owns its touchable regions.
      const { x: px, y: py, type = 'poke' } = frame.contact;
      if (gesture === 'stroke' && type !== 'pet') return;
      const continuing = gesture === 'stroke' && touch?.gesture === gesture && elapsed - touch.last < 0.3;
      touch = { type, gesture, side: frame.contact.side, x: clamp(px / sceneWidth(scene)), y: clamp(py / sceneHeight(scene)),
        at: continuing ? touch.at : elapsed, last: elapsed };
      onInteraction?.({ type, gesture, x: touch.x, y: touch.y });
    }
  }

  function loop(timestamp) {
    frameHandle = 0;
    if (!active || disposed || lost) return;
    const stepDt = lastTime == null ? 0 : (timestamp - lastTime) / 1000;
    lastTime = timestamp;
    elapsed += stepDt;

    const effectiveIdleFps = (Number.isFinite(idleFps) && idleFps > 0 ? idleFps : null)
      ?? (Number.isFinite(lastFrameMeta.idleFps) && lastFrameMeta.idleFps > 0 ? lastFrameMeta.idleFps : null);
    if (scene?.spriteManifest && effectiveIdleFps && !forceNextRender && !pendingHit &&
        lastRenderTimestamp != null && lastFrameMeta.static &&
        (timestamp - lastRenderTimestamp) < (1000 / effectiveIdleFps) - 1e-6) {
      if (active) frameHandle = window.requestAnimationFrame(loop);
      return;
    }

    const renderDt = lastRenderTimestamp == null ? 0 : Math.max(0, elapsed - lastRenderElapsed);
    lastRenderTimestamp = timestamp;
    lastRenderElapsed = elapsed;
    forceNextRender = false;
    try {
      render(renderDt);
    } catch (error) {
      pause();
      onError?.(error);
    }
    if (active) frameHandle = window.requestAnimationFrame(loop);
  }

  function pause() {
    active = false;
    lastTime = undefined;
    lastRenderTimestamp = undefined;
    releaseStandby();
    window.cancelAnimationFrame(frameHandle);
    frameHandle = 0;
  }

  function resume() {
    if (active || disposed) return;
    active = true;
    forceNextRender = true;
    if (!lost) frameHandle = window.requestAnimationFrame(loop);
  }

  function seek(seconds) {
    if (!Number.isFinite(seconds) || disposed) return;
    elapsed = Math.max(0, seconds);
    lastTime = undefined;
    lastRenderTimestamp = undefined;
    lastRenderElapsed = elapsed;
    forceNextRender = true;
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
    forceNextRender = true;
    if (!active) seek(elapsed);
  }

  function setActivity(name) {
    activity = ACTIVITIES.has(name) ? name : 'idle';
    forceNextRender = true;
    if (!active) seek(elapsed);
  }

  function setExpression(updates) {
    if (disposed) return;
    if (updates == null) {
      expression = { emotion: null, viseme: null };
    } else {
      if (Object.hasOwn(updates, 'emotion')) {
        if (updates.emotion == null) expression.emotion = null;
        else if (EMOTIONS_SET.has(updates.emotion)) expression.emotion = updates.emotion;
      }
      if (Object.hasOwn(updates, 'viseme')) {
        if (updates.viseme == null) expression.viseme = null;
        else if (VISEMES_SET.has(updates.viseme)) expression.viseme = updates.viseme;
      }
    }
    forceNextRender = true;
    if (!active) seek(elapsed);
  }

  function setBehaviorMode(mode) {
    if (disposed) return;
    resolvedBehaviorMode = normalizeBehaviorMode(mode);
    forceNextRender = true;
    if (!active) seek(elapsed);
  }

  function triggerBehavior(name, opts = {}) {
    if (disposed || typeof name !== 'string' || !name) return;
    behaviorTrigger = { name, opts: opts ? { ...opts } : {}, at: elapsed, seq: ++behaviorSeq };
    forceNextRender = true;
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
    if (touch?.gesture) touch = null;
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

  function buildRegistry(selected) {
    return selected instanceof PluginRegistry ? selected : new PluginRegistry(selected);
  }

  function emitDegraded(id, phase, detail) {
    try {
      onHealth?.({ id, state: 'degraded', phase, detail });
    } catch {
      // A host's health observer can't interrupt scene fallback.
    }
  }

  async function mountLegacyScene(form, rig, request) {
    const legacyPlugins = selectPlugins ? buildRegistry(selectPlugins({ form, rig, spriteManifest: null })) : registry;
    const assets = await loadSceneImages({
      form, rig, plan: sourcePlan?.(rig), loadImage: getLoadImage(), createCanvas, signal: request.signal,
    });
    if (disposed || request.signal.aborted) {
      assets.dispose();
      return null;
    }
    const next = { form, rig, assets, spriteManifest: null };
    try {
      next.session = new PluginSession(legacyPlugins, {
        form, rig, images: assets.images, imageOrigins: assets.origins, createCanvas,
        releaseTexture: (pluginId, sourceKey) => renderer?.releaseSource(pluginId, sourceKey),
      }, onHealth);
      if (disposed || request.signal.aborted) {
        next.session.dispose();
        assets.dispose();
        return null;
      }
      assets.releaseTransient();
      return next;
    } catch (error) {
      next.session?.dispose();
      assets.dispose();
      throw error;
    }
  }

  async function fallbackFromDegradedSprite(brokenScene) {
    if (disposed || scene !== brokenScene || loading) return;
    const request = new window.AbortController();
    loading = request;
    try {
      const legacy = await mountLegacyScene(brokenScene.form, brokenScene.rig, request);
      if (!legacy || disposed || request.signal.aborted || scene !== brokenScene) {
        legacy?.session?.dispose();
        legacy?.assets?.dispose();
        return;
      }
      activateScene(legacy);
    } catch (error) {
      if (!request.signal.aborted) onError?.(error);
    } finally {
      if (loading === request) loading = null;
    }
  }

  async function tryMountSpriteScene(form, rig, request) {
    if (!rig.spritePack?.manifest) return { status: 'missing' };
    const manifestSource = await loadResource(form, rig.spritePack.manifest, request.signal);
    if (disposed || request.signal.aborted) return { status: 'aborted' };
    if (manifestSource == null) return { status: 'missing' };

    let spriteManifest;
    try {
      const raw = await fetchJsonOptional(manifestSource, fetchImpl, request.signal);
      if (disposed || request.signal.aborted) return { status: 'aborted' };
      if (raw == null) return { status: 'missing' };
      spriteManifest = validateSpriteManifest(raw);
    } catch (error) {
      if (disposed || request.signal.aborted) return { status: 'aborted' };
      emitDegraded('sprite-pet', 'manifest', error instanceof Error ? error.message : String(error));
      return { status: 'fallback' };
    }

    const slash = rig.spritePack.manifest.lastIndexOf('/');
    const spriteDir = slash >= 0 ? rig.spritePack.manifest.slice(0, slash + 1) : '';
    const loadAtlas = async (atlasId, signal = request.signal) => {
      const atlas = spriteManifest.atlases[atlasId];
      if (!atlas) throw new RangeError(`Unknown sprite atlas: ${atlasId}`);
      const src = await loadResource(form, `${spriteDir}${atlas.file}`, signal);
      if (!src) throw new Error(`Missing sprite atlas resource: ${atlas.file}`);
      return loadImageFromSource(src, window.Image, signal, `Cannot load sprite atlas ${atlas.file} for ${form}.`);
    };

    const initialAtlasIds = new Set([spriteManifest.clips[spriteManifest.defaultClip].frames[0].atlas]);
    for (const clip of Object.values(spriteManifest.clips)) {
      if (clip.faceOverlay !== 'none' && clip.faceView && spriteManifest.face?.[clip.faceView]) {
        initialAtlasIds.add(spriteManifest.face[clip.faceView].atlas);
      }
    }

    const initialAtlases = new Map();
    const disposeInitialAtlases = () => {
      for (const image of initialAtlases.values()) image.removeAttribute?.('src');
      initialAtlases.clear();
    };
    try {
      await Promise.all([...initialAtlasIds].map(async (id) => {
        const image = await loadAtlas(id, request.signal);
        if (disposed || request.signal.aborted) {
          image.removeAttribute?.('src');
          return;
        }
        initialAtlases.set(id, image);
      }));
      if (disposed || request.signal.aborted) {
        disposeInitialAtlases();
        return { status: 'aborted' };
      }
    } catch (error) {
      disposeInitialAtlases();
      if (disposed || request.signal.aborted) return { status: 'aborted' };
      emitDegraded('sprite-pet', 'assets', error instanceof Error ? error.message : String(error));
      return { status: 'fallback' };
    }

    const spritePlugins = selectPlugins ? buildRegistry(selectPlugins({ form, rig, spriteManifest })) : registry;
    const spriteAssets = {
      images: Object.create(null),
      origins: Object.create(null),
      hasOnlyCompactSources: () => false,
      releaseTransient() {},
      dispose: disposeInitialAtlases,
    };
    const spriteScene = { form, rig, assets: spriteAssets, spriteManifest, fallingBack: false };
    let degraded = false;
    const sceneOnHealth = (event) => {
      onHealth?.(event);
      if (event?.id === 'sprite-pet' && event?.state === 'degraded') {
        degraded = true;
        if (scene === spriteScene && !spriteScene.fallingBack && !disposed) {
          spriteScene.fallingBack = true;
          queueMicrotask(() => { void fallbackFromDegradedSprite(spriteScene); });
        }
      }
    };
    spriteScene.session = new PluginSession(spritePlugins, {
      form, rig,
      images: spriteAssets.images,
      imageOrigins: spriteAssets.origins,
      createCanvas,
      spriteManifest,
      initialAtlases,
      loadAtlas,
      behaviorMode: resolvedBehaviorMode,
      maxCachedAtlases: resolvedMaxCachedAtlases,
      random,
      releaseTexture: (pluginId, sourceKey) => renderer?.releaseSource(pluginId, sourceKey),
    }, sceneOnHealth);

    if (disposed || request.signal.aborted) {
      spriteScene.session.dispose();
      spriteAssets.dispose();
      return { status: 'aborted' };
    }
    if (degraded || spriteScene.session.health().some((p) => p.id === 'sprite-pet' && p.state === 'degraded')) {
      spriteScene.session.dispose();
      spriteAssets.dispose();
      return { status: 'fallback' };
    }
    return { status: 'ready', scene: spriteScene, isDegraded: () => degraded };
  }

  async function setForm(form) {
    if (disposed) return false;
    const rig = Object.hasOwn(character.forms, form) ? character.forms[form] : null;
    if (!rig) throw new RangeError(`Unknown avatar form: ${form}`);
    loading?.abort();
    loading = null;
    if (scene?.form === form && !scene.fallingBack) return true;
    const entry = takeStandby();
    if (entry?.scene.form === form && entry.deadline > window.performance.now()) {
      activateScene(entry.scene);
      return true;
    }
    releaseScene(entry?.scene);
    const request = new window.AbortController();
    loading = request;
    let next;
    try {
      if (rig.spritePack?.manifest) {
        const spriteResult = await tryMountSpriteScene(form, rig, request);
        if (spriteResult.status === 'aborted') return false;
        if (spriteResult.status === 'ready') {
          next = spriteResult.scene;
          activateScene(next);
          next = null;
          if (!spriteResult.isDegraded()) return true;
          spriteResult.scene.fallingBack = true;
        }
      }
      const legacy = await mountLegacyScene(form, rig, request);
      if (!legacy) return false;
      next = legacy;
      activateScene(next);
      next = null;
      return true;
    } catch (error) {
      if (request.signal.aborted) return false;
      request.abort();
      throw error;
    } finally {
      next?.session?.dispose();
      next?.assets?.dispose();
      if (loading === request) loading = null;
    }
  }

  function positionFromClient(clientX, clientY) {
    const rect = canvas.getBoundingClientRect();
    const fit = letterbox(sceneBounds(scene), rect.width, rect.height);
    return {
      x: (clientX - rect.left - fit.x) / fit.scale / sceneWidth(scene),
      y: (clientY - rect.top - fit.y) / fit.scale / sceneHeight(scene),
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
    forceNextRender = true;
    onInteraction?.({ type: touch.type, x, y });
    if (!active) {
      elapsed += 0.13;
      render(0.13);
    }
    return true;
  }

  // Optional host-owned recognition. Legacy canvas listeners and react()
  // retain their original hit test, callback shape and impulse profiles.
  function contact(gesture, point) {
    if (disposed || !scene) return;
    if (gesture === 'cancel') {
      pendingHit = null;
      if (touch?.gesture) touch = null;
      forceNextRender = true;
      return;
    }
    if (!active || lost) return;
    forceNextRender = true;
    if (gesture === 'hold') {
      pendingHit = null;
      touch = { gesture, type: gesture, at: elapsed, direction: Math.sign(point?.x ?? 0) };
    } else if (gesture === 'drop' && touch?.gesture === 'hold') {
      touch.released = elapsed;
      touch.gesture = 'drop';
    } else if ((gesture === 'stroke' || gesture === 'tap') &&
        Number.isFinite(point?.x) && Number.isFinite(point?.y)) {
      pendingHit = { x: point.x, y: point.y, gesture };
    }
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
    setForm, setPose, setActivity, setExpression, setBehaviorMode, triggerBehavior, setLookTarget, react, contact, pause, resume, seek, dispose,
    health: () => scene?.session.health() ?? [],
    get form() { return scene?.form; },
    get time() { return elapsed; },
    get playing() { return active; },
  };
}
