import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { test } from "node:test";
import { URL } from "node:url";

const root = new URL("../../../../", import.meta.url);
const read = (path) => readFile(new URL(path, root), "utf8");
const manifest = JSON.parse(await read("frontend/public/aqua/version.json"));
const guide = await read("docs/guides/private-avatar-call.md");
const home = await read("docs/specs/foundation/interactive-home.md");

test("the shipped browser entry and local forms match the documented runtime", async () => {
  assert.equal(manifest.name, "aqua-avatar-runtime");
  assert.match(manifest.version, /^\d+\.\d+\.\d+$/);
  assert.equal(manifest.entry, "characters/dafeiyu/index.mjs");
  const avatar = await import(new URL("frontend/public/aqua/" + manifest.entry, root));
  assert.equal(typeof avatar.mountDafeiyu, "function");
  for (const [name, size] of [["q", [1752, 2336]], ["mature", [1664, 2496]]]) {
    const form = avatar.dafeiyuCharacter.forms[name];
    assert.deepEqual([form.width, form.height], size);
    assert.equal(Object.keys(form.layers).length, 6);
    assert.ok(guide.includes(size.join("×")));
  }
  assert.ok(guide.includes("q/" + avatar.dafeiyuCharacter.forms.q.spritePack.manifest));
  const bridge = await read("frontend/src/shared/avatar/dafeiyuPet.ts");
  for (const prefix of ["/aqua/", "/static/aqua/"]) {
    assert.ok(bridge.includes(prefix + manifest.entry));
    assert.ok(guide.includes(prefix + manifest.entry));
  }
  for (const page of [guide, home]) {
    assert.ok(page.includes("Aqua Avatar " + manifest.version));
    assert.ok(page.includes("PetRuntime"));
  }
});

test("the browser motion example stays a minimal, standalone v1 intent", () => {
  const example = home.match(/<!-- aqua-motion-intent-v1 -->\s*```json\s*([\s\S]*?)```/);
  assert.ok(example);
  const intent = JSON.parse(example[1]);
  assert.deepEqual(Object.keys(intent).sort(), ["durationHintMs", "gazeTarget", "mode", "prompt", "urgency", "version"]);
  assert.equal(intent.version, 1);
  assert.ok(typeof intent.prompt === "string" && intent.prompt.trim());
  assert.ok(["continuous", "interrupt", "blend"].includes(intent.mode));
  assert.ok(Number.isFinite(intent.urgency) && intent.urgency >= 0 && intent.urgency <= 1);
  assert.ok(Number.isFinite(intent.durationHintMs) && intent.durationHintMs >= 0);
  assert.equal(intent.gazeTarget.length, 3);
  assert.ok(intent.gazeTarget.every(Number.isFinite));
});
