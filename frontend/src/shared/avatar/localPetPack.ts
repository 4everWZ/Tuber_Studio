export const PET_FORMS = ["q", "mature"] as const;
export type PetForm = (typeof PET_FORMS)[number];
export type LocalPetPack = Record<PetForm, Record<string, Blob>>;

const FRAME_NAMES = ["01.png", "02.png", "03.png", "04.png", "05.png", "06.png"];
const DIMENSIONS = { q: [1752, 2336], mature: [1664, 2496] } as const;
const PNG_SIGNATURE = [137, 80, 78, 71, 13, 10, 26, 10];

export async function validateLocalPetFolder(files: readonly File[], signal: AbortSignal): Promise<LocalPetPack> {
  if (files.length !== PET_FORMS.length * FRAME_NAMES.length) {
    throw new Error("目录须恰好包含 Q 版与成女版各六张 PNG。");
  }
  const root = files[0].webkitRelativePath.split("/")[0];
  if (!root || root === "." || root === ".." || root.includes("\\")) {
    throw new Error("请选择角色包的根目录。");
  }
  const byPath = new Map(files.map((file) => [file.webkitRelativePath, file]));
  const pack: LocalPetPack = { q: {}, mature: {} };
  for (const form of PET_FORMS) {
    const [width, height] = DIMENSIONS[form];
    for (const name of FRAME_NAMES) {
      signal.throwIfAborted();
      const relativePath = `${form}/png/${name}`;
      const file = byPath.get(`${root}/${relativePath}`);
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
      const correctSize = bitmap.width === width && bitmap.height === height;
      bitmap.close();
      if (!correctSize) throw new Error(`${relativePath} 必须为 ${width}×${height} PNG。`);
      pack[form][name] = blob;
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
  return PET_FORMS.every((form) =>
    FRAME_NAMES.every((name) => {
      const blob = candidate?.[form]?.[name];
      return blob instanceof Blob && blob.type === "image/png";
    })
  );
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
