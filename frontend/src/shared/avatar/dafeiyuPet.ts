import { studioPath } from "@/shared/api/client";
import type { PetForm } from "./localPetPack";

export const DAFEIYU_PET_CHARACTER_ID = "whale";

export function matchLocalPetWardrobe(characterId: string, form: unknown, outfit: unknown): {
  form: PetForm;
  notice?: string;
} | null {
  if (characterId !== DAFEIYU_PET_CHARACTER_ID) return null;
  if (form === "q" && outfit === "default_q_maid") return { form };
  if (form === "mature" && outfit === "default_mature_outfit") {
    return { form, notice: "当前衣装暂无动态皮肤，展示常规版基础女仆装" };
  }
  return null;
}

export type PetActivity = "idle" | "thinking" | "speaking" | "working" | "listening" | "success";
export interface PetRuntime {
  setForm?(form: PetForm): void | Promise<void>;
  setPose(pose: { speech: number }): void;
  setActivity(activity: PetActivity): void;
  setExpression?(updates: { emotion?: string | null; viseme?: string | null } | null): void;
  dispose(): void;
}

interface PetRuntimeOptions {
  form: PetForm;
  resolveAsset(form: PetForm, filename: string): string;
  resolveResource?(form: PetForm, relativePath: string): string | null;
  behaviorMode?: "reactive" | "autonomous";
  maxCachedAtlases?: number;
  autoplay: true;
  pointer: true;
}

export async function mountLocalPet(canvas: HTMLCanvasElement, options: PetRuntimeOptions): Promise<PetRuntime> {
  // A relative dynamic import gets Vite's ?import query even with @vite-ignore.
  // Resolve the public file on this origin so the browser loads its own ESM graph.
  const modulePath = studioPath(import.meta.env.DEV
    ? "/aqua/characters/dafeiyu/index.mjs"
    : "/static/aqua/characters/dafeiyu/index.mjs");
  const moduleUrl = new URL(modulePath, window.location.origin).href;
  const { mountDafeiyu } = await import(/* @vite-ignore */ moduleUrl) as {
    mountDafeiyu(canvas: HTMLCanvasElement, options: PetRuntimeOptions): Promise<PetRuntime>;
  };
  const runtime = await mountDafeiyu(canvas, options);
  if (!runtime || typeof runtime.setPose !== "function" ||
      typeof runtime.setActivity !== "function" || typeof runtime.dispose !== "function") {
    runtime?.dispose?.();
    throw new Error("本机动态引擎接口不可用。");
  }
  return runtime;
}
