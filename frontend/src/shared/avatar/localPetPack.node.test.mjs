import assert from "node:assert/strict";
import { test } from "node:test";
import { localPetOwnerKey, validateLocalPetFolder } from "./localPetPack.ts";

function fixture({ alternatePath, alternateType, alternateSize } = {}) {
  return ["q", "mature"].flatMap((form) => Array.from({ length: 6 }, (_, index) => {
    const first = form === "q" && index === 0;
    const header = new Uint8Array(33);
    header.set([137, 80, 78, 71, 13, 10, 26, 10, 0, 0, 0, 13, 73, 72, 68, 82]);
    const view = new DataView(header.buffer);
    view.setUint32(16, first && alternateSize ? 1 : form === "q" ? 1752 : 1664);
    view.setUint32(20, form === "q" ? 2336 : 2496);
    const filename = `0${index + 1}.png`;
    const file = new globalThis.File([header], filename, { type: first && alternateType || "image/png" });
    Object.defineProperty(file, "webkitRelativePath", {
      value: first && alternatePath || `pack/${form}/png/${filename}`,
    });
    return file;
  }));
}

test("accepts the 12 validated PNGs and strips the source filenames", async (t) => {
  const previous = globalThis.createImageBitmap;
  t.after(() => { globalThis.createImageBitmap = previous; });
  let closed = 0;
  globalThis.createImageBitmap = async (blob) => {
    const header = new DataView(await blob.arrayBuffer());
    return { width: header.getUint32(16), height: header.getUint32(20), close() { closed += 1; } };
  };
  const signal = new globalThis.AbortController().signal;
  const pack = await validateLocalPetFolder(fixture(), signal);
  assert.equal(closed, 12);
  assert.deepEqual(Object.keys(pack.mature), ["01.png", "02.png", "03.png", "04.png", "05.png", "06.png"]);
  assert.ok(pack.q["01.png"] instanceof globalThis.Blob);
  assert.equal(pack.q["01.png"] instanceof globalThis.File, false);

  await assert.rejects(validateLocalPetFolder(fixture({ alternatePath: "pack/q/png/index.html" }), signal), /缺失/);
  await assert.rejects(validateLocalPetFolder(fixture({ alternatePath: "pack/q/../q/png/01.png" }), signal), /缺失/);
  await assert.rejects(validateLocalPetFolder(fixture({ alternateType: "text/html" }), signal), /PNG/);
  await assert.rejects(validateLocalPetFolder(fixture({ alternateSize: true }), signal), /1752×2336/);
  globalThis.createImageBitmap = () => Promise.reject(new Error("invalid image"));
  await assert.rejects(validateLocalPetFolder(fixture(), signal), /无法解码/);
});

test("derives different local storage keys for different owners and Studio mounts", async () => {
  const a = await localPetOwnerKey("/studio/", "owner-one");
  assert.match(a, /^[0-9a-f]{64}$/);
  assert.equal(a, await localPetOwnerKey("/studio/", "owner-one"));
  assert.notEqual(a, await localPetOwnerKey("/studio/", "owner-two"));
  assert.notEqual(a, await localPetOwnerKey("/other/", "owner-one"));
});
