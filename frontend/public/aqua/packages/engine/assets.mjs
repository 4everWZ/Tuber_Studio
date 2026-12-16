/* global URL */
export function loadImageFromSource(source, ImageElement, signal, errorDetail) {
  signal?.throwIfAborted();
  if (!source) return Promise.reject(new Error(errorDetail ?? 'Missing image source.'));
  return new Promise((resolve, reject) => {
    const image = new ImageElement();
    const finish = (failure) => {
      image.onload = null;
      image.onerror = null;
      signal?.removeEventListener('abort', abort);
      if (failure) {
        image.removeAttribute?.('src');
        reject(failure);
      } else {
        resolve(image);
      }
    };
    const abort = () => finish(signal.reason);
    // Hidden hosts can receive load before Chromium's decode() promise settles.
    image.onload = () => finish();
    image.onerror = () => finish(new Error(errorDetail ?? `Cannot load image from source: ${source}`));
    signal?.addEventListener('abort', abort, { once: true });
    image.src = String(source);
  });
}

function assertSafePath(relPath) {
  if (typeof relPath !== 'string' || !relPath) {
    throw new TypeError('Resource path must be a non-empty string.');
  }
  if (relPath.startsWith('/') || relPath.includes('\\') || relPath.includes('\0')) {
    throw new RangeError(`Unsafe resource path: ${relPath}`);
  }
  for (const part of relPath.split('/')) {
    let decoded = part;
    try { decoded = decodeURIComponent(part); } catch { /* ignore malformed escape */ }
    if (!part || part === '.' || part === '..' || part.includes('..') ||
        decoded === '.' || decoded === '..' || decoded.includes('..') ||
        decoded.includes('\\') || decoded.includes('/')) {
      throw new RangeError(`Unsafe resource path: ${relPath}`);
    }
  }
}

export function resourceLoader(root, resolveResource, baseURI) {
  let base;
  if (!resolveResource && root) {
    base = new URL(root, baseURI);
    if (!base.pathname.endsWith('/')) base.pathname += '/';
  }
  return async (form, relPath, signal) => {
    signal?.throwIfAborted();
    assertSafePath(form);
    if (form.includes('/')) throw new RangeError(`Unsafe avatar form name: ${form}`);
    assertSafePath(relPath);
    if (resolveResource) {
      const resolved = await resolveResource(form, relPath);
      signal?.throwIfAborted();
      return resolved ?? null;
    }
    if (!base) return null;
    const encoded = relPath.split('/').map(encodeURIComponent).join('/');
    return new URL(`${encodeURIComponent(form)}/${encoded}`, base);
  };
}

export async function fetchJsonOptional(source, fetchImpl = globalThis.fetch, signal) {
  signal?.throwIfAborted();
  if (source == null || source === '') return null;
  if (typeof fetchImpl !== 'function') throw new TypeError('fetch implementation is required.');
  const response = await fetchImpl(String(source), signal ? { signal } : undefined);
  signal?.throwIfAborted();
  if (response == null || response.status === 404) return null;
  if (!response.ok) throw new Error(`Failed to fetch JSON (${response.status}) from ${source}`);
  if (typeof response.text === 'function') {
    return JSON.parse(await response.text());
  }
  return await response.json();
}

export function imageLoader(root, resolveAsset, ImageElement, baseURI) {
  let base;
  if (!resolveAsset) {
    if (!root) throw new TypeError('Provide the avatar asset directory or a resolveAsset function.');
    base = new URL(root, baseURI);
    if (!base.pathname.endsWith('/')) base.pathname += '/';
  }
  return async (form, filename, signal) => {
    signal.throwIfAborted();
    const source = resolveAsset
      ? await resolveAsset(form, filename)
      : new URL(`${encodeURIComponent(form)}/png/${encodeURIComponent(filename)}`, base);
    signal.throwIfAborted();
    if (!source) throw new Error(`Missing layer for ${form}: ${filename}`);
    return loadImageFromSource(source, ImageElement, signal, `Cannot load avatar layer ${filename} for ${form}.`);
  };
}

function cropSource(image, [x, y, width, height], createCanvas) {
  const canvas = createCanvas(width, height);
  try {
    const context = canvas.getContext('2d', { willReadFrequently: true });
    if (!context) throw new Error('Avatar source regions need a Canvas2D context.');
    context.drawImage(image, x, y, width, height, 0, 0, width, height);
    return canvas;
  } catch (error) {
    canvas.width = 0;
    throw error;
  }
}

export async function loadSceneImages({ form, rig, plan, loadImage, createCanvas, signal }) {
  const images = {};
  const origins = {};
  const disposable = new Map();
  const transient = new Set();
  const entries = Object.entries(rig.layers);
  let disposed = false;

  function disposeLayer(id) {
    disposable.get(id)?.();
    disposable.delete(id);
    delete images[id];
  }
  function dispose() {
    disposed = true;
    for (const id of disposable.keys()) disposeLayer(id);
  }

  async function loadLayer([id, filename]) {
    const image = await loadImage(form, filename, signal);
    const crop = plan?.[id];
    const releaseImage = () => image.removeAttribute('src');
    let retained = false;
    try {
      signal.throwIfAborted();
      if (disposed) return;
      if (image.naturalWidth !== rig.width || image.naturalHeight !== rig.height) {
        throw new Error(`Avatar layer dimensions must be ${rig.width} × ${rig.height} for ${form}.`);
      }
      if (!crop?.rect) {
        images[id] = image;
        disposable.set(id, releaseImage);
        if (crop?.retain === false) transient.add(id);
        retained = true;
        return;
      }
      const [x, y, width, height] = crop.rect;
      if (!crop.rect.every(Number.isInteger) || x < 0 || y < 0 || width < 1 || height < 1 ||
          x + width > rig.width || y + height > rig.height) {
        throw new RangeError(`Invalid source region for avatar layer ${id}.`);
      }
      const canvas = cropSource(image, crop.rect, createCanvas);
      images[id] = canvas;
      origins[id] = [x, y];
      disposable.set(id, () => { canvas.width = 0; });
      if (!crop.retain) transient.add(id);
    } finally {
      if (!retained) releaseImage();
    }
  }

  try {
    await Promise.all(entries.map(loadLayer));
    return {
      images,
      origins,
      dispose,
      hasOnlyCompactSources() {
        return Object.entries(images).every(([id, image]) => Object.hasOwn(origins, id) &&
          (image.width < rig.width || image.height < rig.height));
      },
      releaseTransient() {
        for (const id of transient) disposeLayer(id);
        transient.clear();
      },
    };
  } catch (error) {
    dispose();
    throw error;
  }
}
