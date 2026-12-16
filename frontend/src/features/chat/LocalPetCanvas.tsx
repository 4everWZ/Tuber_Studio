import { useEffect, useRef } from "react";
import { mountLocalPet, type PetActivity, type PetRuntime } from "@/shared/avatar/dafeiyuPet";
import type { LocalPetPack, PetForm } from "@/shared/avatar/localPetPack";

export interface PetFrame {
  speech: number;
  activity: PetActivity;
}

export function LocalPetCanvas({
  pack,
  form,
  visible,
  readFrame,
  onStatus,
}: {
  pack: LocalPetPack;
  form: PetForm;
  visible: boolean;
  readFrame: () => PetFrame;
  onStatus: (pack: LocalPetPack, form: PetForm, ready: boolean | null) => void;
}) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const selectFormRef = useRef<((form: PetForm) => void) | null>(null);
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    let disposed = false;
    let runtime: PetRuntime | undefined;
    let requestedForm: PetForm;
    let mountedForm: PetForm | undefined;
    let selecting = false;
    let frame = 0;
    let activity: PetActivity | undefined;
    let speech: number | undefined;
    const urls = new Map<Blob, string>();
    const release = () => {
      cancelAnimationFrame(frame);
      try {
        runtime?.dispose();
      } catch {
        // A renderer failure cannot leave the rest of the companion mounted to its assets.
      } finally {
        runtime = undefined;
        for (const url of urls.values()) URL.revokeObjectURL(url);
        urls.clear();
      }
    };
    const fail = (failedForm: PetForm) => {
      if (disposed) return;
      onStatus(pack, failedForm, false);
      release();
    };
    const step = () => {
      if (disposed || !runtime) return;
      const next = readFrame();
      try {
        if (next.activity !== activity) runtime.setActivity(next.activity);
        if (next.speech !== speech) runtime.setPose({ speech: next.speech });
        activity = next.activity;
        speech = next.speech;
        frame = requestAnimationFrame(step);
      } catch {
        fail(requestedForm);
      }
    };
    const select = async (nextForm: PetForm) => {
      requestedForm = nextForm;
      onStatus(pack, nextForm, null);
      if (selecting) return;
      selecting = true;
      cancelAnimationFrame(frame);
      try {
        if (runtime?.setForm) {
          if (nextForm !== mountedForm) await runtime.setForm(nextForm);
        } else if (!runtime || nextForm !== mountedForm) {
          release();
          const resolveBlobUrl = (blob: Blob | undefined) => {
            if (disposed || !(blob instanceof Blob)) return null;
            const existing = urls.get(blob);
            if (existing) return existing;
            const url = URL.createObjectURL(blob);
            urls.set(blob, url);
            return url;
          };
          const mounted = await mountLocalPet(canvas, {
            form: nextForm,
            autoplay: true,
            pointer: true,
            behaviorMode: "reactive",
            maxCachedAtlases: 3,
            resolveAsset(assetForm, filename) {
              const url = resolveBlobUrl(pack[assetForm]?.[filename]);
              if (!url) throw new Error("角色包缺少所需图片。");
              return url;
            },
            resolveResource(assetForm, relativePath) {
              return resolveBlobUrl(pack[assetForm]?.[relativePath]);
            },
          });
          if (disposed) {
            mounted.dispose();
            return;
          }
          runtime = mounted;
        }
        if (disposed) return;
        mountedForm = nextForm;
        if (nextForm === requestedForm) {
          activity = undefined;
          speech = undefined;
          onStatus(pack, nextForm, true);
          step();
        }
      } catch {
        if (nextForm === requestedForm) fail(nextForm);
        else release();
      } finally {
        selecting = false;
        if (!disposed && requestedForm !== nextForm) void select(requestedForm);
      }
    };
    selectFormRef.current = (nextForm) => { void select(nextForm); };
    return () => {
      selectFormRef.current = null;
      disposed = true;
      release();
    };
  }, [onStatus, pack, readFrame]);
  useEffect(() => {
    selectFormRef.current?.(form);
  }, [form, onStatus, pack, readFrame]);

  return <canvas ref={canvasRef} className="local-pet-canvas" hidden={!visible} aria-hidden="true" />;
}
