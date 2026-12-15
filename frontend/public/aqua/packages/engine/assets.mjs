/* global URL */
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
    return new Promise((resolve, reject) => {
      const image = new ImageElement();
      const finish = (failure) => {
        image.onload = null;
        image.onerror = null;
        signal.removeEventListener('abort', abort);
        if (failure) {
          image.removeAttribute('src');
          reject(failure);
        } else {
          resolve(image);
        }
      };
      const abort = () => finish(signal.reason);
      // Hidden hosts can receive load before Chromium's decode() promise settles.
      image.onload = () => finish();
      image.onerror = () => finish(new Error(`Cannot load avatar layer ${filename} for ${form}.`));
      signal.addEventListener('abort', abort, { once: true });
      image.src = String(source);
    });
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
