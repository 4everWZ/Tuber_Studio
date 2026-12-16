export const PET_FORMS = ["q", "mature"] as const;
export type PetForm = (typeof PET_FORMS)[number];
export type LocalPetPack = Record<PetForm, Record<string, Blob>>;

const FRAME_NAMES = ["01.png", "02.png", "03.png", "04.png", "05.png", "06.png"];
const DIMENSIONS = { q: [1752, 2336], mature: [1664, 2496] } as const;
const PNG_SIGNATURE = [137, 80, 78, 71, 13, 10, 26, 10];
const MAX_ATLAS_BYTES = 8 * 1024 * 1024;
const MAX_MANIFEST_BYTES = 1024 * 1024;
const CORE_CLIPS = new Set(["idle", "thinking", "listening", "speaking", "working", "success"]);
const FACINGS = new Set(["front", "three_quarter", "side", "back"]);
const FACE_OVERLAYS = new Set(["full", "mouth-only", "none"]);
const ATLAS_FILE_RE = /^[a-z0-9][a-z0-9._-]*\.(webp|png)$/;
const SPRITE_KEY_RE = /^sprite\/[a-z0-9][a-z0-9._-]*\.(webp|png)$/;

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function isFiniteNum(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function assertTuple(value: unknown, length: number, label: string): number[] {
  if (!Array.isArray(value) || value.length !== length || !value.every(isFiniteNum)) {
    throw new Error(`${label} 必须为 ${length} 个有效数字。`);
  }
  return value;
}

function assertRectInAtlas(rect: unknown, width: number, height: number, label: string): void {
  const [x, y, w, h] = assertTuple(rect, 4, label);
  if (![x, y, w, h].every(Number.isInteger) || x < 0 || y < 0 || w <= 0 || h <= 0 || x + w > width || y + h > height) {
    throw new Error(`${label} 超出图集范围。`);
  }
}

export interface ValidatedSpriteManifest {
  apiVersion: 1;
  format: "aqua-sprite-pack";
  form: PetForm;
  profile: "full" | "lite";
  atlases: Record<string, { file: string; width: number; height: number; mime: "image/webp" | "image/png" }>;
}

export function validateSpritePackManifest(data: unknown): ValidatedSpriteManifest {
  if (!isRecord(data)) throw new Error("sprite/manifest.json 必须是 JSON 对象。");
  if (data.apiVersion !== 1 || data.format !== "aqua-sprite-pack") {
    throw new Error("sprite/manifest.json 版本或格式不受支持。");
  }
  if (data.form !== "q" && data.form !== "mature") throw new Error("sprite/manifest.json form 无效。");
  if (data.profile !== "full" && data.profile !== "lite") throw new Error("sprite/manifest.json profile 无效。");
  if (!Number.isInteger(data.designWidth) || (data.designWidth as number) < 1 ||
      !Number.isInteger(data.designHeight) || (data.designHeight as number) < 1) {
    throw new Error("sprite/manifest.json 设计尺寸无效。");
  }
  const [left, top, right, bottom] = assertTuple(data.bounds, 4, "bounds");
  if (right <= left || bottom <= top) throw new Error("sprite/manifest.json bounds 无效。");
  if (!Number.isInteger(data.padding) || (data.padding as number) < 0) {
    throw new Error("sprite/manifest.json padding 无效。");
  }
  if (!isRecord(data.hitZones)) throw new Error("sprite/manifest.json hitZones 无效。");
  for (const zone of ["head", "body", "tail"]) {
    const [x0, y0, x1, y1] = assertTuple(data.hitZones[zone], 4, `hitZones.${zone}`);
    if (x0 < 0 || x1 > 1 || y0 < 0 || y1 > 1 || x0 >= x1 || y0 >= y1) {
      throw new Error(`hitZones.${zone} 范围无效。`);
    }
  }
  if (!isRecord(data.atlases)) throw new Error("sprite/manifest.json atlases 无效。");
  const atlasEntries = Object.entries(data.atlases);
  if (atlasEntries.length < 1 || atlasEntries.length > 64) {
    throw new Error("sprite/manifest.json 图集数量须在 1..64 之间。");
  }
  const atlases: ValidatedSpriteManifest["atlases"] = {};
  for (const [id, entry] of atlasEntries) {
    if (!isRecord(entry) || typeof entry.file !== "string" ||
        entry.file.includes("..") || entry.file.includes("/") || entry.file.includes("\\") ||
        !ATLAS_FILE_RE.test(entry.file)) {
      throw new Error(`图集 ${id} 文件名无效。`);
    }
    if (!Number.isInteger(entry.width) || (entry.width as number) < 1 || (entry.width as number) > 2048 ||
        !Number.isInteger(entry.height) || (entry.height as number) < 1 || (entry.height as number) > 2048) {
      throw new Error(`图集 ${id} 尺寸须在 1..2048 之间。`);
    }
    const expectedMime = entry.file.endsWith(".webp") ? "image/webp" : "image/png";
    if (entry.mime !== expectedMime) throw new Error(`图集 ${id} MIME 类型不匹配。`);
    atlases[id] = { file: entry.file, width: entry.width as number, height: entry.height as number, mime: expectedMime };
  }
  let face: Record<string, unknown> | undefined;
  if (data.face !== undefined && data.face !== null) {
    if (!isRecord(data.face)) throw new Error("sprite/manifest.json face 无效。");
    face = data.face;
    for (const [vid, view] of Object.entries(face)) {
      if (!isRecord(view) || typeof view.atlas !== "string" || !(view.atlas in atlases)) {
        throw new Error(`face.${vid} 引用了未知图集。`);
      }
      const atlas = atlases[view.atlas];
      const [bw, bh] = assertTuple(view.baseSize, 2, `face.${vid}.baseSize`);
      if (bw <= 0 || bh <= 0) throw new Error(`face.${vid}.baseSize 必须为正数。`);
      assertTuple(view.anchor, 2, `face.${vid}.anchor`);
      const [rx, ry] = assertTuple(view.irisRange, 2, `face.${vid}.irisRange`);
      if (rx < 0 || ry < 0) throw new Error(`face.${vid}.irisRange 不能为负。`);
      for (const group of ["brows", "eyes", "mouths"]) {
        const rec = view[group];
        if (!isRecord(rec)) throw new Error(`face.${vid}.${group} 无效。`);
        for (const [key, rect] of Object.entries(rec)) {
          assertRectInAtlas(rect, atlas.width, atlas.height, `face.${vid}.${group}.${key}`);
        }
      }
      assertRectInAtlas(view.iris, atlas.width, atlas.height, `face.${vid}.iris`);
      if (view.bangs !== undefined && view.bangs !== null) {
        assertRectInAtlas(view.bangs, atlas.width, atlas.height, `face.${vid}.bangs`);
      }
    }
  }
  if (!isRecord(data.clips) || data.defaultClip !== "idle" || !("idle" in data.clips)) {
    throw new Error("sprite/manifest.json 缺少 idle 默认动作。");
  }
  for (const [cid, clip] of Object.entries(data.clips)) {
    if (data.profile === "lite" && !CORE_CLIPS.has(cid)) {
      throw new Error(`lite 配置不允许动作 ${cid}。`);
    }
    if (!isRecord(clip) || !isFiniteNum(clip.fps) || clip.fps <= 0 || clip.fps > 60 ||
        typeof clip.loop !== "boolean" || typeof clip.mirrorable !== "boolean" ||
        typeof clip.facing !== "string" || !FACINGS.has(clip.facing) ||
        typeof clip.faceOverlay !== "string" || !FACE_OVERLAYS.has(clip.faceOverlay)) {
      throw new Error(`动作 ${cid} 元数据无效。`);
    }
    if (clip.faceOverlay !== "none") {
      if (typeof clip.faceView !== "string" || !face || !(clip.faceView in face)) {
        throw new Error(`动作 ${cid} 缺少有效 faceView。`);
      }
    } else if (clip.faceView !== undefined && clip.faceView !== null) {
      if (typeof clip.faceView !== "string" || !face || !(clip.faceView in face)) {
        throw new Error(`动作 ${cid} 引用了未知 faceView。`);
      }
    }
    const [px, py] = assertTuple(clip.pivot, 2, `clips.${cid}.pivot`);
    if (px < 0 || px > 1 || py < 0 || py > 1) throw new Error(`clips.${cid}.pivot 超出范围。`);
    if (!Array.isArray(clip.frames) || clip.frames.length === 0) {
      throw new Error(`动作 ${cid} 帧列表不能为空。`);
    }
    for (let i = 0; i < clip.frames.length; i += 1) {
      const fr = clip.frames[i];
      if (!isRecord(fr) || typeof fr.atlas !== "string" || !(fr.atlas in atlases)) {
        throw new Error(`动作 ${cid} 第 ${i} 帧图集无效。`);
      }
      const atlas = atlases[fr.atlas];
      assertRectInAtlas(fr.rect, atlas.width, atlas.height, `clips.${cid}.frames[${i}].rect`);
      assertTuple(fr.offset, 2, `clips.${cid}.frames[${i}].offset`);
      if (clip.faceOverlay !== "none" && !isRecord(fr.head)) {
        throw new Error(`动作 ${cid} 第 ${i} 帧缺少 head 锚点。`);
      }
      if (fr.head !== undefined && fr.head !== null) {
        if (!isRecord(fr.head) || !isFiniteNum(fr.head.x) || !isFiniteNum(fr.head.y) ||
            fr.head.x < 0 || fr.head.x > 1 || fr.head.y < 0 || fr.head.y > 1 ||
            !isFiniteNum(fr.head.scale) || fr.head.scale <= 0 || !isFiniteNum(fr.head.rot)) {
          throw new Error(`动作 ${cid} 第 ${i} 帧 head 参数无效。`);
        }
      }
    }
  }
  return {
    apiVersion: 1,
    format: "aqua-sprite-pack",
    form: data.form,
    profile: data.profile,
    atlases,
  };
}

function hasValidMagic(header: DataView, mime: "image/webp" | "image/png"): boolean {
  if (mime === "image/png") {
    return header.byteLength >= 8 && PNG_SIGNATURE.every((byte, idx) => header.getUint8(idx) === byte);
  }
  return header.byteLength >= 12 &&
    header.getUint8(0) === 0x52 && header.getUint8(1) === 0x49 && header.getUint8(2) === 0x46 && header.getUint8(3) === 0x46 &&
    header.getUint8(8) === 0x57 && header.getUint8(9) === 0x45 && header.getUint8(10) === 0x42 && header.getUint8(11) === 0x50;
}

export async function validateLocalPetFolder(files: readonly File[], signal: AbortSignal): Promise<LocalPetPack> {
  if (files.length < PET_FORMS.length * FRAME_NAMES.length) {
    throw new Error("目录须恰好包含 Q 版与成女版各六张 PNG。");
  }
  const root = files[0].webkitRelativePath.split("/")[0];
  if (!root || root === "." || root === ".." || root.includes("\\")) {
    throw new Error("请选择角色包的根目录。");
  }
  const byRelPath = new Map<string, File>();
  for (const file of files) {
    const rel = file.webkitRelativePath;
    if (!rel.startsWith(`${root}/`) || rel.includes("\\") || rel.includes("\0")) {
      throw new Error("角色包包含非法路径。");
    }
    const sub = rel.slice(root.length + 1);
    if (!sub || sub.startsWith("/") || sub.split("/").some((part) => !part || part === "." || part === "..")) {
      throw new Error("角色包包含非法路径。");
    }
    if (byRelPath.has(sub)) throw new Error(`角色包存在重复文件: ${sub}`);
    byRelPath.set(sub, file);
  }

  const pack: LocalPetPack = { q: {}, mature: {} };
  const legacyPaths = new Set<string>();
  for (const form of PET_FORMS) {
    const [width, height] = DIMENSIONS[form];
    for (const name of FRAME_NAMES) {
      signal.throwIfAborted();
      const relativePath = `${form}/png/${name}`;
      legacyPaths.add(relativePath);
      const file = byRelPath.get(relativePath);
      if (!file || file.type !== "image/png" || file.size < 33 || file.size > 32 * 1024 * 1024) {
        throw new Error(`${relativePath} 缺失或不是有效的 PNG 文件。`);
      }
      const header = new DataView(await file.slice(0, 24).arrayBuffer());
      if (
        !PNG_SIGNATURE.every((byte, index) => header.getUint8(index) === byte) ||
        header.getUint32(8) !== 13 || header.getUint32(12) !== 0x49484452 ||
        header.getUint32(16) !== width || header.getUint32(20) !== height
      ) {
        throw new Error(`${relativePath} 必须为 ${width}×${height} PNG。`);
      }
      // Remove directory/name metadata and verify that the browser can decode the pixels.
      const blob = file.slice(0, file.size, "image/png");
      const bitmap = await createImageBitmap(blob).catch(() => {
        throw new Error(`${relativePath} 无法解码。`);
      });
      try {
        if (bitmap.width !== width || bitmap.height !== height) {
          throw new Error(`${relativePath} 必须为 ${width}×${height} PNG。`);
        }
      } finally {
        bitmap.close();
      }
      pack[form][name] = blob;
    }
  }

  const extraPaths = [...byRelPath.keys()].filter((p) => !legacyPaths.has(p));
  if (extraPaths.length > 0) {
    const manifestRel = "q/sprite/manifest.json";
    const manifestFile = byRelPath.get(manifestRel);
    if (!manifestFile || manifestFile.size > MAX_MANIFEST_BYTES) {
      throw new Error("角色包包含未受支持的额外文件或缺少 q/sprite/manifest.json。");
    }
    let parsedManifest: unknown;
    try {
      parsedManifest = JSON.parse(await manifestFile.text());
    } catch {
      throw new Error("q/sprite/manifest.json 不是有效的 JSON。");
    }
    const manifest = validateSpritePackManifest(parsedManifest);
    const expectedExtra = new Map<string, { file: string; width: number; height: number; mime: "image/webp" | "image/png" }>();
    for (const atlas of Object.values(manifest.atlases)) {
      expectedExtra.set(`q/sprite/${atlas.file}`, atlas);
    }
    if (extraPaths.length !== expectedExtra.size + 1 ||
        !extraPaths.every((p) => p === manifestRel || expectedExtra.has(p))) {
      throw new Error("角色包精灵目录存在多余或缺失文件。");
    }
    pack.q["sprite/manifest.json"] = manifestFile.slice(0, manifestFile.size, "application/json");
    for (const [relPath, atlas] of expectedExtra) {
      signal.throwIfAborted();
      const atlasFile = byRelPath.get(relPath);
      if (!atlasFile || atlasFile.size < 12 || atlasFile.size > MAX_ATLAS_BYTES) {
        throw new Error(`${relPath} 缺失或超出大小限制。`);
      }
      const header = new DataView(await atlasFile.slice(0, 12).arrayBuffer());
      if (!hasValidMagic(header, atlas.mime)) {
        throw new Error(`${relPath} 文件头与声明格式不匹配。`);
      }
      const blob = atlasFile.slice(0, atlasFile.size, atlas.mime);
      const bitmap = await createImageBitmap(blob).catch(() => {
        throw new Error(`${relPath} 无法解码。`);
      });
      try {
        if (bitmap.width !== atlas.width || bitmap.height !== atlas.height) {
          throw new Error(`${relPath} 尺寸与 manifest.json 不匹配。`);
        }
      } finally {
        bitmap.close();
      }
      pack.q[`sprite/${atlas.file}`] = blob;
    }
  }

  signal.throwIfAborted();
  return pack;
}

export async function localPetOwnerKey(workspacePath: string, account: string): Promise<string> {
  const bytes = new TextEncoder().encode(JSON.stringify([workspacePath, account]));
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

function isStoredPack(value: unknown): value is LocalPetPack {
  const candidate = value as Partial<LocalPetPack> | null | undefined;
  if (!candidate || typeof candidate !== "object") return false;
  for (const form of PET_FORMS) {
    const formMap = candidate[form];
    if (!formMap || typeof formMap !== "object") return false;
    for (const name of FRAME_NAMES) {
      const blob = formMap[name];
      if (!(blob instanceof Blob) || blob.type !== "image/png") return false;
    }
    const extraKeys = Object.keys(formMap).filter((k) => !FRAME_NAMES.includes(k));
    if (form === "mature" && extraKeys.length > 0) return false;
    if (form === "q" && extraKeys.length > 0) {
      if (!(formMap["sprite/manifest.json"] instanceof Blob)) return false;
      for (const k of extraKeys) {
        if (k === "sprite/manifest.json") continue;
        const blob = formMap[k];
        if (!SPRITE_KEY_RE.test(k) || !(blob instanceof Blob) ||
            (blob.type !== "image/webp" && blob.type !== "image/png")) {
          return false;
        }
      }
    }
  }
  return true;
}

export async function localPetStorage(
  ownerKey: string,
  signal: AbortSignal,
  update?: LocalPetPack | null
): Promise<LocalPetPack | null> {
  signal.throwIfAborted();
  const db = await new Promise<IDBDatabase>((resolve, reject) => {
    const request = indexedDB.open("studio-local-pets", 1);
    request.onupgradeneeded = () => request.result.createObjectStore("packs");
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
  try {
    signal.throwIfAborted();
    return await new Promise<LocalPetPack | null>((resolve, reject) => {
      const transaction = db.transaction("packs", update === undefined ? "readonly" : "readwrite");
      const store = transaction.objectStore("packs");
      const request = update === undefined ? store.get(ownerKey)
        : update === null ? store.delete(ownerKey) : store.put(update, ownerKey);
      const abort = () => transaction.abort();
      signal.addEventListener("abort", abort, { once: true });
      transaction.oncomplete = () => {
        signal.removeEventListener("abort", abort);
        resolve(update === undefined ? isStoredPack(request.result) ? request.result : null : update);
      };
      transaction.onabort = () => {
        signal.removeEventListener("abort", abort);
        reject(signal.reason ?? transaction.error ?? new Error("本机角色包保存已中断。"));
      };
    });
  } finally {
    db.close();
  }
}
