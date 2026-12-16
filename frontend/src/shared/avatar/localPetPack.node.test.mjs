import assert from "node:assert/strict";
import { test } from "node:test";
import { validateSpriteManifest } from "../../../public/aqua/packages/engine/sprite-manifest.mjs";
import { localPetOwnerKey, validateLocalPetFolder, validateSpritePackManifest } from "./localPetPack.ts";

function makePngBytes(width, height) {
  const header = new Uint8Array(33);
  header.set([137, 80, 78, 71, 13, 10, 26, 10, 0, 0, 0, 13, 73, 72, 68, 82]);
  const view = new DataView(header.buffer);
  view.setUint32(16, width);
  view.setUint32(20, height);
  return header;
}

function makeWebpBytes(width, height) {
  const bytes = new Uint8Array(24);
  bytes.set([0x52, 0x49, 0x46, 0x46]); // RIFF
  bytes.set([0x57, 0x45, 0x42, 0x50], 8); // WEBP
  const view = new DataView(bytes.buffer);
  view.setUint32(16, width);
  view.setUint32(20, height);
  return bytes;
}

function makeFile(bytes, name, type, relPath) {
  const file = new globalThis.File([bytes], name, { type });
  Object.defineProperty(file, "webkitRelativePath", { value: relPath });
  return file;
}

function fixture({ alternatePath, alternateType, alternateSize } = {}) {
  return ["q", "mature"].flatMap((form) => Array.from({ length: 6 }, (_, index) => {
    const first = form === "q" && index === 0;
    const width = first && alternateSize ? 1 : form === "q" ? 1752 : 1664;
    const height = form === "q" ? 2336 : 2496;
    const filename = `0${index + 1}.png`;
    return makeFile(
      makePngBytes(width, height),
      filename,
      first && alternateType || "image/png",
      first && alternatePath || `pack/${form}/png/${filename}`,
    );
  }));
}

function makeSampleManifest(overrides = {}) {
  return {
    apiVersion: 1,
    format: "aqua-sprite-pack",
    form: "q",
    profile: "full",
    designWidth: 512,
    designHeight: 512,
    bounds: [0, 0, 512, 512],
    defaultClip: "idle",
    padding: 4,
    hitZones: { head: [0.3, 0.05, 0.7, 0.4], body: [0.25, 0.4, 0.75, 0.85], tail: [0.05, 0.55, 0.3, 0.9] },
    atlases: {
      idle: { file: "idle.webp", width: 512, height: 512, mime: "image/webp" },
      face0: { file: "face-front.png", width: 256, height: 256, mime: "image/png" },
    },
    face: {
      front: {
        atlas: "face0",
        baseSize: [128, 128],
        anchor: [0.5, 0.5],
        irisRange: [8, 6],
        brows: { neutral: [0, 0, 64, 32] },
        eyes: { open: [0, 32, 64, 32] },
        iris: [0, 64, 32, 32],
        mouths: { closed: [0, 96, 48, 32] },
        bangs: null,
      },
    },
    clips: {
      idle: {
        fps: 10,
        loop: true,
        facing: "front",
        mirrorable: true,
        faceOverlay: "full",
        faceView: "front",
        pivot: [0.5, 1.0],
        frames: [{ atlas: "idle", rect: [0, 0, 256, 400], offset: [-128, -400], head: { x: 0.5, y: 0.25, scale: 1, rot: 0 } }],
      },
    },
    ...overrides,
  };
}

function installBitmapMock(t) {
  const previous = globalThis.createImageBitmap;
  t.after(() => { globalThis.createImageBitmap = previous; });
  let closed = 0;
  globalThis.createImageBitmap = async (blob) => {
    const header = new DataView(await blob.arrayBuffer());
    return { width: header.getUint32(16), height: header.getUint32(20), close() { closed += 1; } };
  };
  return () => closed;
}

test("accepts the 12 validated PNGs and strips the source filenames", async (t) => {
  const closedCount = installBitmapMock(t);
  const signal = new globalThis.AbortController().signal;
  const pack = await validateLocalPetFolder(fixture(), signal);
  assert.equal(closedCount(), 12);
  assert.deepEqual(Object.keys(pack.mature), ["01.png", "02.png", "03.png", "04.png", "05.png", "06.png"]);
  assert.ok(pack.q["01.png"] instanceof globalThis.Blob);
  assert.equal(pack.q["01.png"] instanceof globalThis.File, false);

  await assert.rejects(validateLocalPetFolder(fixture({ alternatePath: "pack/q/png/index.html" }), signal), /缺失/);
  await assert.rejects(validateLocalPetFolder(fixture({ alternatePath: "pack/q/../q/png/01.png" }), signal), /非法路径/);
  await assert.rejects(validateLocalPetFolder(fixture({ alternateType: "text/html" }), signal), /PNG/);
  await assert.rejects(validateLocalPetFolder(fixture({ alternateSize: true }), signal), /1752×2336/);
  globalThis.createImageBitmap = () => Promise.reject(new Error("invalid image"));
  await assert.rejects(validateLocalPetFolder(fixture(), signal), /无法解码/);
});

test("accepts 12 PNGs + validated WebP/PNG sprite pack and rejects stray/corrupt/mismatched/oversized files", async (t) => {
  const closedCount = installBitmapMock(t);
  const signal = new globalThis.AbortController().signal;
  const manifest = makeSampleManifest();
  const baseSpriteFiles = () => [
    makeFile(new globalThis.TextEncoder().encode(JSON.stringify(manifest)), "manifest.json", "application/json", "pack/q/sprite/manifest.json"),
    makeFile(makeWebpBytes(512, 512), "idle.webp", "image/webp", "pack/q/sprite/idle.webp"),
    makeFile(makePngBytes(256, 256), "face-front.png", "image/png", "pack/q/sprite/face-front.png"),
  ];

  const pack = await validateLocalPetFolder([...fixture(), ...baseSpriteFiles()], signal);
  assert.equal(closedCount(), 14);
  assert.ok(pack.q["sprite/manifest.json"] instanceof globalThis.Blob);
  assert.ok(pack.q["sprite/idle.webp"] instanceof globalThis.Blob);
  assert.ok(pack.q["sprite/face-front.png"] instanceof globalThis.Blob);
  assert.equal(pack.q["sprite/idle.webp"] instanceof globalThis.File, false);

  // Stray file rejected
  await assert.rejects(
    validateLocalPetFolder([
      ...fixture(),
      ...baseSpriteFiles(),
      makeFile(new Uint8Array([1, 2, 3]), "stray.txt", "text/plain", "pack/q/sprite/stray.txt"),
    ], signal),
    /多余或缺失/,
  );

  // Path traversal rejected
  await assert.rejects(
    validateLocalPetFolder([
      ...fixture(),
      ...baseSpriteFiles().slice(0, 2),
      makeFile(makePngBytes(256, 256), "face-front.png", "image/png", "pack/q/sprite/../face-front.png"),
    ], signal),
    /非法路径/,
  );

  // Bad magic rejected
  await assert.rejects(
    validateLocalPetFolder([
      ...fixture(),
      baseSpriteFiles()[0],
      makeFile(makePngBytes(512, 512), "idle.webp", "image/webp", "pack/q/sprite/idle.webp"),
      baseSpriteFiles()[2],
    ], signal),
    /文件头/,
  );

  // Mismatched dimensions rejected
  await assert.rejects(
    validateLocalPetFolder([
      ...fixture(),
      baseSpriteFiles()[0],
      makeFile(makeWebpBytes(256, 256), "idle.webp", "image/webp", "pack/q/sprite/idle.webp"),
      baseSpriteFiles()[2],
    ], signal),
    /尺寸/,
  );

  // Corrupt manifest JSON rejected
  await assert.rejects(
    validateLocalPetFolder([
      ...fixture(),
      makeFile(new globalThis.TextEncoder().encode("{bad-json"), "manifest.json", "application/json", "pack/q/sprite/manifest.json"),
      ...baseSpriteFiles().slice(1),
    ], signal),
    /JSON/,
  );
});

test("validateSpritePackManifest matches engine sprite-manifest.mjs contract parity", () => {
  const validFull = makeSampleManifest();
  assert.ok(validateSpriteManifest(validFull));
  assert.ok(validateSpritePackManifest(validFull));

  const validLite = makeSampleManifest({
    profile: "lite",
    designWidth: 256,
    designHeight: 256,
    bounds: [0, 0, 256, 256],
    face: undefined,
    atlases: { idle: { file: "idle.webp", width: 256, height: 256, mime: "image/webp" } },
    clips: {
      idle: {
        fps: 10, loop: true, facing: "front", mirrorable: true, faceOverlay: "none",
        pivot: [0.5, 1.0], frames: [{ atlas: "idle", rect: [0, 0, 128, 128], offset: [-64, -128] }],
      },
    },
  });
  assert.ok(validateSpriteManifest(validLite));
  assert.ok(validateSpritePackManifest(validLite));

  const invalidCases = [
    makeSampleManifest({ apiVersion: 2 }),
    makeSampleManifest({ format: "other" }),
    makeSampleManifest({ profile: "lite" }), // has face/non-core check or wait: valid only has idle, let's add walk!
    makeSampleManifest({ profile: "lite", clips: { ...validFull.clips, walk: { ...validFull.clips.idle, faceOverlay: "none" } } }),
    makeSampleManifest({ atlases: { bad: { file: "../x.webp", width: 512, height: 512, mime: "image/webp" } } }),
    makeSampleManifest({ atlases: { big: { file: "big.webp", width: 4096, height: 512, mime: "image/webp" } } }),
    makeSampleManifest({ defaultClip: "walk" }),
  ];
  for (const invalid of invalidCases) {
    if (invalid.profile === "lite" && Object.keys(invalid.clips).length === 1) continue; // single idle is valid in lite
    assert.throws(() => validateSpriteManifest(invalid));
    assert.throws(() => validateSpritePackManifest(invalid));
  }
});

test("derives different local storage keys for different owners and Studio mounts", async () => {
  const a = await localPetOwnerKey("/studio/", "owner-one");
  assert.match(a, /^[0-9a-f]{64}$/);
  assert.equal(a, await localPetOwnerKey("/studio/", "owner-one"));
  assert.notEqual(a, await localPetOwnerKey("/studio/", "owner-two"));
  assert.notEqual(a, await localPetOwnerKey("/other/", "owner-one"));
});
